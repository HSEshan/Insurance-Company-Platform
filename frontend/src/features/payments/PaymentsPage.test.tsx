import { screen, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { expect, it } from "vitest";
import { button, field, ok, page } from "../../test/page";
import { API, server } from "../../test/server";
import { PaymentsPage } from "./PaymentsPage";

it("returns to the last payment page after the filtered total shrinks", async () => {
  const pages: string[] = [];
  server.use(http.get(API + "/payments", ({ request }) => {
    const params = new URL(request.url).searchParams;
    if (!params.has("status")) return ok([]);
    pages.push(params.get("page")!);
    return HttpResponse.json({ success: true, data: [], meta: { total: pages.length === 1 ? 21 : 20 } });
  }));
  const user = page(<PaymentsPage />, "manager");
  await user.selectOptions(field("Filter by status"), "completed");
  await screen.findByText("Page 1 of 2");
  await user.click(button("Next"));
  await waitFor(() => expect(pages.slice(-2)).toEqual(["2", "1"]));
  expect(await screen.findByText("Page 1 of 1")).toBeVisible();
});
