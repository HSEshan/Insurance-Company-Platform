import { test, expect, type Browser, type Page } from "@playwright/test";

/**
 * One policy from quote to closed claim, through the real UI and a seeded stack.
 * The steps build on each other, so they run in order and stop at the first failure.
 */
test.describe.configure({ mode: "serial" });

type Role = "customer" | "agent" | "adjuster" | "manager";
const pages = new Map<Role, Page>();
const problems: string[] = [];
const REJECT_REASON = "Outside the policy period";

async function as(browser: Browser, role: Role): Promise<Page> {
  const known = pages.get(role);
  if (known) return known;
  const context = await browser.newContext();
  const page = await context.newPage();
  page.on("pageerror", (e) => problems.push(`${role}: ${e.message}`));
  page.on("response", (r) => {
    if (r.status() >= 500) problems.push(`${role}: ${r.status()} ${r.url()}`);
  });
  await page.goto("/");
  await page.getByRole("button", { name: new RegExp(`enter as ${role}`, "i") }).click();
  await expect(page).toHaveURL(/\/dashboard/);
  pages.set(role, page);
  return page;
}

/** The value next to a label in a detail list. */
const row = (page: Page, label: string) =>
  page.locator("dl > div").filter({ has: page.getByText(label, { exact: true }) }).locator("dd");

const stat = (page: Page, label: string) =>
  page.getByText(label, { exact: true }).locator("xpath=following-sibling::p");

let policyUrl = "";
let policyNumber = "";

async function fileClaim(browser: Browser, description: string): Promise<string> {
  const page = await as(browser, "customer");
  await page.goto("/claims/new");
  const option = page.locator("#policy_id option", { hasText: policyNumber });
  await page.locator("#policy_id").selectOption((await option.getAttribute("value"))!);
  await page.locator("#estimate").fill("1200.00");
  await page.locator("#description").fill(description);
  await page.getByRole("button", { name: "Submit claim" }).dblclick();
  await expect(page).toHaveURL(/\/claims\/[0-9a-f-]{36}/);
  return new URL(page.url()).pathname;
}

async function assign(browser: Browser, claim: string) {
  const manager = await as(browser, "manager");
  await manager.goto(claim);
  const option = manager.locator("#adj option", { hasText: "adjuster@insureco.com" });
  await manager.locator("#adj").selectOption((await option.getAttribute("value"))!);
  await manager.getByRole("button", { name: "Assign", exact: true }).click();
  await expect(manager.locator("#adj")).toBeHidden();
}

test.afterAll(async () => {
  for (const page of pages.values()) await page.context().close();
});

test("an agent quotes, and a manager approves and binds", async ({ browser }) => {
  const agent = await as(browser, "agent");
  await agent.goto("/quotes/new");
  const customer = agent.locator("#customer_id option", { hasText: "customer@insureco.com" });
  await agent.locator("#customer_id").selectOption((await customer.getAttribute("value"))!);
  // Enter on Next must stop at the next step, not run through to a saved quote.
  await agent.getByRole("button", { name: "Next" }).focus();
  for (let i = 0; i < 4; i++) await agent.keyboard.press("Enter");
  await expect(agent.getByText("Step 2 of 4")).toBeVisible();
  await agent.getByRole("button", { name: "Next" }).click();
  await agent.getByRole("button", { name: "Next" }).click();
  await agent.getByRole("button", { name: "Create quote" }).dblclick();
  await expect(agent).toHaveURL(/\/quotes\/[0-9a-f-]{36}/);
  await agent.getByRole("button", { name: "Submit for review" }).click();
  await expect(agent.getByRole("button", { name: "Submit for review" })).toBeHidden();

  const manager = await as(browser, "manager");
  await manager.goto(new URL(agent.url()).pathname);
  await manager.getByRole("button", { name: "Approve" }).click();
  await manager.locator("#payment_frequency").selectOption("quarterly");
  await manager.getByRole("button", { name: "Bind policy" }).click();
  await expect(manager).toHaveURL(/\/policies\/[0-9a-f-]{36}/);
  policyUrl = new URL(manager.url()).pathname;
  await expect(manager.getByText("0/4")).toBeVisible();
  policyNumber = (await manager.getByRole("heading", { level: 2 }).textContent())!.trim();
  expect(policyNumber).toMatch(/^AUTO-/);
});

test("the declaration page is filed and can be downloaded", async ({ browser }) => {
  const customer = await as(browser, "customer");
  const file = customer.getByRole("row", { name: /declaration-.*\.pdf/ });
  await expect(async () => {
    await customer.goto(policyUrl);
    await expect(file).toBeVisible({ timeout: 3_000 });
  }).toPass({ timeout: 30_000 });
  const download = customer.waitForEvent("download");
  await file.getByRole("button", { name: "Download" }).click();
  expect((await download).suggestedFilename()).toMatch(/^declaration-.*\.pdf$/);
});

test("a payment is recorded once, has a receipt and can be voided", async ({ browser }) => {
  const manager = await as(browser, "manager");
  await manager.goto(policyUrl);
  const before = await stat(manager, "Outstanding").textContent();
  await manager.getByRole("button", { name: "Record payment" }).first().click();
  await manager.locator("#pay-amount").fill("10.25");
  await manager.locator("form").getByRole("button", { name: "Record payment" }).dblclick();
  await expect(stat(manager, "Collected")).toHaveText("$10.25");
  const payments = manager.getByRole("button", { name: "Void" });
  await expect(payments).toHaveCount(1);

  const download = manager.waitForEvent("download");
  await manager.getByRole("button", { name: /receipt/i }).click();
  expect((await download).suggestedFilename()).toMatch(/\.pdf$/);

  manager.once("dialog", (d) => void d.accept("Entered twice"));
  await payments.click();
  await expect(payments).toHaveCount(0);
  await expect(stat(manager, "Collected")).toHaveText("$0.00");
  await expect(stat(manager, "Outstanding")).toHaveText(before!);
});

test("an endorsement changes the premium", async ({ browser }) => {
  const manager = await as(browser, "manager");
  await manager.goto(policyUrl);
  const before = await row(manager, "Annual premium").textContent();
  await manager.locator("#end_impact").fill("25.00");
  await manager.locator("#end_desc").fill("Journey test");
  await manager.getByRole("button", { name: "Request endorsement" }).click();
  await manager.getByRole("button", { name: "Approve", exact: true }).click();
  await expect(manager.getByRole("button", { name: "Approve", exact: true })).toHaveCount(0);
  await expect(row(manager, "Annual premium")).not.toHaveText(before!);
});

test("a claim goes from filing to closed", async ({ browser }) => {
  const claim = await fileClaim(browser, "Rear bumper damaged in a car park");
  const customer = await as(browser, "customer");
  await customer.locator("input[type=file]").setInputFiles({
    name: "damage.txt",
    mimeType: "text/plain",
    buffer: Buffer.from("photo notes"),
  });
  await expect(customer.getByRole("row", { name: /damage\.txt/ })).toBeVisible();

  await assign(browser, claim);
  const adjuster = await as(browser, "adjuster");
  await adjuster.goto(claim);
  await adjuster.getByRole("button", { name: "Start investigation" }).click();
  await adjuster.locator("#note").fill("Internal journey note");
  await adjuster.getByRole("button", { name: "Save note" }).click();
  await expect(adjuster.getByText("Internal journey note")).toBeVisible();
  await adjuster.locator("#amt").fill("900.50");
  await adjuster.getByRole("button", { name: "Approve", exact: true }).click();
  await expect(row(adjuster, "Approved")).toHaveText("$900.50");

  const manager = await as(browser, "manager");
  await manager.goto(claim);
  await manager.getByRole("button", { name: "Record payout" }).click();
  await expect(row(manager, "Payout")).toHaveText("$900.50");
  await manager.getByRole("button", { name: "Close claim" }).click();
  await expect(manager.getByRole("button", { name: "Close claim" })).toHaveCount(0);

  await customer.goto(claim);
  await expect(row(customer, "Payout")).toHaveText("$900.50");
  await expect(customer.getByText("Internal journey note")).toHaveCount(0);
  await expect(customer.getByText("Fraud score")).toHaveCount(0);
  await expect(customer.getByRole("row", { name: /decision|letter/i }).first()).toBeVisible();
});

test("a rejected claim can be disputed and overturned", async ({ browser }) => {
  const claim = await fileClaim(browser, "Windscreen chip");
  await assign(browser, claim);
  const adjuster = await as(browser, "adjuster");
  await adjuster.goto(claim);
  await adjuster.locator("#rej").fill(REJECT_REASON);
  await adjuster.getByRole("button", { name: "Reject", exact: true }).click();
  await expect(adjuster.locator("#rej")).toBeHidden();

  const customer = await as(browser, "customer");
  await customer.goto(claim);
  await expect(customer.getByText(REJECT_REASON).first()).toBeVisible();
  await customer.locator("#disp").fill("It happened during the term");
  await customer.getByRole("button", { name: "Dispute rejection" }).click();
  await expect(customer.locator("#disp")).toBeHidden();

  const manager = await as(browser, "manager");
  await manager.goto(claim);
  await manager.getByRole("button", { name: /Overturn/ }).click();
  await manager.getByLabel("Approved amount").fill("150.00");
  await manager.getByRole("button", { name: "Confirm" }).click();
  await expect(row(manager, "Approved")).toHaveText("$150.00");
});

test("no page is wider than a phone", async ({ browser }) => {
  const paths: Record<Role, string[]> = {
    customer: ["/dashboard", "/policies", policyUrl, "/claims", "/claims/new", "/profile", "/security", "/notifications"],
    agent: ["/dashboard", "/customers", "/quotes", "/quotes/new", "/payments"],
    adjuster: ["/dashboard", "/claims"],
    manager: ["/dashboard", policyUrl, "/reports", "/audit", "/payments"],
  };
  const wide: string[] = [];
  for (const role of Object.keys(paths) as Role[]) {
    const page = await as(browser, role);
    await page.setViewportSize({ width: 390, height: 844 });
    for (const path of paths[role]) {
      await page.goto(path);
      await page.waitForLoadState("networkidle");
      const over = await page.evaluate(
        () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
      );
      if (over > 0) wide.push(`${role} ${path}: ${over}px`);
    }
  }
  expect(wide).toEqual([]);
});

test("typing in a search asks the server once", async ({ browser }) => {
  const agent = await as(browser, "agent");
  await agent.goto("/customers");
  await agent.waitForLoadState("networkidle");
  const asked: string[] = [];
  agent.on("request", (r) => {
    if (r.method() === "GET" && r.url().includes("/customers?")) asked.push(r.url());
  });
  await agent.getByLabel("Search customers").pressSequentially("customer@ins", { delay: 40 });
  await expect(agent.getByText("customer@insureco.com").first()).toBeVisible();
  await expect(agent.getByText("homeowner@insureco.com")).toHaveCount(0);
  expect(asked).toHaveLength(1);
});

test("signing out leaves nothing for the next person on the same tab", async ({ browser }) => {
  const page = await as(browser, "customer");
  await page.setViewportSize({ width: 1280, height: 800 });
  await page.goto(policyUrl);
  await expect(page.getByText(policyNumber).first()).toBeVisible();
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page).not.toHaveURL(/policies/);
  await page.goto("/login");
  await page.getByLabel("Email").fill("homeowner@insureco.com");
  await page.getByLabel("Password").fill("Customer123!");
  await page.getByRole("button", { name: /sign in/i }).click();
  await expect(page).toHaveURL(/\/dashboard/);
  await page.getByRole("link", { name: "Policies", exact: true }).click();
  await expect(page.getByRole("heading", { name: /polic/i }).first()).toBeVisible();
  await page.waitForLoadState("networkidle");
  await expect(page.getByText(policyNumber)).toHaveCount(0);
  await page.goto(policyUrl);
  await expect(page.getByText("Annual premium")).toHaveCount(0);
  await expect(page.getByRole("alert").first()).toBeVisible();
});

test("nothing crashed and no request got a server error", () => {
  expect(problems).toEqual([]);
});
