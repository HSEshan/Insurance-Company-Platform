import { useState } from "react";
import { api, getErrorMessage } from "../../lib/api";
import { Button } from "../../components/ui";
import type { Payment } from "../../types";

/** Fetch the PDF receipt for a payment and hand it to the browser as a download. */
export async function downloadReceipt(payment: Pick<Payment, "id" | "reference_number">) {
  const res = await api.get(`/payments/${payment.id}/receipt`, {
    responseType: "blob",
  });
  const url = URL.createObjectURL(res.data as Blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = `receipt-${payment.reference_number ?? payment.id}.pdf`;
  anchor.click();
  URL.revokeObjectURL(url);
}

interface ReceiptButtonProps {
  payment: Payment;
  onError?: (message: string) => void;
}

/** Small "Receipt" action for a payment row; only completed payments have one. */
export function ReceiptButton({ payment, onError }: ReceiptButtonProps) {
  const [busy, setBusy] = useState(false);
  if (payment.status !== "completed") return null;

  return (
    <Button
      variant="ghost"
      className="px-2 py-1 text-xs"
      loading={busy}
      onClick={async () => {
        setBusy(true);
        try {
          await downloadReceipt(payment);
        } catch (err) {
          onError?.(getErrorMessage(err, "Could not download the receipt."));
        } finally {
          setBusy(false);
        }
      }}
    >
      Receipt
    </Button>
  );
}
