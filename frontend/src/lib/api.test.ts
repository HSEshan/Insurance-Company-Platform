import { AxiosError } from "axios";
import { delay, http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import { useAuthStore } from "../stores/authStore";
import { makeUser } from "../test/fixtures";
import { API, server } from "../test/server";
import { api, getErrorMessage, logoutSession } from "./api";

it("shows only the first three validation fields and reasons", async () => {
  const errors = ["phone", "first_name", "email", "password"].map((field) => ({
    loc: ["body", field], msg: "Invalid format", input: "private",
  }));
  server.use(http.post(API + "/validate", () => HttpResponse.json({
    success: false, error: {
      code: "VALIDATION_ERROR", message: "Request validation failed.", details: { errors },
    },
  }, { status: 422 })));
  const error = await api.post("/validate").catch((err) => err);
  expect(getErrorMessage(error)).toBe("Phone: Invalid format; First name: Invalid format; Email: Invalid format");
});

function signIn(accessToken = "old-access", refreshToken = "old-refresh") {
  useAuthStore.getState().setAuth(makeUser(), accessToken, refreshToken);
}

/** `/me` succeeds only with the refreshed token; anything else is a 401. */
function protectedEndpoint() {
  return http.get(`${API}/me`, ({ request }) =>
    request.headers.get("Authorization") === "Bearer new-access"
      ? HttpResponse.json({ success: true, data: { ok: true } })
      : HttpResponse.json(
          { success: false, error: { code: "UNAUTHORIZED", message: "Expired" } },
          { status: 401 },
        ),
  );
}

function refreshEndpoint(calls: string[]) {
  return http.post(`${API}/auth/refresh`, async ({ request }) => {
    const body = (await request.json()) as { refresh_token: string };
    calls.push(body.refresh_token);
    await delay(20);
    return HttpResponse.json({
      success: true,
      data: {
        access_token: "new-access",
        refresh_token: "new-refresh",
        token_type: "bearer",
        expires_in: 900,
      },
    });
  });
}

describe("api interceptors", () => {
  it("sends the stored access token as a Bearer header", async () => {
    signIn("abc");
    let seen: string | null = null;
    server.use(
      http.get(`${API}/ping`, ({ request }) => {
        seen = request.headers.get("Authorization");
        return HttpResponse.json({ success: true, data: null });
      }),
    );

    await api.get("/ping");

    expect(seen).toBe("Bearer abc");
  });

  it("refreshes on 401, stores the new pair, and retries the request", async () => {
    signIn();
    const calls: string[] = [];
    server.use(protectedEndpoint(), refreshEndpoint(calls));

    const res = await api.get("/me");

    expect(res.data.data).toEqual({ ok: true });
    expect(calls).toEqual(["old-refresh"]);
    const state = useAuthStore.getState();
    expect(state.accessToken).toBe("new-access");
    expect(state.refreshToken).toBe("new-refresh");
    expect(state.isAuthenticated).toBe(true);
  });

  it("shares one refresh between concurrent 401s", async () => {
    signIn();
    const calls: string[] = [];
    server.use(protectedEndpoint(), refreshEndpoint(calls));

    const results = await Promise.all([api.get("/me"), api.get("/me"), api.get("/me")]);

    expect(results.map((r) => r.status)).toEqual([200, 200, 200]);
    expect(calls).toHaveLength(1);
  });

  it("signs out and rejects when the refresh is refused", async () => {
    signIn();
    server.use(
      protectedEndpoint(),
      http.post(`${API}/auth/refresh`, () =>
        HttpResponse.json({ success: false }, { status: 401 }),
      ),
    );

    await expect(api.get("/me")).rejects.toMatchObject({
      response: { status: 401 },
    });
    const state = useAuthStore.getState();
    expect(state.isAuthenticated).toBe(false);
    expect(state.accessToken).toBeNull();
    expect(state.user).toBeNull();
  });

  it("does not call refresh when there is no refresh token", async () => {
    let refreshed = false;
    server.use(
      protectedEndpoint(),
      http.post(`${API}/auth/refresh`, () => {
        refreshed = true;
        return HttpResponse.json({ success: false }, { status: 500 });
      }),
    );

    await expect(api.get("/me")).rejects.toBeInstanceOf(AxiosError);
    expect(refreshed).toBe(false);
  });

  it("does not retry a second 401 after a successful refresh", async () => {
    signIn();
    let attempts = 0;
    const calls: string[] = [];
    server.use(
      http.get(`${API}/admin-only`, () => {
        attempts += 1;
        return HttpResponse.json({ success: false }, { status: 401 });
      }),
      refreshEndpoint(calls),
    );

    await expect(api.get("/admin-only")).rejects.toBeInstanceOf(AxiosError);
    expect(attempts).toBe(2);
    expect(calls).toHaveLength(1);
  });
});

describe("logoutSession", () => {
  it("sends the access token and the refresh token to revoke", async () => {
    signIn("abc", "my-refresh");
    let seen: { auth: string | null; body: unknown } | null = null;
    server.use(
      http.post(`${API}/auth/logout`, async ({ request }) => {
        seen = { auth: request.headers.get("Authorization"), body: await request.json() };
        return HttpResponse.json({ success: true, data: { message: "ok" } });
      }),
    );

    await logoutSession();

    expect(seen).toEqual({ auth: "Bearer abc", body: { refresh_token: "my-refresh" } });
  });

  it("refreshes an expired access token and still sends the refresh token", async () => {
    signIn();
    const calls: string[] = [];
    const bodies: unknown[] = [];
    server.use(
      refreshEndpoint(calls),
      http.post(`${API}/auth/logout`, async ({ request }) => {
        bodies.push(await request.json());
        return request.headers.get("Authorization") === "Bearer new-access"
          ? HttpResponse.json({ success: true, data: { message: "ok" } })
          : HttpResponse.json({ success: false }, { status: 401 });
      }),
    );

    await logoutSession();

    expect(calls).toEqual(["old-refresh"]);
    // The retry carries the original body; the server revokes by session id,
    // which the rotated pair shares.
    expect(bodies).toEqual([
      { refresh_token: "old-refresh" },
      { refresh_token: "old-refresh" },
    ]);
  });
});

describe("getErrorMessage", () => {
  it("prefers the API envelope's error message", async () => {
    server.use(
      http.get(`${API}/broken`, () =>
        HttpResponse.json(
          {
            success: false,
            error: { code: "POLICY_NOT_FOUND", message: "Policy not found." },
          },
          { status: 404 },
        ),
      ),
    );

    const error = await api.get("/broken").catch((e: unknown) => e);

    expect(getErrorMessage(error)).toBe("Policy not found.");
  });

  it("reads the message when a file download is refused", async () => {
    server.use(
      http.get(`${API}/receipt`, () =>
        HttpResponse.json(
          { success: false, error: { code: "NOT_COMPLETED", message: "No receipt yet." } },
          { status: 409 },
        ),
      ),
    );

    const error = await api
      .get("/receipt", { responseType: "blob" })
      .catch((e: unknown) => e);

    expect(getErrorMessage(error)).toBe("No receipt yet.");
  });

  it("falls back for non-Axios errors", () => {
    expect(getErrorMessage(new Error("boom"), "Try again.")).toBe("Try again.");
  });
});
