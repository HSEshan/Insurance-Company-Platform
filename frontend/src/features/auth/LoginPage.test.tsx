import { screen } from "@testing-library/react";
import { http } from "msw";
import { describe, expect, it } from "vitest";
import { useAuthStore } from "../../stores/authStore";
import { account, button, failure, field, ok, page } from "../../test/page";
import { API, server } from "../../test/server";
import { LoginPage } from "./LoginPage";

const credentials = { email: account.email, password: "test-only" };
const session = {
  user: account,
  tokens: { access_token: "access", refresh_token: "refresh" },
};
const login = API + "/auth/login";
const verify = API + "/auth/mfa/verify";
const resend = API + "/auth/mfa/resend";

async function signIn() {
  const user = page(<LoginPage />);
  await user.type(field("Email"), credentials.email);
  await user.type(field("Password"), credentials.password);
  await user.click(button("Sign in"));
  return user;
}

async function challenge(method = "email") {
  server.use(http.post(login, () => ok({
    mfa_required: true, challenge: { method, mfa_token: "pending" },
  })));
  const user = await signIn();
  await screen.findByLabelText("Code");
  expect(useAuthStore.getState().isAuthenticated).toBe(false);
  return user;
}

describe("LoginPage", () => {
  it("requires both credentials", async () => {
    const user = page(<LoginPage />);
    await user.click(button("Sign in"));
    expect(await screen.findByText("Password is required.")).toBeVisible();
    expect(screen.getByText("Enter a valid email address.")).toBeVisible();
    expect(field("Email")).toHaveAttribute("aria-invalid", "true");
    expect(field("Email")).toHaveAccessibleDescription("Enter a valid email address.");
    expect(field("Password")).toHaveAccessibleDescription("Password is required.");
  });

  it.each([false, true])("stores the session and routes with must_reset_password=%s", async (reset) => {
    let body: unknown;
    server.use(http.post(login, async ({ request }) => {
      body = await request.json();
      return ok({ ...session, user: { ...account, must_reset_password: reset } });
    }));
    await signIn();
    expect(await screen.findByText(reset ? "/change-password" : "/dashboard")).toBeVisible();
    expect(body).toEqual(credentials);
    expect(useAuthStore.getState()).toMatchObject({
      isAuthenticated: true, accessToken: "access", refreshToken: "refresh",
    });
  });

  it.each([[401, "Wrong password"], [423, "Account locked"], [429, "Try later"]] as const)(
    "keeps the user signed out on %i", async (status, message) => {
      server.use(http.post(login, () => failure(message, status)));
      await signIn();
      expect(await screen.findByText(message)).toBeVisible();
      expect(useAuthStore.getState().isAuthenticated).toBe(false);
      expect(button("Sign in")).toBeEnabled();
    },
  );

  it.each(["Code", "Recovery code"])("exchanges a trimmed %s for a session", async (label) => {
    let body: unknown;
    server.use(http.post(verify, async ({ request }) => {
      body = await request.json();
      return ok(session);
    }));
    const user = await challenge("totp");
    expect(screen.queryByRole("button", { name: "Resend code" })).toBeNull();
    const recovery = label === "Recovery code";
    if (recovery) await user.click(button("Use a recovery code"));
    const code = recovery ? "xxxxx-yyyyy" : "012345";
    await user.type(field(label), " " + code + " ");
    await user.click(button("Verify and sign in"));
    expect(await screen.findByText("/dashboard")).toBeVisible();
    expect(body).toEqual({ mfa_token: "pending", code });
    expect(useAuthStore.getState().isAuthenticated).toBe(true);
  });

  it("rejects blank codes and lets the user cancel", async () => {
    const user = await challenge();
    await user.type(field("Code"), " ");
    await user.click(button("Verify and sign in"));
    expect(screen.getByText("Enter your code.")).toBeVisible();
    await user.click(button(/Back to sign in/));
    expect(button("Sign in")).toBeEnabled();
    expect(useAuthStore.getState().isAuthenticated).toBe(false);
  });

  it("clears rejected codes and errors when switching to recovery", async () => {
    server.use(http.post(verify, () => failure("Expired code")));
    const user = await challenge();
    await user.type(field("Code"), "111111");
    await user.click(button("Verify and sign in"));
    expect(await screen.findByText("Expired code")).toBeVisible();
    await user.click(button("Use a recovery code"));
    expect(field("Recovery code")).toHaveValue("");
    expect(screen.queryByText("Expired code")).toBeNull();
    expect(screen.queryByRole("button", { name: "Resend code" })).toBeNull();
  });

  it("resends for the pending challenge and shows the new dispatch", async () => {
    let body: unknown;
    server.use(http.post(resend, async ({ request }) => {
      body = await request.json();
      return ok({ channel: "sms", destination: "***", expires_in_seconds: 300, simulated_code: "000123" });
    }));
    const user = await challenge("sms");
    await user.click(button("Resend code"));
    expect(await screen.findByText("000123")).toBeVisible();
    expect(body).toEqual({ mfa_token: "pending" });
    expect(useAuthStore.getState().isAuthenticated).toBe(false);
  });

  it("keeps verification available after a resend limit", async () => {
    server.use(http.post(resend, () => failure("Wait before resending", 429)));
    const user = await challenge();
    await user.click(button("Resend code"));
    expect(await screen.findByText("Wait before resending")).toBeVisible();
    expect(button("Verify and sign in")).toBeEnabled();
  });
});
