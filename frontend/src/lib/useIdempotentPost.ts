import { useRef } from "react";
import { api } from "./api";

export function useIdempotentPost(scope = "") {
  const pending = useRef(new Map<string, { body: string; key: string }>());

  return async function post<T>(url: string, values: unknown) {
    const body = JSON.stringify(values);
    let attempt = pending.current.get(scope);
    if (attempt?.body !== body) {
      attempt = { body, key: crypto.randomUUID() };
      pending.current.set(scope, attempt);
    }
    const response = await api.post<T>(url, values, {
      headers: { "Idempotency-Key": attempt.key },
    });
    if (pending.current.get(scope) === attempt) pending.current.delete(scope);
    return response;
  };
}
