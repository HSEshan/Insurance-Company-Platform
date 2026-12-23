import { screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import { account, button, failure, field, ok, page, testClient } from "../../test/page";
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

async function start(client = testClient()) {
  server.use(
    http.get(users, () => ok(staff)),
    http.get(users + "/target/open-work", () => ok({
      policies: 1, open_claims: 2, requires_agent_reassign: true, requires_adjuster_reassign: true,
    })),
  );
  const user = page(<AdminUsersPage />, "super_admin", "/", "/", client);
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

  it("lists every account past the first page and offers replacements outside the role filter", async () => {
    const everyone = [
      ...Array.from({ length: 100 }, (_, i) => ({
        ...account, id: `agent-${i}`, role: "agent", first_name: `Agent${i}`,
      })),
      { ...target, role: "adjuster" },
      { ...account, id: "spare", role: "adjuster", first_name: "Spare" },
    ];
    server.use(
      http.get(users, ({ request }) => {
        const q = new URL(request.url).searchParams;
        const rows = everyone.filter((u) => !q.get("role") || u.role === q.get("role"));
        const from = (Number(q.get("page")) - 1) * Number(q.get("per_page"));
        return HttpResponse.json({
          success: true,
          data: rows.slice(from, from + Number(q.get("per_page"))),
          meta: { page: 1, per_page: 100, total: rows.length },
        });
      }),
      http.get(users + "/agent-0/open-work", () => ok({
        policies: 0, open_claims: 1, requires_agent_reassign: false, requires_adjuster_reassign: true,
      })),
    );
    const user = page(<AdminUsersPage />, "super_admin");
    expect(await screen.findByText("Spare Fixture")).toBeVisible();

    await user.selectOptions(field("Filter by role"), "agent");
    await waitFor(() => expect(screen.queryByText("Spare Fixture")).toBeNull());
    const row = within(screen.getByText("Agent0 Fixture").closest("tr")!);
    await user.click(row.getByRole("button", { name: "Deactivate" }));
    const claims = await screen.findByLabelText("Reassign claims to");
    expect(await within(claims).findByRole("option", { name: "Spare Fixture (adjuster)" })).toBeVisible();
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

it("moves focus to what a row button opens, and back again on Cancel", async () => {
  server.use(http.post(users + "/target/reset-password", () =>
    ok({ user: target, temporary_password: "temporary-test", email_sent: false })));
  const { user, row } = await start();
  const edit = row.getByRole("button", { name: "Edit" });
  await user.click(edit);
  expect(screen.getByRole("group", { name: `Edit ${target.email}` })).toHaveFocus();
  await user.click(button("Cancel"));
  expect(edit).toHaveFocus();
  await user.click(row.getByRole("button", { name: "Deactivate" }));
  expect(screen.getByRole("group", { name: `Deactivate ${target.email}` })).toHaveFocus();
  await user.click(row.getByRole("button", { name: "Reset pwd" }));
  expect(await screen.findByRole("group", { name: /Temporary password/ })).toHaveFocus();
});

it("says when no staff match the filters", async () => {
  server.use(http.get(users, () => ok([])));
  page(<AdminUsersPage />, "super_admin");
  expect(await screen.findByText("No staff match these filters.")).toBeVisible();
});

it("checks open work again after a hand-over", async () => {
  let checks = 0;
  const client = testClient();
  // As in the app: what was fetched moments ago is not fetched again by itself.
  client.setDefaultOptions({ queries: { retry: false, staleTime: 30_000 } });
  const { user, row } = await start(client);
  server.use(
    http.get(users + "/target/open-work", () => {
      checks++;
      return ok({ policies: 1, open_claims: 0, requires_agent_reassign: true, requires_adjuster_reassign: false });
    }),
    http.patch(users + "/target", () => ok(target)),
  );
  const deactivate = () => user.click(row.getByRole("button", { name: "Deactivate" }));
  await deactivate();
  await screen.findByText(/Open work: 1 policy/);
  await user.click(button("Cancel"));
  await user.click(row.getByRole("button", { name: "Edit" }));
  await user.click(button("Save changes"));
  await waitFor(() => expect(screen.queryByRole("group")).toBeNull());
  await deactivate();
  await waitFor(() => expect(checks).toBe(2));
});
