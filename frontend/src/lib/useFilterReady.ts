import { useEffect, useState } from "react";

// Keep the query key and exports in sync with the input, but defer fetching.
export function useFilterReady(value: string) {
  const [settled, setSettled] = useState(value);
  useEffect(() => {
    if (value === settled) return;
    const timer = window.setTimeout(() => setSettled(value), 250);
    return () => window.clearTimeout(timer);
  }, [value, settled]);
  return value === settled;
}
