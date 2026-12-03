import { Component, lazy } from "react";
import type { ComponentType, ErrorInfo, ReactNode } from "react";

const RELOAD_FLAG = "chunk-reload-attempted";

/**
 * `React.lazy` for pages that use named exports (`export function FooPage`).
 * Each call becomes its own chunk in the production build.
 *
 * After a deploy, a tab opened on the previous build asks for chunk hashes that
 * no longer exist. In that case reload once to pick up the new `index.html`;
 * the session flag stops a reload loop if the chunk is genuinely unreachable.
 */
export function lazyPage<K extends string>(
  load: () => Promise<Record<K, ComponentType>>,
  name: K,
) {
  return lazy(async () => {
    try {
      const module = await load();
      safeSession(() => sessionStorage.removeItem(RELOAD_FLAG));
      return { default: module[name] };
    } catch (error) {
      const alreadyTried = safeSession(() => sessionStorage.getItem(RELOAD_FLAG)) === "1";
      // Only reload if the flag could be stored; otherwise a missing chunk with
      // sessionStorage unavailable would reload forever.
      const flagStored =
        !alreadyTried &&
        safeSession(() => {
          sessionStorage.setItem(RELOAD_FLAG, "1");
          return true;
        }) === true;
      if (flagStored) {
        window.location.reload();
        // Keep Suspense showing the fallback until the reload happens.
        return new Promise<never>(() => {});
      }
      throw error;
    }
  });
}

function safeSession<T>(fn: () => T): T | undefined {
  try {
    return fn();
  } catch {
    return undefined;
  }
}

/** Plain placeholder shown while a page chunk loads (usually a few ms). */
export function PageFallback() {
  return (
    <p className="p-8 text-sm text-slate-500" role="status">
      Loading…
    </p>
  );
}

/**
 * Catches render errors (including a page chunk that still fails to load after
 * the one automatic reload) so the app shows a way out instead of a blank page.
 */
export class AppErrorBoundary extends Component<
  { children: ReactNode },
  { failed: boolean }
> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  componentDidCatch(error: unknown, info: ErrorInfo) {
    console.error("Unhandled render error", error, info.componentStack);
  }

  render() {
    if (!this.state.failed) return this.props.children;
    return (
      <div className="p-8 text-sm text-slate-700" role="alert">
        <p className="mb-4">Something went wrong loading this page.</p>
        <button
          type="button"
          className="rounded bg-slate-800 px-4 py-2 text-white"
          onClick={() => window.location.reload()}
        >
          Reload
        </button>
      </div>
    );
  }
}
