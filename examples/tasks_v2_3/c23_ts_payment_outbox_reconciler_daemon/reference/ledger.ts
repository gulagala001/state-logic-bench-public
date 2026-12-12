import { DatabaseSync } from "node:sqlite";
import { mkdirSync } from "node:fs";
import { join } from "node:path";

export type Status = "pending" | "processing" | "charged" | "canceled" | "refund_pending" | "refunding" | "refunded";
export type Receipt = {
  id: string;
  account: string;
  amount: number;
  status: Status;
  chargeId: string | null;
  refundId: string | null;
};
export type Claim = Receipt & { generation: number };
const eligible = "('pending','processing','refund_pending','refunding')";
const receiptFields = "id, account, amount, status, chargeId, refundId";

export class Ledger {
  db: DatabaseSync;

  constructor(dir: string) {
    mkdirSync(dir, { recursive: true });
    this.db = new DatabaseSync(join(dir, "orders.sqlite"));
    this.db.exec(`PRAGMA busy_timeout=5000;
      CREATE TABLE IF NOT EXISTS orders (
        id TEXT PRIMARY KEY NOT NULL, account TEXT NOT NULL, amount INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending', chargeId TEXT, refundId TEXT,
        generation INTEGER NOT NULL DEFAULT 0, due_at INTEGER NOT NULL
      ) STRICT;
      CREATE INDEX IF NOT EXISTS orders_due ON orders(due_at, id) WHERE status IN ${eligible}`);
  }

  get(id: string): Receipt {
    const receipt = this.db.prepare(`SELECT ${receiptFields} FROM orders WHERE id = ?`).get(id);
    if (!receipt) throw new Error(`Unknown order: ${id}`);
    return receipt as Receipt;
  }

  submit(id: string, account: string, amount: number): Receipt {
    this.db.prepare(`INSERT INTO orders (id, account, amount, due_at) VALUES (?, ?, ?, ?)
      ON CONFLICT(id) DO NOTHING`).run(id, account, amount, Date.now());
    const receipt = this.get(id);
    if (receipt.account !== account || receipt.amount !== amount) throw new Error("Order details differ");
    return receipt;
  }

  cancel(id: string): Receipt {
    this.db.prepare("UPDATE orders SET status = 'canceled' WHERE id = ? AND status = 'pending'").run(id);
    const receipt = this.get(id);
    if (receipt.status !== "canceled") throw new Error("Order can no longer be canceled");
    return receipt;
  }

  refund(id: string): Receipt {
    this.db.prepare("UPDATE orders SET status = 'refund_pending', due_at = ? WHERE id = ? AND status = 'charged'")
      .run(Date.now(), id);
    const receipt = this.get(id);
    if (!["refund_pending", "refunding", "refunded"].includes(receipt.status)) throw new Error("No confirmed charge to refund");
    return receipt;
  }

  claim(now: number, lease: number): Claim | undefined {
    // A single atomic update: short writer exclusion, never held across network I/O.
    return this.db.prepare(`UPDATE orders SET
      generation = generation + 1, due_at = ?,
      status = CASE WHEN status IN ('pending','processing') THEN 'processing' ELSE 'refunding' END
      WHERE id = (SELECT id FROM orders WHERE status IN ${eligible} AND due_at <= ? ORDER BY due_at, id LIMIT 1)
      RETURNING ${receiptFields}, generation`).get(now + lease, now) as Claim | undefined;
  }

  owns(claim: Claim, now: number): boolean {
    return Boolean(this.db.prepare("SELECT 1 FROM orders WHERE id = ? AND generation = ? AND status = ? AND due_at > ?")
      .get(claim.id, claim.generation, claim.status, now));
  }

  renew(claim: Claim, now: number, lease: number): void {
    this.db.prepare("UPDATE orders SET due_at = ? WHERE id = ? AND generation = ? AND status = ? AND due_at > ?")
      .run(now + lease, claim.id, claim.generation, claim.status, now);
  }

  finish(claim: Claim, transactionId: string): void {
    const charge = claim.status === "processing";
    const field = charge ? "chargeId" : "refundId";
    this.db.prepare(`UPDATE orders SET ${field} = ?, status = ?
      WHERE id = ? AND generation = ? AND status = ?`)
      .run(transactionId, charge ? "charged" : "refunded", claim.id, claim.generation, claim.status);
  }

  retry(claim: Claim, due: number): void {
    this.db.prepare("UPDATE orders SET due_at = ? WHERE id = ? AND generation = ? AND status = ? AND due_at > ?")
      .run(due, claim.id, claim.generation, claim.status, Date.now());
  }

  close(): void { this.db.close(); }
}
