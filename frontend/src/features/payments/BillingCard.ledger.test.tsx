import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import { screen } from "@testing-library/react";
import { http } from "msw";
import { expect, it } from "vitest";
import { button, ok, page } from "../../test/page";
import { API, server } from "../../test/server";
import { BillingCard } from "./BillingCard";

it("refreshes a recently visited global ledger after collecting a premium", async () => {
  let client!: QueryClient;
  function Card() {
    client = useQueryClient();
    return <BillingCard policyId="test" schedules={[{
      id: "due", policy_id: "test", due_date: "2026-01-01", amount_due: "100.00",
      amount_paid: "0", balance: "100.00", status: "due", created_at: "2025-12-01",
    }]} />;
  }
  const history = API + "/policies/test/payments";
  const entry = { id: "entry", amount: "100.00", status: "completed", method: "ach",
    reference_number: "NEW", created_at: "2026-01-01" };
  server.use(http.get(history, () => ok([])), http.post(API + "/payments", () => {
    server.use(http.get(history, () => ok([entry])));
    return ok(entry);
  }));
  const user = page(<Card />, "agent");
  const queryKey = ["payments", { page: 1, type: "", status: "" }];
  client.setQueryData(queryKey, []);
  await user.click(button("Record payment"));
  await user.click(button("Record payment"));
  await screen.findByText("NEW");
  const afterReturn = await client.fetchQuery({ queryKey, staleTime: 30000, queryFn: async () => [entry] });
  expect(afterReturn).toEqual([entry]);
});
