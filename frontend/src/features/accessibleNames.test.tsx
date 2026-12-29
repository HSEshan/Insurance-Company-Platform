import { screen } from "@testing-library/react";
import { http } from "msw";
import type { ReactElement } from "react";
import { expect, it } from "vitest";
import { button, ok, page } from "../test/page";
import { API, server } from "../test/server";
import { AuditPage } from "./audit/AuditPage";
import { ForgotPasswordPage } from "./auth/ForgotPasswordPage";
import { ClaimsPage } from "./claims/ClaimsPage";
import { CustomersPage } from "./customers/CustomersPage";
import { NotificationBell } from "./notifications/NotificationBell";
import { NotificationsPage } from "./notifications/NotificationsPage";
import { PaymentsPage } from "./payments/PaymentsPage";
import { PoliciesPage } from "./policies/PoliciesPage";
import { QuoteDetailPage } from "./quotes/QuoteDetailPage";
import { QuotesPage } from "./quotes/QuotesPage";

it.each<[string, ReactElement, string[]]>([
  ["audit", <AuditPage />, ["Entity type", "Action prefix", "From date", "To date"]],
  ["claims", <ClaimsPage />, ["Filter by status"]],
  ["customers", <CustomersPage />, ["Search customers"]],
  ["notifications", <NotificationsPage />, ["Show notifications"]],
  ["payments", <PaymentsPage />, ["Filter by type", "Filter by status"]],
  ["policies", <PoliciesPage />, ["Filter by status", "Filter by type"]],
  ["quotes", <QuotesPage />, ["Filter by status", "Filter by type"]],
])("names every filter on the %s page", async (_, element, names) => {
  server.use(http.get(`${API}/:list`, () => ok([])));
  page(element, "super_admin");
  for (const name of names) expect(screen.getByLabelText(name)).toBeVisible();
});

it("names the payment frequency used when binding", async () => {
  server.use(http.get(`${API}/quotes/q`, () => ok({ id: "q", policy_type: "auto", status: "approved" })));
  page(<QuoteDetailPage />, "agent", "/quotes/:id", "/quotes/q");
  expect(await screen.findByLabelText("Payment frequency")).toBeVisible();
});

it("announces form errors", async () => {
  const user = page(<ForgotPasswordPage />);
  await user.click(button("Send reset link"));
  expect(await screen.findByRole("alert")).toHaveTextContent("Enter a valid email address.");
});

it("closes the notification panel with Escape and returns focus to the bell", async () => {
  server.use(
    http.get(`${API}/notifications`, () => ok([])),
    http.get(`${API}/notifications/unread-count`, () => ok({ unread: 0 })),
  );
  const user = page(<NotificationBell />, "customer");
  const bell = button(/^Notifications/);
  await user.click(bell);
  expect(bell).toHaveAttribute("aria-expanded", "true");
  await user.tab();
  await user.keyboard("{Escape}");
  expect(bell).toHaveAttribute("aria-expanded", "false");
  expect(bell).toHaveFocus();
});
