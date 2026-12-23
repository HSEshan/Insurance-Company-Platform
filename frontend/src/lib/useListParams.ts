import { useSearchParams } from "react-router-dom";

/**
 * Page number and filters of a list, kept in the address bar so that Back from
 * a record (or a reload) returns to the same rows.
 */
export function useListParams() {
  const [params, setParams] = useSearchParams();
  const wanted = Number(params.get("page"));
  const page = Number.isInteger(wanted) && wanted > 0 ? wanted : 1;

  /** The value of a filter, or "" when it is missing or not one of `allowed`. */
  function filter<T extends string>(name: string, allowed: readonly T[]): T | "" {
    return allowed.find((value) => value === params.get(name)) ?? "";
  }

  // Replace, so Back leaves the list instead of stepping through old filters.
  function update(change: (next: URLSearchParams) => void) {
    setParams(
      (current) => {
        const next = new URLSearchParams(current);
        change(next);
        return next;
      },
      { replace: true },
    );
  }

  return {
    page,
    filter,
    setPage: (next: number) =>
      update((p) => (next > 1 ? p.set("page", String(next)) : p.delete("page"))),
    setFilter: (name: string, value: string) =>
      update((p) => {
        if (value) p.set(name, value);
        else p.delete(name);
        p.delete("page");
      }),
  };
}
