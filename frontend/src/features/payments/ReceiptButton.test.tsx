import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { afterEach, describe, expect, it, vi } from "vitest";
import { API, server } from "../../test/server";
import type { Payment } from "../../types";
import { ReceiptButton } from "./ReceiptButton";

function makePayment(overrides: Partial<Payment> = {}): Payment {
  return {
    id: "pay-1",
    customer_id: "cust-1",
    payment_type: "premium",
    amount: "107.04",
    currency: "USD",
    status: "completed",
    reference_number: "ACH-20261130-ABC123",
    created_at: "2026-11-30T15:00:00Z",
    ...overrides,
  };
}

const { createObjectURL, revokeObjectURL } = URL;

describe("ReceiptButton", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    URL.createObjectURL = createObjectURL;
    URL.revokeObjectURL = revokeObjectURL;
  });

  it("renders only for completed payments", () => {
    const { rerender } = render(<ReceiptButton payment={makePayment()} />);
    expect(screen.getByRole("button", { name: "Receipt" })).toBeInTheDocument();

    for (const status of ["pending", "failed", "voided", "refunded"] as const) {
      rerender(<ReceiptButton payment={makePayment({ status })} />);
      expect(screen.queryByRole("button", { name: "Receipt" })).toBeNull();
    }
  });

  it("downloads the PDF from the receipt endpoint", async () => {
    const requested: string[] = [];
    server.use(
      http.get(`${API}/payments/:id/receipt`, ({ params }) => {
        requested.push(String(params.id));
        return new HttpResponse("%PDF-1.4", {
          headers: { "Content-Type": "application/pdf" },
        });
      }),
    );
    URL.createObjectURL = vi.fn(() => "blob:receipt");
    URL.revokeObjectURL = vi.fn();
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => {});

    render(<ReceiptButton payment={makePayment()} />);
    fireEvent.click(screen.getByRole("button", { name: "Receipt" }));

    await waitFor(() => expect(click).toHaveBeenCalledOnce());
    expect(requested).toEqual(["pay-1"]);
    const anchor = click.mock.instances[0] as unknown as HTMLAnchorElement;
    expect(anchor.download).toBe("receipt-ACH-20261130-ABC123.pdf");
    // The anchor is detached after the click, and the URL is revoked later.
    expect(anchor.isConnected).toBe(false);
    expect(URL.revokeObjectURL).not.toHaveBeenCalled();
    await waitFor(() => expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:receipt"), {
      timeout: 3000,
    });
  });

  it("reports a failed download", async () => {
    server.use(
      http.get(`${API}/payments/:id/receipt`, () =>
        HttpResponse.json({ success: false }, { status: 409 }),
      ),
    );
    const onError = vi.fn();

    render(<ReceiptButton payment={makePayment()} onError={onError} />);
    fireEvent.click(screen.getByRole("button", { name: "Receipt" }));

    await waitFor(() => expect(onError).toHaveBeenCalledOnce());
    expect(onError.mock.calls[0][0]).toBeTruthy();
  });
});
