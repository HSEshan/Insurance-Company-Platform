import { screen, waitFor } from "@testing-library/react";
import { http } from "msw";
import { expect, it } from "vitest";
import { button, ok, page, testClient } from "../test/page";
import { API, server } from "../test/server";
import { NotificationBell } from "./notifications/NotificationBell";
import { PolicyDetailPage } from "./policies/PolicyDetailPage";
import { QuoteDetailPage } from "./quotes/QuoteDetailPage";
import { QuoteWizardPage } from "./quotes/QuoteWizardPage";

/** A client that already holds lists and dashboards fetched a moment ago. */
function visited() {
  const client = testClient();
  for (const key of ["quotes", "policies", "reports"]) client.setQueryData([key, "seen"], []);
  const stale = () =>
    ["quotes", "policies", "reports"].filter((k) => client.getQueryState([k, "seen"])?.isInvalidated);
  return { client, stale };
}

it("refetches quotes and the dashboard after a quote is created", async () => {
  server.use(http.post(`${API}/quotes`, () => ok({ id: "new-id" })));
  const { client, stale } = visited();
  const user = page(<QuoteWizardPage />, "customer", "/", "/", client);
  for (let step = 1; step < 4; step++) await user.click(button("Next"));
  await user.click(button("Create quote"));
  await screen.findByText("/quotes/new-id");
  expect(stale()).toEqual(["quotes", "reports"]);
});

it("refetches the pending-approvals count after a quote is approved", async () => {
  server.use(
    http.get(`${API}/quotes/q`, () => ok({ id: "q", policy_type: "auto", status: "pending_review" })),
    http.post(`${API}/quotes/q/approve`, () => ok({ id: "q" })),
  );
  const { client, stale } = visited();
  const user = page(<QuoteDetailPage />, "agent", "/quotes/:id", "/quotes/q", client);
  await user.click(await screen.findByRole("button", { name: "Approve" }));
  await waitFor(() => expect(stale()).toEqual(["quotes", "reports"]));
});

it("refetches policy counts after a policy is reinstated", async () => {
  const policy = {
    id: "p", policy_number: "P-1", policy_type: "auto", payment_frequency: "monthly",
    beneficiaries: [], premium_schedules: [], annual_premium: "500", status: "lapsed",
  };
  server.use(
    http.get(`${API}/policies/p`, () => ok(policy)),
    http.get(`${API}/policies/p/endorsements`, () => ok([])),
    http.get(`${API}/policies/p/payments`, () => ok([])),
    http.get(`${API}/documents`, () => ok([])),
    http.post(`${API}/policies/p/reinstate`, () => ok({})),
  );
  const { client, stale } = visited();
  const user = page(<PolicyDetailPage />, "manager", "/policies/:id", "/policies/p", client);
  await user.click(await screen.findByRole("button", { name: "Reinstate to active" }));
  await waitFor(() => expect(stale()).toEqual(["policies", "reports"]));
});

it("refreshes the dashboard's unread count after a notification is read", async () => {
  server.use(
    http.get(`${API}/notifications`, () => ok([{ id: "n", title: "Notice", is_read: false }])),
    http.get(`${API}/notifications/unread-count`, () => ok({ unread: 1 })),
    http.post(`${API}/notifications/n/read`, () => ok({})),
  );
  const client = testClient();
  client.setQueryData(["reports", "customer"], {});
  const user = page(<NotificationBell />, "customer", "/", "/", client);
  await user.click(button("Notifications"));
  await user.click(await screen.findByRole("button", { name: /Notice/ }));
  await waitFor(() => expect(client.getQueryState(["reports", "customer"])?.isInvalidated).toBe(true));
});
