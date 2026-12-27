import { useState } from "react";
import { Moon, Sun } from "lucide-react";
import { currentTheme, setTheme } from "../lib/theme";

export function ThemeToggle() {
  const [theme, setShown] = useState(currentTheme);
  const next = theme === "dark" ? "light" : "dark";
  const Icon = theme === "dark" ? Sun : Moon;
  return (
    <button
      type="button"
      aria-label={`Switch to ${next} theme`}
      title={`Switch to ${next} theme`}
      className="rounded-lg p-2 text-slate-600 hover:bg-slate-100 focus:outline-none focus-visible:ring-2 focus-visible:ring-indigo-500"
      onClick={() => {
        setTheme(next);
        setShown(next);
      }}
    >
      <Icon className="h-5 w-5" aria-hidden />
    </button>
  );
}
