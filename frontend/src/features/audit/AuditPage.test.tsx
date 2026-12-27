import { fireEvent, screen, waitFor } from "@testing-library/react";
import { http } from "msw";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { button, failure, field, ok, page } from "../../test/page";
import { API, server } from "../../test/server";
import { AuditPage } from "./AuditPage";

beforeEach(() => vi.stubEnv("TZ", "America/New_York"));
afterEach(() => vi.unstubAllEnvs());

it("filters and exports whole local days", async () => {
  expect(new Date("2026-12-01T00:00:00").getTimezoneOffset()).toBe(300);
  const ranges: (string | null)[][] = [];
  const range = (request: Request) => {
    const params = new URL(request.url).searchParams;
    return [params.get("date_from"), params.get("date_to")];
  };
  let exported: (string | null)[] = [];
  server.use(
    http.get(`${API}/audit`, ({ request }) => { ranges.push(range(request)); return ok([]); }),
    http.get(`${API}/audit/export`, ({ request }) => { exported = range(request); return failure(); }),
  );
  const user = page(<AuditPage />, "manager");

  fireEvent.change(field("From date"), { target: { value: "2026-12-01" } });
  fireEvent.change(field("To date"), { target: { value: "2026-12-01" } });

  const day = ["2026-12-01T05:00:00.000Z", "2026-12-02T04:59:59.999Z"];
  await waitFor(() => expect(ranges.at(-1)).toEqual(day));
  await user.click(button("Export CSV"));
  expect(await screen.findByText("Request refused")).toBeVisible();
  expect(exported).toEqual(day);
});

it("expands the returned before and after values by keyboard", async () => {
  server.use(http.get(API + "/audit", () => ok([{
    id: "1", entity_id: "abc", action: "claim.update",
    old_value: { status: "submitted", note: "[REDACTED]" },
    new_value: { status: "assigned", nested: { note: "end of long change" } },
  }])));
  const user = page(<AuditPage />, "manager");
  expect(await screen.findByText("submitted → assigned")).toBeVisible();
  const toggle = button("Show full change");
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  toggle.focus();
  await user.keyboard("{Enter}");
  expect(screen.getByText(/REDACTED/)).toBeVisible();
  expect(screen.getByText(/end of long change/)).toBeVisible();
  await user.keyboard(" ");
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByText(/end of long change/)).toBeNull();
});
