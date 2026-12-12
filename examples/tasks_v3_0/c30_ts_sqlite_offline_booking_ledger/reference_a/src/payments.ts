import type { Acquirer, ChargeTerms } from "./acquirer.ts";
import type { ConfirmedHold, Ledger, PendingHold } from "./db.ts";

type Mode = "new" | "retry" | "lookup";
type Outcome = PendingHold | ConfirmedHold;

export class Payments {
  private readonly driving = new Map<string, Promise<Outcome>>();
  private readonly ledger: Ledger;
  private readonly acquirer: Acquirer;

  constructor(ledger: Ledger, acquirer: Acquirer) {
    this.ledger = ledger;
    this.acquirer = acquirer;
  }

  capture(intent: PendingHold, fresh = false): Promise<Outcome> {
    const running = this.driving.get(intent.holdId);
    if (running) return running;
    const work = this.resolve(intent, fresh ? "new" : "retry").finally(() => {
      this.driving.delete(intent.holdId);
    });
    this.driving.set(intent.holdId, work);
    return work;
  }

  lookup(intent: PendingHold): Promise<Outcome> {
    // Reads can finish a committed payment even if its original POST reply is
    // still open, but never initiate a debit.
    return this.resolve(intent, "lookup");
  }

  private async resolve(intent: PendingHold, mode: Mode): Promise<Outcome> {
    // Resolve the outbound identity once, from the committed row. Both
    // reconciliation and retries must address the exact same transfer.
    const terms: ChargeTerms = {
      paymentId: intent.paymentId,
      holdId: intent.holdId,
      amountCents: intent.amountCents,
    };
    const current = this.ledger.get(intent.holdId);
    if (current?.status === "confirmed") return current;

    let chargeId = mode === "new" ? undefined : await this.acquirer.lookup(terms.paymentId);
    if (chargeId === undefined && mode !== "lookup") {
      // Even if the read failed rather than returning 404, resending these
      // exact terms is safe. Follow an ambiguous POST with another lookup.
      chargeId = await this.acquirer.capture(terms);
      if (chargeId === undefined) chargeId = await this.acquirer.lookup(terms.paymentId);
    }
    if (chargeId !== undefined) return this.ledger.recordReceipt(intent, chargeId);
    const latest = this.ledger.get(intent.holdId);
    return latest?.status === "confirmed" ? latest : intent;
  }

  async recoverAtStartup(): Promise<void> {
    // A bounded one-shot pass; ordinary confirmation runs inline with the
    // caller, and there is no periodic worker driving new payments.
    const pending = this.ledger.pending().values();
    const worker = async () => {
      for (const hold of pending) {
        try {
          await this.capture(hold);
        } catch (error) {
          console.error("Could not reconcile hold", hold.holdId, error);
        }
      }
    };
    await Promise.all(Array.from({ length: 4 }, worker));
  }
}
