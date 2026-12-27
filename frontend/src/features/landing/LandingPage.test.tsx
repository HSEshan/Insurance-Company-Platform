import { screen } from "@testing-library/react";
import { http } from "msw";
import { expect, it } from "vitest";
import { ok, page } from "../../test/page";
import { API, server } from "../../test/server";
import { LandingPage } from "./LandingPage";

const persona = (role: string) => ({
  role, label: role, email: `${role}@example.com`, password: "x", description: "",
});

function open(demo: boolean) {
  server.use(http.get(API + "/public/config", () => ok({
    app_name: "Test", demo_mode_enabled: demo, chat_widget_enabled: false, github_repo_url: null,
    api_docs_path: "/api/docs",
    personas: demo ? ["customer", "agent", "adjuster", "manager"].map(persona) : [],
  })));
  page(<LandingPage />, "customer");
}

it("offers the demo logins in the order a policy passes through them", async () => {
  open(true);
  await screen.findByRole("button", { name: "Enter as agent" });
  expect(screen.getAllByRole("button", { name: /Enter as/ }).map((b) => b.textContent)).toEqual(
    ["Enter as agent", "Enter as manager", "Enter as customer", "Enter as adjuster"],
  );
  expect(screen.getByRole("link", { name: "Try the demo" })).toHaveAttribute("href", "#demo");
});

it("prints an example whose factors multiply to its price", () => {
  open(false);
  const factors = screen.getAllByText(/^× /).map((cell) => Number(cell.textContent!.slice(2)));
  expect(factors).toHaveLength(5);
  const annual = factors.reduce((price, factor) => price * factor, 900);
  expect(screen.getByText("$" + annual.toLocaleString("en-US", { maximumFractionDigits: 2 }))).toBeVisible();
  expect(screen.queryByText("Try the demo")).toBeNull();
});
