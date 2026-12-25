import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { expect, it, vi } from "vitest";
import * as ui from "../components/ui";
import { AuditPage } from "../features/audit/AuditPage";
import { CustomersPage } from "../features/customers/CustomersPage";
import { field, ok, page, testClient } from "./page";
import { API, server } from "./server";

it("returns to the last customer page when the only row on page two disappears", async () => {
  let total = 11;
  server.use(http.get(API + "/customers", ({ request }) => {
    const current = Number(new URL(request.url).searchParams.get("page"));
    return HttpResponse.json({
      success: true, meta: { page: current, per_page: 10, total },
      data: current === 1 || total > 10
        ? [{ id: String(current), first_name: current === 1 ? "Example" : "New", risk_tier: "low" }]
        : [],
    });
  }));
  const client = testClient();
  client.setDefaultOptions({ queries: { staleTime: 30_000, retry: false } });
  const user = page(<CustomersPage />, "agent", "/", "/", client);
  await screen.findByText("Page 1 of 2");
  total = 10;
  await user.click(screen.getByRole("button", { name: "Next" }));
  expect(await screen.findByText("Page 1 of 1")).toBeVisible();
  expect(screen.getByText("Example")).toBeVisible();

  total = 11;
  await act(() => client.invalidateQueries({ queryKey: ["customers"] }));
  await screen.findByText("Page 1 of 2");
  await user.click(screen.getByRole("button", { name: "Next" }));
  expect(await screen.findByText("New")).toBeVisible();
});

it.each([
  ["Search customers", CustomersPage, "/customers", "search", "No customers found."],
  ["Action prefix", AuditPage, "/audit", "action", "No audit entries match these filters."],
] as const)("coalesces typing on %s", async (label, Page, path, param, empty) => {
  const searches: (string | null)[] = [];
  server.use(http.get(API + path, ({ request }) => {
    searches.push(new URL(request.url).searchParams.get(param));
    return ok([]);
  }));
  page(<Page />, "super_admin");
  await screen.findByText(empty);
  const input = field(label);
  for (const value of ["c", "cl", "cla", "clai", "claim"]) {
    fireEvent.change(input, { target: { value } });
  }
  await waitFor(() => expect(searches).toContain("claim"));
  expect(searches).toEqual([null, "claim"]);
});

it("does not render unchanged customer badges while typing", async () => {
  const badge = vi.spyOn(ui, "Badge");
  server.use(http.get(API + "/customers", () => ok([
    { id: "1", first_name: "Example", risk_tier: "low" },
  ])));
  page(<CustomersPage />, "agent");
  await screen.findByText("Example");
  expect(badge).toHaveBeenCalled();
  badge.mockClear();
  const input = field("Search customers");
  for (const value of ["a", "ab", "abc"]) fireEvent.change(input, { target: { value } });
  expect(badge).toHaveBeenCalledTimes(0);
});

it("does not format unchanged audit rows while typing", async () => {
  const format = vi.spyOn(Date.prototype, "toLocaleString");
  server.use(http.get(API + "/audit", () => ok([
    { id: "1", action: "Example", entity_id: "123", created_at: "2026-01-01" },
  ])));
  page(<AuditPage />, "super_admin");
  await screen.findByText("Example");
  expect(format).toHaveBeenCalled();
  format.mockClear();
  const input = field("Action prefix");
  for (const value of ["a", "ab", "abc"]) fireEvent.change(input, { target: { value } });
  expect(format).toHaveBeenCalledTimes(0);
});

it("keeps the loading state when filtering before the first response", () => {
  server.use(http.get(API + "/audit", () => ok([])));
  page(<AuditPage />, "super_admin");
  fireEvent.change(field("Action prefix"), { target: { value: "a" } });
  expect(screen.getByText(/^Loading/)).toBeVisible();
});
