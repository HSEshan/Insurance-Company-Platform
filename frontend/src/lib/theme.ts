/** Dark is the default and is set in index.html, so the first paint is already right. */
export type Theme = "dark" | "light";

const KEY = "insurance-theme";

export function currentTheme(): Theme {
  return document.documentElement.dataset.theme === "light" ? "light" : "dark";
}

export function setTheme(theme: Theme) {
  document.documentElement.dataset.theme = theme;
  try {
    localStorage.setItem(KEY, theme);
  } catch {
    // Storage can be blocked: the choice then lasts until the page is closed.
  }
}

/** Apply the visitor's earlier choice. Runs before the first render. */
export function restoreTheme() {
  try {
    if (localStorage.getItem(KEY) === "light") {
      document.documentElement.dataset.theme = "light";
    }
  } catch {
    // Keep the default.
  }
}
