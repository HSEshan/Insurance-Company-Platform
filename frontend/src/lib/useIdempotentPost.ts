import { useRef } from "react";
import { api } from "./api";

export function useIdempotentPost() {
  const pending = useRef<{ body: string; key: string } | null>(null);

  return async function post<T>(url: string, values: unknown) {
    const body = JSON.stringify(values);
    if (pending.current?.body !== body) {
      pending.current = { body, key: crypto.randomUUID() };
    }
    const attempt = pending.current;
    const response = await api.post<T>(url, values, {
      headers: { "Idempotency-Key": attempt.key },
    });
    if (pending.current === attempt) pending.current = null;
    return response;
  };
}
