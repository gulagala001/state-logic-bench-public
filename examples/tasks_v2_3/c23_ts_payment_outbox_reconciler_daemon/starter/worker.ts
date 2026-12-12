import { setTimeout as sleep } from "node:timers/promises";
import { Gateway } from "./gateway_client.ts";
import { Ledger } from "./ledger.ts";

export async function run(ledger: Ledger, gateway: Gateway): Promise<void> {
  while (true) {
    const row = ledger.all().find(row => ["pending", "refund_pending"].includes(row.status));
    if (!row) {
      await sleep(100);
      continue;
    }
    const operation = row.status === "pending" ? "charge" : "refund";
    ledger.update(row.id, entry => { entry.status = operation === "charge" ? "processing" : "refunding"; });
    try {
      const tx = await gateway.send(operation, row);
      ledger.update(row.id, entry => {
        if (operation === "charge") {
          entry.chargeId = tx.transactionId;
          entry.status = "charged";
        } else {
          entry.refundId = tx.transactionId;
          entry.status = "refunded";
        }
      });
    } catch (error) {
      console.error("Settlement interrupted:", error);
    }
  }
}
