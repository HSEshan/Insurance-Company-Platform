import { screen, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { expect, it } from "vitest";
import { button, ok, page } from "../../test/page";
import { API, server } from "../../test/server";
import { NotificationsPage } from "./NotificationsPage";

it("steps back when the last unread item on a page is marked read", async () => {
  let unread = Array.from({ length: 21 }, (_, i) => ({
    id: `n${i}`, title: `Notice ${i}`, is_read: false, created_at: "2026-12-01T00:00:00Z",
  }));
  server.use(
    http.get(`${API}/notifications`, ({ request }) => {
      const from = (Number(new URL(request.url).searchParams.get("page")) - 1) * 20;
      return HttpResponse.json({
        success: true, data: unread.slice(from, from + 20), meta: { total: unread.length },
      });
    }),
    http.post(`${API}/notifications/:id/read`, ({ params }) => {
      unread = unread.filter((n) => n.id !== params.id);
      return ok({});
    }),
  );
  const user = page(<NotificationsPage />, "customer");
  await screen.findByText("Notice 0");
  await user.selectOptions(screen.getByRole("combobox"), "unread");
  await user.click(await screen.findByRole("button", { name: "Next" }));
  await screen.findByText("Notice 20");
  await user.click(button("Mark read"));

  expect(await screen.findByText("Notice 0")).toBeVisible();
  await waitFor(() => expect(screen.queryByText("No unread notifications.")).toBeNull());
});
