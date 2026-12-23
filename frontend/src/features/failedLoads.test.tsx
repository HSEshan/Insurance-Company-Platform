import { fireEvent, screen, waitFor } from "@testing-library/react";
import { http } from "msw";
import type { ReactElement } from "react";
import { expect, it, vi } from "vitest";
import { button, failure, field, ok, page } from "../test/page";
import { API, server } from "../test/server";
import { AuditPage } from "./audit/AuditPage";
import { ClaimDetailPage } from "./claims/ClaimDetailPage";
import { ClaimSubmitPage } from "./claims/ClaimSubmitPage";
import { PolicyDetailPage } from "./policies/PolicyDetailPage";
import { QuoteDetailPage } from "./quotes/QuoteDetailPage";
import { QuoteWizardPage } from "./quotes/QuoteWizardPage";
import { ReportsPage } from "./reports/ReportsPage";

const claim = {
  id: "x", claim_number: "C-1", claim_type: "auto_collision", status: "investigating", notes: [],
};
const policy = {
  id: "x", policy_number: "P-1", policy_type: "auto", payment_frequency: "monthly", status: "lapsed",
  annual_premium: "500", beneficiaries: [], premium_schedules: [],
};
const quote = { id: "x", policy_type: "auto", status: "draft" };

it.each<[string, ReactElement, string, object, string, string]>([
  ["claim", <ClaimDetailPage />, "claims", claim, "Start investigation|Request info", "C-1"],
  ["policy", <PolicyDetailPage />, "policies", policy, "Reinstate to active", "P-1"],
  ["quote", <QuoteDetailPage />, "quotes", quote, "Submit for review", "auto quote"],
])("keeps the %s on screen when a refresh after an action fails", async (name, element, path, record, action, title) => {
  let up = true;
  server.use(
    http.get(`${API}/documents`, () => ok([])),
    http.get(`${API}/claims/adjusters`, () => ok([])),
    http.get(`${API}/policies/x/:rest`, () => ok([])),
    http.get(`${API}/${path}/x`, () => (up ? ok(record) : failure("Down", 503))),
    http.post(`${API}/${path}/x/:action`, () => {
      up = false;
      return ok({});
    }),
  );
  vi.spyOn(window, "prompt").mockReturnValue("Send photos");
  const user = page(element, "manager", "/:id", "/x");
  await user.click(await screen.findByRole("button", { name: new RegExp(action) }));
  expect(await screen.findByText(new RegExp(`Could not refresh this ${name}`))).toBeVisible();
  expect(screen.getByRole("heading", { name: title })).toBeVisible();
});

it("scrolls to the reason when an action at the bottom of a claim is refused", async () => {
  const scrolled = vi.fn();
  Element.prototype.scrollIntoView = scrolled;
  server.use(
    http.get(`${API}/documents`, () => ok([])),
    http.get(`${API}/claims/x`, () => ok(claim)),
    http.post(`${API}/claims/x/approve`, () => failure("Over your authority")),
  );
  const user = page(<ClaimDetailPage />, "adjuster", "/:id", "/x");
  fireEvent.change(await screen.findByLabelText("Approve amount"), { target: { value: "9" } });
  await user.click(button("Approve"));
  await screen.findByText("Over your authority");
  expect(scrolled.mock.contexts).toEqual([screen.getByRole("alert")]);
});

it.each<[string, ReactElement, string, string]>([
  ["claim form", <ClaimSubmitPage />, "policies", "Could not load your policies"],
  ["quote wizard", <QuoteWizardPage />, "customers", "Could not load customers"],
  ["loss ratio", <ReportsPage />, "reports/loss-ratio", "Could not load the loss ratio"],
])("says so when the %s cannot load its data", async (_, element, path, message) => {
  server.use(http.get(`${API}/${path}`, () => failure("Down", 503)));
  page(element, "super_admin");
  expect(await screen.findByRole("alert")).toHaveTextContent(message);
});

it("tells a customer without an active policy why the list is empty", async () => {
  server.use(http.get(`${API}/policies`, () => ok([])));
  page(<ClaimSubmitPage />, "customer");
  expect(await screen.findByText(/no active policies/)).toBeVisible();
});

it("announces a refused audit export and offers every audited record type", async () => {
  server.use(
    http.get(`${API}/audit`, () => ok([])),
    http.get(`${API}/audit/export`, () => failure("Too many rows")),
  );
  const user = page(<AuditPage />, "manager");
  await user.selectOptions(field("Entity type"), "claim_note");
  await user.click(button("Export CSV"));
  await waitFor(() => expect(screen.getByRole("alert")).toBeVisible());
});
