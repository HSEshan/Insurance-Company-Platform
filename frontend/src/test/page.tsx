import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse } from "msw";
import type { ReactElement } from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { useAuthStore } from "../stores/authStore";
import type { UserRole } from "../types";
import { makeUser } from "./fixtures";

export const account = makeUser({
  email: "fixture@example.test",
  first_name: "Test",
  last_name: "Fixture",
});

export const testClient = () =>
  new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });

export function page(
  element: ReactElement, role?: UserRole, path = "/", url = "/", client = testClient(),
) {
  if (role) useAuthStore.getState().setAuth({ ...account, role }, "access", "refresh");
  const user = userEvent.setup();
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[url]}>
        <Routes>
          <Route path={path} element={element} />
          {["/dashboard", "/change-password", "/quotes/new-id", "/claims/new-id"].map((to) => (
            <Route key={to} path={to} element={<p>{to}</p>} />
          ))}
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return user;
}

export const button = (name: string | RegExp) => screen.getByRole("button", { name });
export const field = (label: string | RegExp) => screen.getByLabelText(label);
export const ok = (data: unknown) => HttpResponse.json({ success: true, data });
export const failure = (message = "Request refused", status = 422) =>
  HttpResponse.json({ success: false, error: { code: "REFUSED", message } }, { status });
