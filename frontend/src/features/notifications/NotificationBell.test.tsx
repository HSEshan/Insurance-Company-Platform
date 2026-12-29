import { onlineManager } from "@tanstack/react-query";
import { cleanup, screen, waitFor } from "@testing-library/react";
import { http } from "msw";
import { describe, expect, it } from "vitest";
import { button, ok, page } from "../../test/page";
import { API, server } from "../../test/server";

import { NotificationBell } from "./NotificationBell";

const endpoint = API + "/notifications";
function setup(count: number) {
  let read = false;
  const limits: (string | null)[] = [];
  const ids: string[] = [];
  server.use(
    http.get(endpoint + "/unread-count", () => ok({ unread: read ? count - 1 : count })),
    http.get(endpoint, ({ request }) => {
      limits.push(new URL(request.url).searchParams.get("per_page"));
      return ok([
        { id: "new", title: "Claim update", is_read: read, created_at: "2026-01-02" },
        { id: "old", title: "Old notice", is_read: true, created_at: "2026-01-01" },
      ]);
    }),
    http.post(endpoint + "/:id/read", ({ params }) => {
      ids.push(String(params.id));
      read = true;
      return ok({});
    }),
  );
  return { user: page(<NotificationBell />, "customer"), limits, ids };
}

describe("NotificationBell", () => {
  it("caps the count and loads ten recent items only on opening", async () => {
    const { user, limits } = setup(105);
    await screen.findByText("99+");
    expect(button("Notifications, 99+ unread")).toBeVisible();
    expect(limits).toEqual([]);
    await user.click(button(/^Notifications/));
    await screen.findByRole("button", { name: /Claim update/ });
    expect(limits).toEqual(["10"]);
    expect(screen.getByRole("link", { name: "View all" })).toHaveAttribute("href", "/notifications");
    await user.click(document.body);
    expect(screen.queryByRole("link", { name: "View all" })).toBeNull();
  });

  it("marks only unread items and refreshes both list and badge", async () => {
    const { user, limits, ids } = setup(1);
    await screen.findByText("1");
    await user.click(button(/^Notifications/));
    await user.click(await screen.findByRole("button", { name: /Old notice/ }));
    await user.click(button(/Claim update/));
    await waitFor(() => expect(button(/^Notifications/)).toHaveTextContent(/^$/));
    expect(limits).toEqual(["10", "10"]);
    expect(ids).toEqual(["new"]);
    expect(button(/Claim update/)).toBeVisible();
  });
});

it("distinguishes a failed recent list from an empty inbox", async () => {
  const { user } = setup(1);
  server.use(http.get(endpoint, () => new Response(null, { status: 503 })));
  await user.click(button(/^Notifications/));
  expect(await screen.findByText("Failed to load notifications.")).toBeVisible();
  expect(screen.queryByText("No notifications yet.")).toBeNull();
});

it("does not report an empty list while the first request is paused offline", async () => {
  onlineManager.setOnline(false);
  try {
    const user = page(<NotificationBell />, "customer");
    await user.click(button(/^Notifications/));
    expect(screen.queryByText("No notifications yet.")).toBeNull();
    expect(screen.getByText(/Loading/)).toBeVisible();
  } finally {
    cleanup();
    onlineManager.setOnline(true);
  }
});

it("reports a failed mark as read and clears the error on retry", async () => {
  const { user } = setup(1);
  server.use(http.post(endpoint + "/new/read", () => new Response(null, { status: 503 }), { once: true }));
  await user.click(button(/^Notifications/));
  await user.click(await screen.findByRole("button", { name: /Claim update/ }));
  expect(await screen.findByRole("alert")).toHaveTextContent(/could not mark as read/i);
  await user.click(button(/Claim update/));
  await waitFor(() => expect(button(/^Notifications/)).toHaveTextContent(/^$/));
  expect(screen.queryByRole("alert")).toBeNull();
});
