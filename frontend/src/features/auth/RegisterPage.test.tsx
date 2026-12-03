import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { useAuthStore } from "../../stores/authStore";
import { makeUser } from "../../test/fixtures";
import { API, server } from "../../test/server";
import { RegisterPage } from "./RegisterPage";

function renderPage() {
  return render(
    <MemoryRouter initialEntries={["/register"]}>
      <Routes>
        <Route path="/register" element={<RegisterPage />} />
        <Route path="/dashboard" element={<p>dashboard page</p>} />
      </Routes>
    </MemoryRouter>,
  );
}

async function fillValidForm(user: ReturnType<typeof userEvent.setup>) {
  await user.type(screen.getByLabelText("First name"), "Pat");
  await user.type(screen.getByLabelText("Last name"), "Lee");
  await user.type(screen.getByLabelText("Email"), "pat@insureco.com");
  await user.type(screen.getByLabelText("Date of birth"), "1990-04-12");
  await user.type(screen.getByLabelText("Password"), "Sup3rSecret!");
}

describe("RegisterPage", () => {
  it("shows every required-field error and sends nothing", async () => {
    const user = userEvent.setup();
    let posted = false;
    server.use(
      http.post(`${API}/auth/register`, () => {
        posted = true;
        return HttpResponse.json({});
      }),
    );
    renderPage();

    await user.click(screen.getByRole("button", { name: "Create account" }));

    expect(await screen.findByText("First name is required.")).toBeInTheDocument();
    expect(screen.getByText("Last name is required.")).toBeInTheDocument();
    expect(screen.getByText("Enter a valid email address.")).toBeInTheDocument();
    expect(screen.getByText("Date of birth is required.")).toBeInTheDocument();
    expect(screen.getByText("Password must be at least 8 characters.")).toBeInTheDocument();
    expect(posted).toBe(false);
  });

  it("rejects a short password", async () => {
    const user = userEvent.setup();
    renderPage();
    await fillValidForm(user);
    await user.clear(screen.getByLabelText("Password"));
    await user.type(screen.getByLabelText("Password"), "short");

    await user.click(screen.getByRole("button", { name: "Create account" }));

    expect(
      await screen.findByText("Password must be at least 8 characters."),
    ).toBeInTheDocument();
    expect(screen.queryByText("First name is required.")).not.toBeInTheDocument();
  });

  it("registers, stores the session, and opens the dashboard", async () => {
    const user = userEvent.setup();
    let body: Record<string, unknown> | null = null;
    server.use(
      http.post(`${API}/auth/register`, async ({ request }) => {
        body = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({
          success: true,
          data: {
            user: makeUser(),
            tokens: {
              access_token: "a",
              refresh_token: "r",
              token_type: "bearer",
              expires_in: 900,
            },
          },
        });
      }),
    );
    renderPage();
    await fillValidForm(user);

    await user.click(screen.getByRole("button", { name: "Create account" }));

    expect(await screen.findByText("dashboard page")).toBeInTheDocument();
    // An empty optional phone is dropped rather than sent as "".
    expect(body).toEqual({
      first_name: "Pat",
      last_name: "Lee",
      email: "pat@insureco.com",
      date_of_birth: "1990-04-12",
      password: "Sup3rSecret!",
    });
    expect(useAuthStore.getState()).toMatchObject({
      isAuthenticated: true,
      accessToken: "a",
      refreshToken: "r",
    });
  });

  it("shows the server error message when registration fails", async () => {
    const user = userEvent.setup();
    server.use(
      http.post(`${API}/auth/register`, () =>
        HttpResponse.json(
          {
            success: false,
            error: {
              code: "EMAIL_TAKEN",
              message: "An account with this email already exists.",
            },
          },
          { status: 409 },
        ),
      ),
    );
    renderPage();
    await fillValidForm(user);

    await user.click(screen.getByRole("button", { name: "Create account" }));

    expect(
      await screen.findByText("An account with this email already exists."),
    ).toBeInTheDocument();
    expect(useAuthStore.getState().isAuthenticated).toBe(false);
  });
});
