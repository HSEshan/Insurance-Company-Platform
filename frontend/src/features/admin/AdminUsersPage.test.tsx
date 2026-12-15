import { screen, within } from "@testing-library/react";
import { http } from "msw";
import { describe, expect, it } from "vitest";
import { account, button, failure, field, ok, page } from "../../test/page";
import { API, server } from "../../test/server";

import { AdminUsersPage } from "./AdminUsersPage";

const users = API + "/admin/users";
const target = { ...account, id: "target", role: "manager" };
const staff = [
  target,
  { ...account, id: "agent", role: "agent", first_name: "Agent", email: "agent@example.test" },
  { ...account, id: "adjuster", role: "adjuster", first_name: "Adjuster", email: "adjuster@example.test" },
  { ...account, id: "inactive", role: "manager", is_active: false, first_name: "Inactive", email: "off@example.test" },
];

async function start() {
  server.use(
    http.get(users, () => ok(staff)),
    http.get(users + "/target/open-work", () => ok({
      policies: 1, open_claims: 2, requires_agent_reassign: true, requires_adjuster_reassign: true,
    })),
  );
  const user = page(<AdminUsersPage />, "super_admin");
  const row = within(await screen.findByRole("row", { name: /Test Fixture/ }));
  return { user, row };
}

async function create() {
  const { user } = await start();
  expect(button("Create staff account")).toBeDisabled();
  await user.type(field("Email"), "new@example.test");
  await user.type(field("First name"), "New");
  await user.type(field("Last name"), "Fixture");
  await user.selectOptions(field("Role"), "adjuster");
  await user.click(button("Create staff account"));
  return user;
}

describe("AdminUsersPage", () => {
  it("creates staff, clears the fields and dismisses the temporary password", async () => {
    let body: unknown;
    server.use(http.post(users, async ({ request }) => {
      body = await request.json();
      return ok({ user: { email: "new@example.test" }, temporary_password: "temporary-test", email_sent: false });
    }));
    const user = await create();
    await screen.findByText("temporary-test");
    expect(body).toEqual({
      email: "new@example.test", first_name: "New", last_name: "Fixture", phone: null, role: "adjuster",
    });
    expect(field("Email")).toHaveValue("");
    expect(field("Role")).toHaveValue("agent");
    expect(screen.getByText(/Email was not sent/)).toBeVisible();
    await user.click(button("Dismiss"));
    expect(screen.queryByText("temporary-test")).toBeNull();
  });

  it("preserves rejected staff details for correction", async () => {
    server.use(http.post(users, () => failure("Duplicate email", 409)));
    await create();
    expect(await screen.findByText("Duplicate email")).toBeVisible();
    expect(field("Email")).toHaveValue("new@example.test");
    expect(field("Role")).toHaveValue("adjuster");
  });

  it("offers only eligible active replacements and sends both assignments on deactivation", async () => {
    let body: unknown;
    server.use(http.post(users + "/target/deactivate", async ({ request }) => {
      body = await request.json();
      server.use(http.get(users, () => ok([{ ...target, is_active: false }])));
      return ok({});
    }));
    const { user, row } = await start();
    await user.click(row.getByRole("button", { name: "Deactivate" }));
    const policies = await screen.findByLabelText("Reassign policies to");
    const claims = field("Reassign claims to");
    expect(within(policies).getAllByRole("option")).toHaveLength(2);
    expect(within(claims).getAllByRole("option")).toHaveLength(2);
    await user.selectOptions(policies, "agent");
    await user.selectOptions(claims, "adjuster");
    await user.click(button("Confirm deactivate"));
    await screen.findByRole("row", { name: /Test Fixture.*Reactivate/ });
    expect(body).toEqual({ reassign_agent_id: "agent", reassign_adjuster_id: "adjuster" });
  });

  it("sends the new role with reassignment and retains choices on refusal", async () => {
    let body: unknown;
    server.use(http.patch(users + "/target", async ({ request }) => {
      body = await request.json();
      return failure("Replacement unavailable");
    }));
    const { user, row } = await start();
    await user.click(row.getByRole("button", { name: "Edit" }));
    expect(screen.queryByLabelText("Reassign claims to")).toBeNull();
    await user.selectOptions(screen.getAllByLabelText("Role")[1], "adjuster");
    await user.selectOptions(await screen.findByLabelText("Reassign policies to"), "agent");
    await user.selectOptions(field("Reassign claims to"), "adjuster");
    await user.click(button("Save changes"));
    expect(await screen.findByText("Replacement unavailable")).toBeVisible();
    expect(body).toEqual({
      first_name: "Test", last_name: "Fixture", role: "adjuster",
      reassign_agent_id: "agent", reassign_adjuster_id: "adjuster",
    });
    expect(field("Reassign policies to")).toHaveValue("agent");
    expect(field("Reassign claims to")).toHaveValue("adjuster");
  });
});
