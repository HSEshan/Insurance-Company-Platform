import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { useAuthStore } from "../stores/authStore";
import { makeUser } from "../test/fixtures";
import type { User, UserRole } from "../types";
import { ProtectedRoute } from "./ProtectedRoute";

function renderAt(path: string, roles?: UserRole[]) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/login" element={<p>login page</p>} />
        <Route element={<ProtectedRoute />}>
          <Route path="/dashboard" element={<p>dashboard page</p>} />
          <Route path="/change-password" element={<p>change password page</p>} />
        </Route>
        <Route element={<ProtectedRoute roles={roles} />}>
          <Route path="/reports" element={<p>reports page</p>} />
        </Route>
      </Routes>
    </MemoryRouter>,
  );
}

function signInAs(overrides: Partial<User>) {
  useAuthStore.getState().setAuth(makeUser(overrides), "access", "refresh");
}

describe("ProtectedRoute", () => {
  it("sends anonymous visitors to the login page", () => {
    renderAt("/dashboard");
    expect(screen.getByText("login page")).toBeInTheDocument();
  });

  it("renders the page for a signed-in user", () => {
    signInAs({ role: "agent" });
    renderAt("/dashboard");
    expect(screen.getByText("dashboard page")).toBeInTheDocument();
  });

  it("forces a temporary-password user to change it first", () => {
    signInAs({ role: "agent", must_reset_password: true });
    renderAt("/reports", ["agent"]);
    expect(screen.getByText("change password page")).toBeInTheDocument();
  });

  it("lets a temporary-password user reach the change-password page", () => {
    signInAs({ must_reset_password: true });
    renderAt("/change-password");
    expect(screen.getByText("change password page")).toBeInTheDocument();
  });

  it("redirects a role outside the allow-list to the dashboard", () => {
    signInAs({ role: "customer" });
    renderAt("/reports", ["manager", "super_admin"]);
    expect(screen.getByText("dashboard page")).toBeInTheDocument();
    expect(screen.queryByText("reports page")).not.toBeInTheDocument();
  });

  it("admits a role on the allow-list", () => {
    signInAs({ role: "manager" });
    renderAt("/reports", ["manager", "super_admin"]);
    expect(screen.getByText("reports page")).toBeInTheDocument();
  });
});
