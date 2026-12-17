import { screen } from "@testing-library/react";
import { http } from "msw";
import { expect, it } from "vitest";
import App from "./App";
import { AppLayout } from "./components/layout/AppLayout";
import { ok, page } from "./test/page";
import { API, server } from "./test/server";

it.each(["/quotes", "/quotes/123"])("redirects adjusters from %s", async (url) => {
  page(<App />, "adjuster", "*", url);
  expect(await screen.findByText("/dashboard")).toBeVisible();
});

it("names the current page in the document title", () => {
  page(<App />, undefined, "*", "/login");
  expect(document.title).toBe("Sign in | Insurance Management Platform");
});

it("lets keyboard users skip navigation", async () => {
  server.use(http.get(API + "/notifications/unread-count", () => ok({ count: 0 })));
  const user = page(<AppLayout />, "customer");
  await user.tab();
  expect(screen.getByRole("link", { name: "Skip to content" })).toHaveFocus();
  await user.keyboard("{Enter}");
  expect(screen.getByRole("main")).toHaveFocus();
});
