import { createHmac } from "node:crypto";
import { test, expect, type Page } from "@playwright/test";

/**
 * A new customer signs up, resets a forgotten password and turns on 2FA.
 * The reset step needs real mail: run the backend with VERIFICATION_EMAIL_PROVIDER=smtp
 * and set MAILHOG_URL (http://localhost:8025). Without it that step is skipped.
 */
test.describe.configure({ mode: "serial" });

const MAILHOG = process.env.MAILHOG_URL;
const email = `journey-${Date.now()}@example.com`;
const FIRST = "First-Pass-123!";
const SECOND = "Second-Pass-456!";
let password = FIRST;
let recoveryCode = "";
let secret = "";

/** RFC 6238 code; `steps` moves it by 30 s windows, because a code can be used only once. */
function totp(steps = 0): string {
  const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
  const bits = [...secret].map((c) => alphabet.indexOf(c).toString(2).padStart(5, "0")).join("");
  const key = Buffer.from(bits.match(/.{8}/g)!.map((b) => parseInt(b, 2)));
  const counter = Buffer.alloc(8);
  counter.writeBigUInt64BE(BigInt(Math.floor(Date.now() / 30_000) + steps));
  const mac = createHmac("sha1", key).update(counter).digest();
  const number = mac.readUInt32BE(mac[19] & 15) & 0x7fffffff;
  return String(number % 1_000_000).padStart(6, "0");
}

async function signIn(page: Page, attempt = password) {
  await page.goto("/login");
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill(attempt);
  await page.getByRole("button", { name: /sign in/i }).click();
}

test("signing up opens the dashboard", async ({ page }) => {
  await page.goto("/register");
  await page.locator("#first_name").fill("Journey");
  await page.locator("#last_name").fill("Tester");
  await page.locator("#email").fill(email);
  await page.locator("#date_of_birth").fill("1990-05-17");
  await page.locator("#password").fill(FIRST);
  await page.locator("form button[type=submit]").click();
  await expect(page).toHaveURL(/\/dashboard/);
  await page.goto("/profile");
  await expect(page.getByText(email).first()).toBeVisible();
});

test("a mailed link sets a new password, once", async ({ page, request }) => {
  test.skip(!MAILHOG, "MAILHOG_URL is not set");
  await page.goto("/forgot-password");
  await page.locator("#email").fill(email);
  await page.getByRole("button", { name: "Send reset link" }).click();
  await expect(page.getByRole("button", { name: "Send reset link" })).toHaveCount(0);

  let link = "";
  await expect(async () => {
    const found = await request.get(`${MAILHOG}/api/v2/search?kind=to&query=${email}`);
    const bodies = ((await found.json()).items as { Content: { Body: string } }[])
      .map((m) => m.Content.Body.replace(/=\r?\n/g, "").replace(/=3D/g, "="));
    link = bodies.join("\n").match(/\/reset-password\?token=[^\s"<]+/)?.[0] ?? "";
    expect(link).not.toBe("");
  }).toPass({ timeout: 20_000 });

  const set = async (next: string) => {
    await page.goto(link);
    await page.locator("#new_password").fill(next);
    await page.locator("#confirm_password").fill(next);
    await page.locator("form button[type=submit]").click();
  };
  await set(SECOND);
  await expect(page.locator("#new_password")).toHaveCount(0);
  expect(page.url()).not.toContain("token=");
  await set("Third-Pass-789!");
  await expect(page.getByRole("alert").first()).toBeVisible();

  await signIn(page, FIRST);
  await expect(page.getByText(/invalid email or password/i)).toBeVisible();
  password = SECOND;
  await signIn(page);
  await expect(page).toHaveURL(/\/dashboard/);
});

test("two-factor sign-in needs a fresh code or an unused recovery code", async ({ page }) => {
  await signIn(page);
  await expect(page).toHaveURL(/\/dashboard/);
  await page.goto("/security");
  // The authenticator app is the only method that needs no verified contact.
  await page.getByRole("button", { name: "Set up" }).and(page.locator(":enabled")).first().click();
  await page.locator("#confirm-password").fill(password);
  await page.locator("form", { has: page.locator("#confirm-password") }).locator("button[type=submit]").click();
  secret = (await page.getByText("Setup key").locator("xpath=following-sibling::p[1]").textContent())!.replace(/\s/g, "");
  await page.locator("#totp-code").fill(totp());
  await page.locator("form", { has: page.locator("#totp-code") }).locator("button[type=submit]").click();
  const codes = page.locator("ul.font-mono li");
  await expect(codes.first()).toBeVisible();
  recoveryCode = (await codes.first().textContent())!.trim();
  await page.getByRole("button", { name: "I've saved them" }).click();

  const verify = page.getByRole("button", { name: "Verify and sign in" });
  await page.getByRole("button", { name: "Sign out" }).click();
  await signIn(page);
  await page.locator("#mfa-code").fill("000000");
  await verify.click();
  await expect(page.getByRole("alert").first()).toBeVisible();
  await page.locator("#mfa-code").fill(totp(1));
  await verify.click();
  await expect(page).toHaveURL(/\/dashboard/);

  const recover = async () => {
    await page.getByRole("button", { name: "Sign out" }).click();
    await signIn(page);
    await page.getByRole("button", { name: /recovery code/i }).click();
    await page.locator("#mfa-code").fill(recoveryCode);
    await verify.click();
  };
  await recover();
  await expect(page).toHaveURL(/\/dashboard/);
  await recover();
  await expect(page.getByRole("alert").first()).toBeVisible();
  await expect(page).not.toHaveURL(/\/dashboard/);
});
