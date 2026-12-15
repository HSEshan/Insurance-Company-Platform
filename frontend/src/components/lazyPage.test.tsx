import { render, screen } from "@testing-library/react";
import { Suspense } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AppErrorBoundary, lazyPage, PageFallback } from "./lazyPage";

const flag = "chunk-reload-attempted";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  sessionStorage.removeItem(flag);
});

function failedLoad() {
  const reload = vi.fn();
  // jsdom's own location.reload is non-configurable.
  const browser = Object.create(window);
  Object.defineProperty(browser, "location", { value: { reload } });
  vi.stubGlobal("window", browser);
  vi.spyOn(console, "error").mockImplementation(() => {});
  const Page = lazyPage(async () => { throw new Error("Missing chunk"); }, "Page");
  render(
    <AppErrorBoundary>
      <Suspense fallback={<PageFallback />}><Page /></Suspense>
    </AppErrorBoundary>,
  );
  return reload;
}

describe("lazyPage", () => {
  it("replaces the fallback with the named export and clears a previous retry", async () => {
    sessionStorage.setItem(flag, "1");
    const Page = lazyPage(async () => ({
      Page: () => <h1>Requested page</h1>,
      Other: () => <h1>Other page</h1>,
    }), "Page");
    render(<Suspense fallback={<PageFallback />}><Page /></Suspense>);
    expect(screen.getByRole("status")).toHaveTextContent(/Loading/);
    await screen.findByRole("heading", { name: "Requested page" });
    expect(screen.queryByRole("status")).toBeNull();
    expect(sessionStorage.getItem(flag)).toBeNull();
  });

  it("stores a retry marker and reloads once while keeping the fallback", async () => {
    const reload = failedLoad();
    await vi.waitFor(() => expect(reload).toHaveBeenCalledTimes(1));
    expect(sessionStorage.getItem(flag)).toBe("1");
    expect(screen.getByRole("status")).toBeVisible();
  });

  it.each(["already retried", "storage blocked"])("offers manual recovery when %s", async (reason) => {
    if (reason === "already retried") sessionStorage.setItem(flag, "1");
    else vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("Blocked"); });
    const reload = failedLoad();
    expect(await screen.findByRole("alert")).toHaveTextContent(/Something went wrong/);
    expect(reload).not.toHaveBeenCalled();
    screen.getByRole("button", { name: "Reload" }).click();
    expect(reload).toHaveBeenCalledTimes(1);
  });
});
