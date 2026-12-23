import { fireEvent, screen } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import { account, button, failure, field, ok, page } from "../../test/page";
import { API, server } from "../../test/server";

import { QuoteWizardPage } from "./QuoteWizardPage";

function wizard(role: "agent" | "customer" = "customer") {
  server.use(http.get(API + "/customers", () => ok([account])));
  const user = page(<QuoteWizardPage />, role);
  return {
    user,
    next: () => user.click(button("Next")),
    back: () => user.click(button("Back")),
    submit: () => user.click(button("Create quote")),
  };
}

function change(label: string, value: string) {
  fireEvent.change(field(label), { target: { value } });
}

/** Fill in steps 2 and 3 with `edit`, submit, and return what was posted. */
async function submitted(
  type: string,
  edit: (tools: ReturnType<typeof wizard>) => Promise<void>,
): Promise<Record<string, unknown>> {
  let body: Record<string, unknown> = {};
  server.use(http.post(API + "/quotes", async ({ request }) => {
    expect(request.headers.get("Idempotency-Key")).toMatch(/^[\w-]{36}$/);
    body = (await request.json()) as Record<string, unknown>;
    return ok({ id: "new-id" });
  }));
  const tools = wizard();
  await tools.user.selectOptions(field("Line of business"), type);
  await tools.next();
  await edit(tools);
  await tools.next();
  await tools.submit();
  await screen.findByText("/quotes/new-id");
  return body;
}

describe("QuoteWizardPage", () => {
  it("keeps staff on the first step until a customer and a date are chosen", async () => {
    const bodies: unknown[] = [];
    server.use(http.post(API + "/quotes", async ({ request }) => {
      expect(request.headers.get("Idempotency-Key")).toMatch(/^[\w-]{36}$/);
      bodies.push(await request.json());
      return ok({ id: "new-id" });
    }));
    const { user, next, submit } = wizard("agent");
    await screen.findByRole("option", { name: /Test Fixture/ });
    await next();
    expect(screen.getByText("Select a customer for this quote.")).toBeVisible();
    expect(screen.getByText(/Step 1 of 4/)).toBeVisible();
    await user.selectOptions(field("Customer"), account.id);
    change("Effective date", "");
    await next();
    expect(screen.getByText("Choose an effective date.")).toBeVisible();
    change("Effective date", "2030-01-01");
    await next();
    expect(screen.queryByText("Choose an effective date.")).not.toBeInTheDocument();
    await next();
    await next();
    await submit();
    await screen.findByText("/quotes/new-id");
    expect(bodies).toEqual([expect.objectContaining({ customer_id: account.id, notes: null })]);
  });

  it("preserves edits across all four steps", async () => {
    const { next, back } = wizard();
    expect(button("Back")).toBeDisabled();
    change("Notes (optional)", "test note");
    await next();
    change("Driver age", "42");
    await next();
    change("Make", "Test");
    await next();
    await back();
    expect(field("Make")).toHaveValue("Test");
    await back();
    expect(field("Driver age")).toHaveValue("42");
    await back();
    expect(field("Notes (optional)")).toHaveValue("test note");
  });

  it.each([
    {
      type: "auto", rating: ["Driver age", "45"], detail: ["VIN", "TEST0000000000000"],
      expectedRating: { driver_age: 45, collision_deductible: "500" },
      expectedDetails: { vin: "TEST0000000000000", year: 2020 },
    },
    {
      type: "home", rating: ["Credit score", "750"], detail: ["Address", "Test property"],
      expectedRating: { credit_score: 750, in_flood_zone: true, deductible: "1000" },
      expectedDetails: { property_address_line1: "Test property", property_address_line2: null },
    },
    {
      type: "life", rating: ["Age", "55"], detail: ["Primary beneficiary", "Test Beneficiary"],
      expectedRating: { age: 55, term_years: 20, coverage_amount: "250000" },
      expectedDetails: { beneficiaries: [{
        full_name: "Test Beneficiary", relationship: "spouse", allocation_pct: "100", is_contingent: false,
      }] },
    },
  ])("posts only $type data and opens the saved quote", async ({
    type, rating, detail, expectedRating, expectedDetails,
  }) => {
    let body: unknown;
    server.use(http.post(API + "/quotes", async ({ request }) => {
      expect(request.headers.get("Idempotency-Key")).toMatch(/^[\w-]{36}$/);
      body = await request.json();
      return ok({ id: "new-id" });
    }));
    const { user, next, submit } = wizard();
    await user.selectOptions(field("Line of business"), type);
    change("Effective date", "2030-01-01");
    change("Notes (optional)", "draft");
    await next();
    change(rating[0], rating[1]);
    if (type === "home") await user.click(field("In flood zone"));
    await next();
    change(detail[0], detail[1]);
    await next();
    expect(screen.getByText("2030-01-01")).toBeVisible();
    await submit();
    await screen.findByText("/quotes/new-id");
    expect(body).toEqual({
      policy_type: type, customer_id: null, effective_date: "2030-01-01", notes: "draft",
      [type + "_rating"]: expect.objectContaining(expectedRating),
      [type + "_details"]: expect.objectContaining(expectedDetails),
    });
  });

  // A policy must record what was priced, whichever step the value was typed on.
  it("sends the same shared values for pricing and for the auto policy", async () => {
    const body = await submitted("auto", async ({ user, next }) => {
      await user.selectOptions(field("Vehicle type"), "suv");
      await user.selectOptions(field("Coverage"), "liability_only");
      change("Collision deductible", "1500");
      change("Vehicle year", "2012");
      await next();
      expect(field("Year")).toHaveValue("2012");
      change("Annual mileage", "30000");
    });
    const shared = {
      vehicle_type: "suv", coverage_type: "liability_only",
      collision_deductible: "1500", annual_mileage: 30000,
    };
    expect(body.auto_rating).toMatchObject({ ...shared, vehicle_year: 2012 });
    expect(body.auto_details).toMatchObject({ ...shared, year: 2012 });
  });

  it("sends the same shared values for pricing and for the home policy", async () => {
    const body = await submitted("home", async ({ next }) => {
      change("State", "TX");
      change("Year built", "1950");
      change("Roof year", "1999");
      await next();
      expect(field("State")).toHaveValue("TX");
      change("Dwelling coverage", "900000");
      change("Deductible", "5000");
    });
    const shared = {
      state: "TX", year_built: 1950, roof_year: 1999,
      dwelling_coverage: "900000", deductible: "5000",
    };
    expect(body.home_rating).toMatchObject(shared);
    expect(body.home_details).toMatchObject(shared);
  });

  it("sends the same shared values for pricing and for the life policy", async () => {
    const body = await submitted("life", async ({ user, next }) => {
      change("Coverage amount", "100000");
      change("Term years", "10");
      await user.selectOptions(field("Life type"), "whole");
      await next();
      expect(field("Coverage amount")).toHaveValue("100000");
      change("Coverage amount", "1000000");
    });
    expect(body.life_rating).toMatchObject({
      coverage_amount: "1000000", term_years: 10, life_type: "whole",
    });
    expect(body.life_details).toMatchObject({
      coverage_amount: "1000000", policy_term_years: 10, life_type: "whole",
    });
  });

  it("keeps review editable after a refusal", async () => {
    server.use(http.post(API + "/quotes", () => failure("Invalid VIN")));
    const { next, back, submit } = wizard();
    await next();
    await next();
    await next();
    await submit();
    expect(await screen.findByText("Invalid VIN")).toBeVisible();
    await back();
    expect(field("VIN")).toBeEnabled();
  });
});

it("selects a customer beyond the first hundred", async () => {
  const rows = Array.from({ length: 101 }, (_, i) => ({
    ...account, email: `test${i + 1}@example.test`, id: String(i + 1),
  }));
  server.use(http.get(API + "/customers", ({ request }) => {
    const params = new URL(request.url).searchParams;
    const current = Number(params.get("page"));
    return HttpResponse.json({
      success: true, data: rows.slice((current - 1) * 100, current * 100),
      meta: { page: current, per_page: 100, total: rows.length },
    });
  }));
  const user = page(<QuoteWizardPage />, "agent");
  await screen.findByRole("option", { name: /test101@/ });
  await user.selectOptions(field("Customer"), "101");
  expect(field("Customer")).toHaveValue("101");
});

it("keeps what is typed in a number field and says what is wrong beside it", async () => {
  const { user, next } = wizard();
  await next();
  await user.clear(field("Driver age"));
  expect(field("Driver age")).toHaveValue("");
  await user.type(field("Driver age"), "4x");
  expect(field("Driver age")).toHaveValue("4x");
  change("Collision deductible", "1,500");
  await next();
  expect(screen.getByText(/Step 2 of 4/)).toBeVisible();
  expect(field("Driver age")).toHaveFocus();
  expect(field("Driver age")).toHaveAccessibleDescription("Enter a whole number from 16 to 110.");
  expect(field("Collision deductible")).toHaveAccessibleDescription(/Enter an amount in digits/);
  change("Driver age", "45");
  change("Collision deductible", "1500");
  await next();
  change("VIN", "SHORT");
  await next();
  expect(field("VIN")).toHaveAccessibleDescription("Use 11 to 17 characters.");
});

it("does not create the quote when Enter is pressed again and again", async () => {
  let created = 0;
  server.use(http.post(API + "/quotes", () => {
    created++;
    return ok({ id: "new-id" });
  }));
  const { user } = wizard();
  button("Next").focus();
  await user.keyboard("{Enter}{Enter}{Enter}{Enter}");
  expect(screen.getByText(/Step 2 of 4/)).toHaveFocus();
  expect(created).toBe(0);
});
