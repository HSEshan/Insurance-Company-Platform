import { act, fireEvent, screen } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import { button, failure, field, ok, page, testClient } from "../../test/page";
import { API, server } from "../../test/server";

import { ClaimSubmitPage } from "./ClaimSubmitPage";

async function start() {
  const policies = ["auto", "home", "life"].map((type) => ({
    id: type, policy_type: type, policy_number: "TEST-" + type,
  }));
  let filter: string | null = null;
  server.use(http.get(API + "/policies", ({ request }) => {
    filter = new URL(request.url).searchParams.get("status");
    return ok(policies);
  }));
  const user = page(<ClaimSubmitPage />, "customer");
  await screen.findByRole("option", { name: /TEST-auto/ });
  expect(filter).toBe("active");
  return user;
}

describe("ClaimSubmitPage", () => {
  it("requires a new selection when the chosen policy leaves the active list", async () => {
    const client = testClient();
    let active = [{ id: "p", policy_number: "TEST-P", policy_type: "home" }];
    server.use(
      http.get(API + "/policies", () => ok(active)),
      http.post(API + "/claims", () => failure("Inactive policy")),
    );
    const user = page(<ClaimSubmitPage />, "customer", "/", "/", client);
    await screen.findByRole("option", { name: /TEST-P/ });
    await user.selectOptions(field("Policy"), "p");
    await user.type(field("Description"), "Test event");
    active = [];
    await act(() => client.invalidateQueries({ queryKey: ["policies"] }));
    await screen.findByText(/no active policies/i);
    await user.click(button("Submit claim"));
    expect(screen.getByText("Select a policy.")).toBeVisible();
    expect(field("Description")).toHaveValue("Test event");
  });

  it("requires a policy and counts only trimmed description characters", async () => {
    const user = await start();
    await user.click(button("Submit claim"));
    expect(screen.getByText("Select a policy.")).toBeVisible();
    await user.selectOptions(field("Policy"), "auto");
    await user.type(field("Description"), " 123456789 ");
    await user.click(button("Submit claim"));
    expect(screen.getByText("Description must be at least 10 characters.")).toBeVisible();
  });

  it("drops incompatible claim types on policy changes", async () => {
    const user = await start();
    await user.selectOptions(field("Policy"), "auto");
    await user.selectOptions(field("Claim type"), "auto_liability");
    await user.selectOptions(field("Policy"), "home");
    expect(field("Claim type")).toHaveValue("home_dwelling");
    expect(screen.queryByRole("option", { name: /^auto / })).toBeNull();
    await user.selectOptions(field("Policy"), "life");
    expect(field("Claim type")).toHaveValue("life_death_benefit");
    expect(screen.queryByRole("option", { name: /^home / })).toBeNull();
  });

  it.each([true, false])("posts claim with optional fields filled=%s", async (filled) => {
    let body: unknown;
    server.use(http.post(API + "/claims", async ({ request }) => {
      expect(request.headers.get("Idempotency-Key")).toMatch(/^[\w-]{36}$/);
      body = await request.json();
      return ok({ id: "new-id" });
    }));
    const user = await start();
    await user.selectOptions(field("Policy"), "home");
    await user.selectOptions(field("Claim type"), "home_liability");
    fireEvent.change(field("Incident date"), { target: { value: "2026-01-02" } });
    if (filled) {
      await user.type(field(/Location/), "Test site");
      await user.type(field(/Estimated damage/), "123.40");
    }
    await user.type(field("Description"), "Test event");
    await user.click(button("Submit claim"));
    await screen.findByText("/claims/new-id");
    expect(body).toEqual({
      policy_id: "home", claim_type: "home_liability", incident_date: "2026-01-02",
      incident_location: filled ? "Test site" : null, estimated_damage: filled ? "123.40" : null,
      description: "Test event",
    });
  });

  it("keeps the description after a server rejection", async () => {
    server.use(http.post(API + "/claims", () => failure("Policy expired")));
    const user = await start();
    await user.selectOptions(field("Policy"), "auto");
    await user.type(field("Description"), "Test event");
    await user.click(button("Submit claim"));
    expect(await screen.findByText("Policy expired")).toBeVisible();
    expect(field("Description")).toHaveValue("Test event");
  });
});


it("selects an active policy beyond the first hundred", async () => {
  const rows = Array.from({ length: 101 }, (_, i) => ({
    policy_type: "auto", policy_number: `TEST-${i + 1}`, id: String(i + 1),
  }));
  server.use(http.get(API + "/policies", ({ request }) => {
    const params = new URL(request.url).searchParams;
    if (params.get("status") !== "active") return ok([]);
    const current = Number(params.get("page"));
    return HttpResponse.json({
      success: true, data: rows.slice((current - 1) * 100, current * 100),
      meta: { page: current, per_page: 100, total: rows.length },
    });
  }));
  const user = page(<ClaimSubmitPage />, "customer");
  await screen.findByRole("option", { name: /TEST-101/ });
  await user.selectOptions(field("Policy"), "101");
  expect(field("Policy")).toHaveValue("101");
});
