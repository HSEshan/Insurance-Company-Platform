import { Link } from "react-router-dom";
import { screen } from "@testing-library/react";
import { http } from "msw";
import { describe, expect, it, vi } from "vitest";
import { button, failure, field, ok, page } from "../../test/page";
import { API, server } from "../../test/server";

import type { UserRole } from "../../types";
import { PolicyDetailPage } from "./PolicyDetailPage";

const endpoint = API + "/policies/test";
const policy = {
  id: "test", policy_number: "TEST-POLICY", policy_type: "auto", payment_frequency: "monthly",
  beneficiaries: [], premium_schedules: [], annual_premium: "500",
};

async function openPolicy(role: UserRole, status: string, payments = vi.fn(() => ok([]))) {
  server.use(
    http.get(endpoint, () => ok({ ...policy, status })),
    http.get(endpoint + "/endorsements", () => ok([])),
    http.get(endpoint + "/payments", payments),
    http.get(API + "/documents", () => ok([])),
  );
  const user = page(<PolicyDetailPage />, role, "/policies/:id", "/policies/test");
  await screen.findByRole("heading", { name: policy.policy_number });
  return user;
}

describe("PolicyDetailPage", () => {
  it("keeps a new endorsement draft typed while the previous request completes", async () => {
    let finish!: () => void;
    const pending = new Promise<void>((resolve) => { finish = resolve; });
    server.use(http.post(endpoint + "/endorsements", async () => {
      await pending;
      return ok({});
    }));
    const user = await openPolicy("agent", "active");
    await user.type(field("Description"), "First");
    await user.click(button("Request endorsement"));
    await user.clear(field("Description"));
    await user.type(field("Description"), "Second");
    await user.clear(field(/Premium impact/));
    await user.type(field(/Premium impact/), "25");
    finish();
    await vi.waitFor(() => expect(button("Request endorsement")).toBeEnabled());
    expect(field("Description")).toHaveValue("Second");
    expect(field(/Premium impact/)).toHaveValue("25");
  });

  it("does not carry a cancellation into another policy", async () => {
    server.use(
      http.get(API + "/policies/:id", ({ params }) => ok({
        ...policy, id: params.id, policy_number: params.id, status: "active",
      })),
      http.get(API + "/policies/:id/endorsements", () => ok([])),
      http.get(API + "/policies/:id/payments", () => ok([])),
      http.get(API + "/documents", () => ok([])),
    );
    const user = page(<><Link to="/policies/B">Switch</Link><PolicyDetailPage /></>,
      "agent", "/policies/:id", "/policies/A");
    await screen.findByRole("heading", { name: "A" });
    await user.click(button(/Cancel policy/));
    await user.type(field("Reason"), "Sold vehicle");
    await user.click(screen.getByText("Switch"));
    await screen.findByRole("heading", { name: "B" });
    expect(screen.queryByRole("button", { name: "Confirm cancel" })).toBeNull();
    await user.click(button(/Cancel policy/));
    expect(field("Reason")).toHaveValue("");
  });

  it("skips payment history for adjusters", async () => {
    const payments = vi.fn(() => ok([]));
    await openPolicy("adjuster", "active", payments);
    expect(screen.queryByText("Payment history")).toBeNull();
    expect(payments).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: /Void|Record payment/ })).toBeNull();
  });

  it("loads payment history for customers", async () => {
    await openPolicy("customer", "active");
    expect(await screen.findByText("No payments recorded yet.")).toBeVisible();
  });

  it("requires a reason and refreshes the cancelled policy", async () => {
    let body: unknown;
    server.use(http.post(endpoint + "/cancel", async ({ request }) => {
      body = await request.json();
      server.use(http.get(endpoint, () => ok({
        ...policy, status: "cancelled", cancellation_reason: "Test reason",
      })));
      return ok({});
    }));
    const user = await openPolicy("agent", "active");
    await user.click(button(/Cancel policy/));
    await user.type(field("Reason"), " ");
    expect(button("Confirm cancel")).toBeDisabled();
    await user.clear(field("Reason"));
    await user.type(field("Reason"), "Test reason");
    await user.click(button("Confirm cancel"));
    expect(await screen.findByText("Test reason")).toBeVisible();
    expect(body).toEqual({ reason: "Test reason" });
    expect(screen.queryByRole("button", { name: "Confirm cancel" })).toBeNull();
  });

  it("lets an agent abandon cancellation of a lapsed policy without reinstating", async () => {
    const user = await openPolicy("agent", "lapsed");
    expect(screen.queryByRole("button", { name: /Reinstate/ })).toBeNull();
    await user.click(button(/Cancel policy/));
    await user.click(button("Never mind"));
    expect(screen.queryByLabelText("Reason")).toBeNull();
    expect(button(/Cancel policy/)).toBeEnabled();
  });

  it("restores active policy actions after reinstatement", async () => {
    server.use(http.post(endpoint + "/reinstate", () => {
      server.use(http.get(endpoint, () => ok({ ...policy, status: "active" })));
      return ok({});
    }));
    const user = await openPolicy("manager", "lapsed");
    expect(screen.queryByRole("button", { name: "Request endorsement" })).toBeNull();
    await user.click(button("Reinstate to active"));
    await screen.findByRole("button", { name: "Request endorsement" });
    expect(screen.queryByRole("button", { name: /Reinstate/ })).toBeNull();
  });

  it("keeps reinstatement available after refusal", async () => {
    server.use(http.post(endpoint + "/reinstate", () => failure("Balance overdue")));
    const user = await openPolicy("super_admin", "lapsed");
    await user.click(button("Reinstate to active"));
    expect(await screen.findByText("Balance overdue")).toBeVisible();
    expect(button("Reinstate to active")).toBeEnabled();
  });

  it("hides both lifecycle actions from customers on lapsed policies", async () => {
    await openPolicy("customer", "lapsed");
    expect(screen.queryByRole("button", { name: /Reinstate|Cancel policy/ })).toBeNull();
  });
});

it("reuses a partial payment key after switching between cached policies", async () => {
  const keys: (string | null)[] = [];
  server.use(
    http.get(API + "/policies/:id", ({ params }) => ok({
      ...policy, id: params.id, policy_number: params.id, status: "active",
      premium_schedules: [{
        id: params.id + "-due", due_date: "2026-01-01", amount_due: "100",
        amount_paid: "0", balance: "100", status: "due",
      }],
    })),
    http.get(API + "/policies/:id/endorsements", () => ok([])),
    http.get(API + "/policies/:id/payments", () => ok([])),
    http.get(API + "/documents", () => ok([])),
    http.post(API + "/payments", ({ request }) => {
      keys.push(request.headers.get("Idempotency-Key"));
      return failure("Response lost", 503);
    }),
  );
  const user = page(<><Link to="/policies/A">Open A</Link>
    <Link to="/policies/B">Open B</Link><PolicyDetailPage /></>,
    "agent", "/policies/:id", "/policies/B");
  for (let attempt = 0; attempt < 2; attempt++) {
    await screen.findByRole("heading", { name: "B" });
    await user.click(screen.getByText("Open A"));
    await screen.findByRole("heading", { name: "A" });
    await user.click(button("Record payment"));
    await user.clear(field("Amount"));
    await user.type(field("Amount"), "25");
    await user.click(button("Record payment"));
    await screen.findByText("Response lost");
    await user.click(screen.getByText("Open B"));
  }
  expect(keys[0]).toBeTruthy();
  expect(keys).toEqual([keys[0], keys[0]]);
});

it("starts both detail requests while the reinstated policy is still loading", async () => {
  const user = await openPolicy("manager", "lapsed");
  const started: string[] = [];
  let release!: () => void;
  const pending = new Promise<void>((resolve) => { release = resolve; });
  server.use(
    http.post(endpoint + "/reinstate", () => ok({})),
    http.get(endpoint, async () => {
      started.push("policy");
      await pending;
      return ok({ ...policy, status: "active" });
    }),
    http.get(endpoint + "/endorsements", () => {
      started.push("endorsements");
      return ok([]);
    }),
  );
  try {
    await user.click(button("Reinstate to active"));
    await vi.waitFor(() => expect(started.sort()).toEqual(["endorsements", "policy"]));
  } finally {
    release();
  }
  await screen.findByRole("button", { name: "Request endorsement" });
});
