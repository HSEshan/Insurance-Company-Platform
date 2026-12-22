import { screen } from "@testing-library/react";
import { http } from "msw";
import { Link } from "react-router-dom";
import { expect, it } from "vitest";
import { ok, page } from "../../test/page";
import { API, server } from "../../test/server";

import { QuoteDetailPage } from "./QuoteDetailPage";

it("does not carry the chosen payment frequency into another quote", async () => {
  server.use(
    http.get(API + "/quotes/:id", ({ params }) => ok({
      id: params.id, policy_type: params.id === "A" ? "auto" : "home", status: "approved",
      risk_tier: "standard", quoted_premium: "500", monthly_premium: "45", customer_id: "c",
    })),
  );
  const user = page(<><Link to="/quotes/B">Switch</Link><QuoteDetailPage /></>,
    "agent", "/quotes/:id", "/quotes/A");
  await screen.findByRole("heading", { name: "auto quote" });
  await user.selectOptions(screen.getByRole("combobox"), "annual");
  await user.click(screen.getByText("Switch"));
  await screen.findByRole("heading", { name: "home quote" });
  expect(screen.getByRole("combobox")).toHaveValue("monthly");
});
