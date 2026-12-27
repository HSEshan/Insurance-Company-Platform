import { expect, test, type Page } from "@playwright/test";

async function signIn(page: Page, role: "customer" | "manager") {
  await page.goto("/");
  await page.getByRole("button", { name: new RegExp(`enter as ${role}`, "i") }).click();
  await expect(page).toHaveURL(/\/dashboard/);
}

test("payments return to the last remaining filtered page", async ({ page }) => {
  await page.clock.install();
  await signIn(page, "manager");
  const requested: number[] = [];
  await page.route("**/payments?*", async (route) => {
    const params = new URL(route.request().url()).searchParams;
    const current = Number(params.get("page"));
    const size = Number(params.get("per_page"));
    const filtered = params.get("status") === "pending";
    if (filtered) requested.push(current);
    // The last pending payment clears as the user opens page three.
    const total = filtered ? 2 * size + (requested.includes(3) ? 0 : 1) : 1;
    const data = Array.from({ length: Math.min(size, total - (current - 1) * size) }, (_, i) => ({
      id: String((current - 1) * size + i),
      reference_number: `PAY-${current}-${i}`,
      status: "pending",
      payment_type: "premium",
      created_at: "2026-12-01T12:00:00Z",
      amount: "50.00",
    }));
    await route.fulfill({ json: { success: true, data, meta: { total }, error: null } });
  });
  await page.getByRole("link", { name: /^payments$/i }).click();
  await page.getByLabel("Filter by status").selectOption("pending");
  const next = page.getByRole("button", { name: "Next" });
  await expect(page.getByText("Page 1 of 3")).toBeVisible();
  await next.click();
  await expect(page.getByRole("cell", { name: "PAY-2-0", exact: true })).toBeVisible();
  // Let the cached second page expire so returning to it requests the new total.
  await page.clock.fastForward(31_000);
  await next.click();
  await expect(page.getByText("Page 2 of 2")).toBeVisible();
  await expect(next).toBeDisabled();
  await expect(page.getByRole("cell", { name: "PAY-2-0", exact: true })).toBeVisible();
  expect(requested).toEqual([1, 2, 3, 2]);
});

test("chat restores a failed repeat of an earlier delivered message", async ({ page }) => {
  await signIn(page, "customer");
  const attempts: string[] = [];
  await page.route("**/chat/sessions/*/messages", async (route) => {
    attempts.push(route.request().postDataJSON().body);
    if (attempts.length === 2) await route.fulfill({ status: 503, json: {} });
    else await route.continue();
  });
  await page.getByRole("button", { name: "Open chat" }).click();
  const draft = page.getByRole("textbox", { name: "Message" });
  const send = page.getByRole("button", { name: "Send", exact: true });
  const text = "How do I file a claim?";
  const delivered = page.getByRole("log").getByText(text, { exact: true });
  await draft.fill(text);
  await send.click();
  await expect(delivered).toBeVisible();
  await expect(draft).toHaveValue("");
  await draft.fill(text);
  const refreshed = page.waitForResponse(/\/chat\/sessions\/[^/]+$/);
  await send.click();
  expect((await refreshed).ok()).toBe(true);
  await expect(page.getByRole("alert")).toBeVisible();
  await expect(draft).toHaveValue(text);
  await expect(delivered).toHaveCount(1);
  expect(attempts).toEqual([text, text]);
});

async function openBell(page: Page) {
  await signIn(page, "customer");
  const data = ["Policy ready", "Claim updated"].map((title, index) => ({
    id: String(index + 1),
    title,
    body: "View details",
    is_read: false,
    created_at: "2026-12-01T12:00:00Z",
  }));
  await page.route("**/notifications?*", (route) =>
    route.fulfill({ json: { success: true, data, meta: { total: 2 }, error: null } }),
  );
  await page.getByRole("button", { name: "Notifications" }).click();
  return page.getByRole("button", { name: /Policy ready/ });
}

test("a failed notification read invites a retry", async ({ page }) => {
  const first = await openBell(page);
  await page.route("**/notifications/1/read", (route) =>
    route.fulfill({ status: 503, json: {} }), { times: 1 });
  const sent = page.waitForRequest("**/notifications/1/read");
  await first.click();
  expect((await sent).method()).toBe("POST");
  await expect(page.getByRole("alert")).toHaveText("Could not mark as read. Try again.");
  await expect(first).toBeEnabled();
});

test("a pending read blocks only repeat clicks on that notification", async ({ page }) => {
  const first = await openBell(page);
  const reads: string[] = [];
  let release!: () => void;
  const pending = new Promise<void>((resolve) => { release = resolve; });
  await page.route("**/notifications/*/read", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    reads.push(`${request.method()} ${path.split("/").at(-2)}`);
    await pending;
    await route.fulfill({ status: 204 });
  });
  try {
    await first.click();
    await expect(first).toBeDisabled();
    // A real second click bypasses Playwright's wait for aria-disabled to clear.
    await first.click({ force: true });
    await page.getByRole("button", { name: /Claim updated/ }).click();
    await expect.poll(() => reads).toEqual(["POST 1", "POST 2"]);
  } finally {
    release();
  }
});
