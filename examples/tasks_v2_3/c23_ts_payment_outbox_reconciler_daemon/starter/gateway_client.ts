import { randomUUID } from "node:crypto";
import type { Receipt } from "./ledger.ts";

export type Operation = "charge" | "refund";
type Transaction = { status: "succeeded"; transactionId: string };

// Merchant reference is searchable but does not deduplicate POSTs. The acquirer
// deduplicates writes by Idempotency-Key; reusing a key with different payment
// details is an error. A 404 lookup means nothing recorded *yet*.
export class Gateway {
  base: string;

  constructor(base: string) {
    this.base = base.replace(/\/$/, "");
  }

  async lookup(reference: string, operation: Operation): Promise<Transaction | null> {
    const response = await fetch(`${this.base}/transactions/${encodeURIComponent(reference)}/${operation}`, {
      signal: AbortSignal.timeout(2500),
    });
    return response.status === 404 ? null : this.transaction(response);
  }

  async send(operation: Operation, receipt: Receipt): Promise<Transaction> {
    const { id: reference, account, amount, chargeId } = receipt;
    const body = operation === "refund" ? { reference, account, amount, chargeId } : { reference, account, amount };
    const response = await fetch(`${this.base}/${operation}s`, {
      method: "POST",
      // Prototype: a fresh request ID for each attempt.
      headers: { "Content-Type": "application/json", "Idempotency-Key": randomUUID() },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(2500),
    });
    return this.transaction(response);
  }

  async transaction(response: Response): Promise<Transaction> {
    if (!response.ok) throw new Error(`Gateway HTTP ${response.status}`);
    const value = await response.json() as Partial<Transaction>;
    if (value?.status !== "succeeded" || typeof value.transactionId !== "string" || !value.transactionId) {
      throw new Error("Invalid gateway transaction");
    }
    return { status: value.status, transactionId: value.transactionId };
  }
}
