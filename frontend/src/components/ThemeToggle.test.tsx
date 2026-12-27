import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it } from "vitest";
import { restoreTheme } from "../lib/theme";
import { ThemeToggle } from "./ThemeToggle";

const root = document.documentElement;
afterEach(() => {
  localStorage.removeItem("insurance-theme");
  delete root.dataset.theme;
});

it("starts dark, switches, and remembers the choice", async () => {
  root.dataset.theme = "dark"; // what index.html ships
  restoreTheme();
  expect(root.dataset.theme).toBe("dark");

  render(<ThemeToggle />);
  await userEvent.click(screen.getByRole("button", { name: "Switch to light theme" }));
  expect(root.dataset.theme).toBe("light");
  expect(screen.getByRole("button", { name: "Switch to dark theme" })).toBeVisible();

  root.dataset.theme = "dark"; // a reload
  restoreTheme();
  expect(root.dataset.theme).toBe("light");
});
