import { screen } from "@testing-library/react";
import { http } from "msw";
import { expect, it } from "vitest";
import { button, ok, page } from "../../test/page";
import { API, server } from "../../test/server";
import { LandingPage } from "../../features/landing/LandingPage";
import { AppLayout } from "./AppLayout";

it("opens and closes the small-screen menu", async () => {
  server.use(http.get(`${API}/notifications/unread-count`, () => ok({ unread: 0 })));
  const user = page(<AppLayout />, "customer", "*");
  const menu = button("Menu");
  expect(menu).toHaveAttribute("aria-expanded", "false");
  await user.click(menu);
  expect(menu).toHaveAttribute("aria-expanded", "true");
  await user.click(screen.getByRole("link", { name: "Claims" }));
  expect(menu).toHaveAttribute("aria-expanded", "false");
});

it("has one tab stop per link on the landing page", () => {
  server.use(http.get(`${API}/public/config`, () => ok({ chat_widget_enabled: false })));
  page(<LandingPage />);
  expect(screen.getAllByRole("link", { name: /Register|Create an account/ })).toHaveLength(2);
  for (const link of screen.getAllByRole("link")) expect(link.querySelector("button")).toBeNull();
});
