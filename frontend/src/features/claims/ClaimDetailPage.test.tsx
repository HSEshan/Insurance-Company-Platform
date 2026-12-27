import { Link } from "react-router-dom";
import { act, screen, waitFor } from "@testing-library/react";
import { http } from "msw";
import { describe, expect, it } from "vitest";
import { account, button, failure, field, ok, page } from "../../test/page";
import { API, server } from "../../test/server";

import { useAuthStore } from "../../stores/authStore";
import type { ClaimStatus, UserRole } from "../../types";
import { ClaimDetailPage } from "./ClaimDetailPage";

const endpoint = API + "/claims/test";
async function openClaim(status: ClaimStatus, role: UserRole) {
  server.use(
    http.get(endpoint, () => ok({
      id: "test", claim_number: "TEST-CLAIM", claim_type: "auto_collision", status, notes: [],
    })),
    http.get(API + "/claims/adjusters", () => ok([{ ...account, role: "adjuster" }])),
    http.get(API + "/documents", () => ok([])),
  );
  const user = page(<ClaimDetailPage />, role, "/claims/:id", "/claims/test");
  await screen.findByRole("heading", { name: "TEST-CLAIM" });
  return user;
}

const investigate = ["Request info", "Approve", "Reject", "Save note"];
const start = ["Start investigation", ...investigate];
const close = ["Close claim"];
const actions: Record<ClaimStatus, Partial<Record<UserRole, string[]>>> = {
  submitted: { manager: ["Assign"] },
  assigned: { adjuster: start, manager: start },
  investigating: { adjuster: investigate, manager: investigate },
  info_requested: { adjuster: start, manager: start },
  approved: { manager: ["Record payout"] },
  rejected: { customer: ["Dispute rejection"], agent: close, adjuster: close, manager: close },
  disputed: { manager: ["Uphold rejection", "Overturn → approve"] },
  paid: { agent: close, adjuster: close, manager: close },
  closed: {},
};

describe("ClaimDetailPage", () => {
  it("starts a different claim with empty approval and note fields", async () => {
    server.use(
      http.get(API + "/claims/:id", ({ params }) => ok({
        id: params.id, claim_number: params.id, claim_type: "auto_collision",
        status: "investigating", notes: [],
      })),
      http.get(API + "/documents", () => ok([])),
    );
    const user = page(<><Link to="/claims/B">Switch</Link><ClaimDetailPage /></>,
      "adjuster", "/claims/:id", "/claims/A");
    await screen.findByRole("heading", { name: "A" });
    await user.type(field("Approve amount"), "1250");
    await user.type(field("Add note"), "Claim A");
    await user.click(screen.getByText("Switch"));
    await screen.findByRole("heading", { name: "B" });
    expect(field("Approve amount")).toHaveValue("");
    expect(field("Add note")).toHaveValue("");
    expect(button("Approve")).toBeDisabled();
  });

  it("clears a saved note so it can't be filed twice, but keeps a refused one", async () => {
    let refuse = true;
    server.use(http.post(endpoint + "/notes", () => (refuse ? failure() : ok({}))));
    const user = await openClaim("investigating", "adjuster");
    await user.type(field("Add note"), "Called the garage");
    await user.click(button("Save note"));
    await screen.findByText("Request refused");
    expect(field("Add note")).toHaveValue("Called the garage");
    refuse = false;
    await user.click(button("Save note"));
    await waitFor(() => expect(field("Add note")).toHaveValue(""));
    expect(button("Save note")).toBeDisabled();
  });
  it.each(Object.keys(actions) as ClaimStatus[])("limits %s actions by role", async (status) => {
    await openClaim(status, "customer");
    for (const role of ["customer", "agent", "adjuster", "manager", "super_admin"] as const) {
      act(() => useAuthStore.getState().setAuth({ ...account, role }, "access", "refresh"));
      const expected = actions[status][role === "super_admin" ? "manager" : role] ?? [];
      expect(screen.queryAllByRole("button"), role).toHaveLength(expected.length);
      for (const name of expected) expect(button(name), role).toBeVisible();
    }
  });

  it.each([
    ["Approve", "Approve amount", "125.00", "approve", { approved_amount: "125.00" }],
    ["Reject", "Reject reason", "Excluded", "reject", { reason: "Excluded" }],
    ["Save note", "Add note", "Internal", "notes",
      { body: "Internal", note_type: "investigation", is_visible_to_customer: false }],
    ["Dispute rejection", "Reason", "New evidence", "dispute", { reason: "New evidence" }],
  ] as const)("requires input for %s and preserves it on refusal", async (name, label, value, path, expected) => {
    let body: unknown;
    server.use(http.post(endpoint + "/" + path, async ({ request }) => {
      body = await request.json();
      return failure();
    }));
    const user = path === "dispute"
      ? await openClaim("rejected", "customer")
      : await openClaim("investigating", "adjuster");
    expect(button(name)).toBeDisabled();
    await user.type(field(label), value);
    await user.click(button(name));
    expect(await screen.findByText("Request refused")).toBeVisible();
    expect(body).toEqual(expected);
    expect(field(label)).toHaveValue(value);
  });

  it("shows the fraud score to staff but not to customers", async () => {
    await openClaim("assigned", "adjuster");
    expect(screen.getByText("Fraud score")).toBeVisible();
    act(() => useAuthStore.getState().setAuth({ ...account, role: "customer" }, "access", "refresh"));
    expect(screen.queryByText("Fraud score")).toBeNull();
  });

  it("assigns the selected adjuster and refreshes available actions", async () => {
    let body: unknown;
    const user = await openClaim("submitted", "manager");
    server.use(http.post(endpoint + "/assign", async ({ request }) => {
      body = await request.json();
      server.use(http.get(endpoint, () => ok({
        id: "test", claim_number: "TEST-CLAIM", claim_type: "auto_collision", notes: [], status: "assigned",
      })));
      return ok({});
    }));
    expect(button("Assign")).toBeDisabled();
    await user.selectOptions(field("Adjuster"), await screen.findByRole("option", { name: /Test Fixture/ }));
    await user.click(button("Assign"));
    await screen.findByRole("button", { name: "Start investigation" });
    expect(body).toEqual({ adjuster_id: account.id });
    expect(screen.queryByRole("button", { name: "Assign" })).toBeNull();
  });
});

it("validates overturns, preserves refused amounts and returns focus on cancel", async () => {
  const bodies: unknown[] = [];
  let release!: () => void;
  const pending = new Promise<void>((resolve) => { release = resolve; });
  server.use(http.post(endpoint + "/resolve-dispute", async ({ request }) => {
    bodies.push(await request.json());
    await pending;
    return failure();
  }));
  const user = await openClaim("disputed", "manager");
  await user.click(button("Overturn → approve"));
  const amount = field("Approved amount");
  expect(amount).toHaveFocus();
  await user.click(button("Confirm"));
  expect(amount).toHaveAccessibleDescription("Enter an approved amount.");
  expect(bodies).toEqual([]);
  await user.type(amount, "150.00{Enter}");
  await waitFor(() => expect(bodies).toEqual([{ uphold_rejection: false, approved_amount: "150.00" }]));
  expect(amount).toBeDisabled();
  expect(button("Confirm")).toBeDisabled();
  expect(button("Cancel")).toBeDisabled();
  release();
  await screen.findByText("Request refused");
  expect(amount).toHaveValue("150.00");
  await user.click(button("Cancel"));
  expect(button("Overturn → approve")).toHaveFocus();
  await user.click(button("Overturn → approve"));
  expect(field("Approved amount")).toHaveValue("");
});
