import { screen, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { useLocation } from "react-router-dom";
import { expect, it } from "vitest";
import { button, field, page } from "../test/page";
import { API, server } from "../test/server";
import { ClaimsPage } from "../features/claims/ClaimsPage";
import { PoliciesPage } from "../features/policies/PoliciesPage";
import { QuotesPage } from "../features/quotes/QuotesPage";

const Address = () => <output>{useLocation().search}</output>;

/** An API with `total` rows that records the queries it gets. */
function list(total: number) {
  const queries: string[] = [];
  server.use(http.get(`${API}/:list`, ({ request }) => {
    const { search, searchParams } = new URL(request.url);
    queries.push(search);
    const current = Number(searchParams.get("page"));
    const data = current > Math.ceil(total / 10) ? [] : [{ id: "row-1", status: "active", claim_type: "auto_collision" }];
    return HttpResponse.json({ success: true, data, meta: { page: current, per_page: 10, total } });
  }));
  return queries;
}

it.each([
  ["claims", <ClaimsPage />, "submitted"],
  ["policies", <PoliciesPage />, "active"],
  ["quotes", <QuotesPage />, "draft"],
])("keeps the page and filter of the %s list in the address", async (_, element, status) => {
  const queries = list(45);
  const user = page(<>{element}<Address /></>, "manager");
  await screen.findByText("Page 1 of 5");
  await user.click(button("Next"));
  await screen.findByText("Page 2 of 5");
  await user.selectOptions(field("Filter by status"), status);
  expect(await screen.findByText("Page 1 of 5")).toBeVisible();
  await user.click(button("Next"));
  expect(screen.getByRole("status")).toHaveTextContent(`?status=${status}&page=2`);
  await waitFor(() => expect(queries.at(-1)).toBe(`?page=2&per_page=10&status=${status}`));
});

it("opens on the page and filter in the address, ignoring unknown values", async () => {
  const queries = list(45);
  page(<PoliciesPage />, "manager", "/", "/?page=3&status=lapsed&policyType=boat");
  await screen.findByText("Page 3 of 5");
  expect(field("Filter by status")).toHaveValue("lapsed");
  expect(queries).toEqual(["?page=3&per_page=10&status=lapsed"]);
});

it("falls back to the last page when the wanted one is gone", async () => {
  list(12);
  page(<ClaimsPage />, "manager", "/", "/?page=9");
  expect(await screen.findByText("Page 2 of 2")).toBeVisible();
});
