import { screen, waitFor } from "@testing-library/react";
import { http } from "msw";
import { afterEach, describe, expect, it, vi } from "vitest";
import { button, failure, field, ok, page } from "../../test/page";
import { API, server } from "../../test/server";

import type { UserRole } from "../../types";
import { BillingCard } from "./BillingCard";

const due = {
  id: "due", policy_id: "test", due_date: "2026-01-01", amount_due: "100.00",
  amount_paid: "25.00", balance: "75.00", status: "partial", created_at: "2025-12-01",
};
const schedules = [
  { ...due, id: "paid", status: "paid", balance: "0", amount_paid: "100" },
  { ...due, id: "waived", status: "waived", due_date: "2025-12-01" },
  due,
];
const history = API + "/policies/test/payments";
const payment = {
  id: "entry", amount: "25.00", status: "completed", method: "ach",
  reference_number: "TEST-PAYMENT", created_at: "2026-01-01",
};

function billing(role: UserRole) {
  server.use(http.get(history, () => ok([payment])));
  return page(<BillingCard policyId="test" schedules={schedules} />, role);
}

afterEach(() => { vi.restoreAllMocks(); });

describe("BillingCard", () => {
  it("prevents switching installments while a pending save can close the form", async () => {
    let finish!: () => void;
    const pending = new Promise<void>((resolve) => { finish = resolve; });
    server.use(
      http.get(history, () => ok([])),
      http.post(API + "/payments", async () => { await pending; return ok({}); }),
    );
    const user = page(<BillingCard policyId="test" schedules={[
      due, { ...due, id: "next", due_date: "2026-02-01" },
    ]} />, "agent");
    const [first, second] = screen.getAllByRole("button", { name: "Record payment" });
    await user.click(first);
    await user.click(screen.getAllByRole("button", { name: "Record payment" })[1]);
    try {
      await user.click(second);
      expect(first).toHaveTextContent("Cancel");
      expect(field("Amount")).toBeDisabled();
    } finally {
      finish();
    }
    await screen.findByText("No payments recorded yet.");
    await waitFor(() => expect(second).toBeEnabled());
    await user.click(second);
    expect(second).toHaveTextContent("Cancel");
  });

  it("does not offer to void a stale payment when history refresh fails", async () => {
    vi.spyOn(window, "prompt").mockReturnValue("Duplicate");
    const user = billing("manager");
    server.use(http.post(API + "/payments/entry/void", () => {
      server.use(http.get(history, () => failure("Unavailable", 500)));
      return ok({});
    }));
    await user.click(await screen.findByRole("button", { name: "Void" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/payment history/i);
    expect(screen.queryByText("TEST-PAYMENT")).toBeNull();
    expect(screen.queryByRole("button", { name: "Void" })).toBeNull();
  });

  it("reports a failed first history request even without installments", async () => {
    server.use(http.get(history, () => failure("Unavailable", 500)));
    page(<BillingCard policyId="test" schedules={[]} />, "customer");
    expect(await screen.findByRole("alert")).toHaveTextContent(/payment history/i);
    expect(screen.queryByText("No payments recorded yet.")).toBeNull();
    expect(screen.getByText("Outstanding").nextElementSibling).toHaveTextContent("$0.00");
  });

  it("keeps payment history read-only for customers", async () => {
    billing("customer");
    await screen.findByText("TEST-PAYMENT");
    expect(screen.queryByRole("button", { name: /Void|Record payment/ })).toBeNull();
  });

  it("records only the remaining balance by default and refreshes history", async () => {
    let body: unknown;
    const user = billing("agent");
    server.use(http.post(API + "/payments", async ({ request }) => {
      expect(request.headers.get("Idempotency-Key")).toMatch(/^[\w-]{36}$/);
      body = await request.json();
      server.use(http.get(history, () => ok([{ ...payment, reference_number: "NEW" }])));
      return ok({});
    }));
    await screen.findByText("TEST-PAYMENT");
    expect(screen.queryByRole("button", { name: "Void" })).toBeNull();
    await user.click(button("Record payment"));
    expect(field("Amount")).toHaveValue(75);
    await user.click(button("Record payment"));
    await screen.findByText("NEW");
    expect(body).toEqual({ schedule_id: "due", amount: "75.00", method: "ach" });
    expect(screen.queryByLabelText("Amount")).toBeNull();
  });

  it.each(["check", "wire"])("requires a reference for %s and retains refused payments", async (method) => {
    const bodies: unknown[] = [];
    server.use(http.post(API + "/payments", async ({ request }) => {
      expect(request.headers.get("Idempotency-Key")).toMatch(/^[\w-]{36}$/);
      bodies.push(await request.json());
      return failure("Duplicate reference");
    }));
    const user = billing("agent");
    await user.click(button("Record payment"));
    await user.selectOptions(field("Method"), method);
    await user.click(button("Record payment"));
    expect(field("Reference number")).toBeInvalid();
    await user.type(field("Reference number"), "TEST");
    await user.clear(field("Amount"));
    await user.type(field("Amount"), "5.25");
    await user.click(button("Record payment"));
    await screen.findByText("Duplicate reference");
    expect(field("Reference number")).toHaveValue("TEST");
    expect(bodies).toEqual([{ schedule_id: "due", method, amount: "5.25", reference_number: "TEST" }]);
  });

  it("resets amount, method and reference after cancel", async () => {
    const user = billing("manager");
    await user.click(button("Record payment"));
    await user.selectOptions(field("Method"), "wire");
    await user.type(field("Reference number"), "TEST");
    await user.clear(field("Amount"));
    await user.click(button("Cancel"));
    await user.click(button("Record payment"));
    expect(field("Amount")).toHaveValue(75);
    expect(field("Method")).toHaveValue("ach");
    expect(field("Reference (optional)")).toHaveValue("");
  });

  it("ignores a dismissed void prompt then voids once with a reason", async () => {
    vi.spyOn(window, "prompt").mockReturnValueOnce(null).mockReturnValueOnce("Duplicate");
    const bodies: unknown[] = [];
    const user = billing("manager");
    server.use(http.post(API + "/payments/entry/void", async ({ request }) => {
      bodies.push(await request.json());
      server.use(http.get(history, () => ok([{ ...payment, status: "voided" }])));
      return ok({});
    }));
    await user.click(await screen.findByRole("button", { name: "Void" }));
    await user.click(button("Void"));
    await screen.findByText(/voided/i);
    expect(bodies).toEqual([{ reason: "Duplicate" }]);
    expect(screen.queryByRole("button", { name: "Void" })).toBeNull();
  });
});

it("counts waived collections but excludes waived balances and dates", async () => {
  billing("agent");
  await screen.findByText("TEST-PAYMENT");
  expect(screen.getByText("Collected").nextElementSibling).toHaveTextContent("$150.00");
  expect(screen.getByText("Outstanding").nextElementSibling).toHaveTextContent("$75.00");
  expect(screen.getByText("Next due 2026-01-01")).toBeVisible();
});
