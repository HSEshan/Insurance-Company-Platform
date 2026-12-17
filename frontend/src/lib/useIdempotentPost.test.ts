import { renderHook } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { expect, it } from "vitest";
import { API, server } from "../test/server";
import { useIdempotentPost } from "./useIdempotentPost";

it("retries unchanged values across network and server errors until success", async () => {
  const keys: (string | null)[] = [];
  server.use(http.post(API + "/payments", ({ request }) => {
    keys.push(request.headers.get("Idempotency-Key"));
    if (keys.length === 1) return HttpResponse.error();
    if (keys.length <= 3) return new HttpResponse(null, { status: 503 });
    return HttpResponse.json({});
  }));
  const { result } = renderHook(useIdempotentPost);
  const submit = (amount: number) => result.current("/payments", { amount });
  for (const amount of [5, 5, 5]) await expect(submit(amount)).rejects.toThrow();
  await submit(6);
  await submit(6);
  expect(keys[0]).toMatch(/^[\w-]{36}$/);
  expect(keys.slice(1, 3)).toEqual([keys[0], keys[0]]);
  expect(new Set(keys).size).toBe(3);
});
