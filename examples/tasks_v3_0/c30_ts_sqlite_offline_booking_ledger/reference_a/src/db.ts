import { randomUUID } from "node:crypto";
import { mkdirSync } from "node:fs";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";

type HoldDetails = { holdId: string; slotId: string; customerId: string; expiresAt: number };
type UnpaidHold = HoldDetails & { status: "held" | "expired" | "cancelled" };
type PaymentTerms = { paymentId: string; confirmKey: string; amountCents: number };
export type PendingHold = HoldDetails & PaymentTerms & { status: "pending" };
export type ConfirmedHold = HoldDetails & PaymentTerms & { status: "confirmed"; chargeId: string };
export type Hold = UnpaidHold | PendingHold | ConfirmedHold;

type ConfirmDecision =
  | { kind: "missing" }
  | { kind: "conflict" }
  | { kind: "confirmed"; hold: ConfirmedHold }
  | { kind: "capture"; hold: PendingHold; fresh: boolean };

// JSON-quote opaque user/acquirer strings at the SQLite boundary so even an
// unpaired UTF-16 surrogate in valid JSON retains its exact identity.
function unpack(row: Hold): Hold {
  row.slotId = JSON.parse(row.slotId);
  row.customerId = JSON.parse(row.customerId);
  if (row.status === "pending" || row.status === "confirmed") row.confirmKey = JSON.parse(row.confirmKey);
  if (row.status === "confirmed") row.chargeId = JSON.parse(row.chargeId);
  return row;
}

export class Ledger {
  private readonly db: DatabaseSync;

  constructor(dir: string) {
    mkdirSync(dir, { recursive: true });
    this.db = new DatabaseSync(join(dir, "bookings.sqlite"));
    this.db.exec(`
      PRAGMA busy_timeout = 1000;
      PRAGMA journal_mode = WAL;
      PRAGMA synchronous = FULL;
      CREATE TABLE IF NOT EXISTS holds (
        holdId TEXT PRIMARY KEY NOT NULL,
        slotId TEXT NOT NULL,
        customerId TEXT NOT NULL,
        expiresAt INTEGER NOT NULL,
        status TEXT NOT NULL,
        confirmKey TEXT,
        amountCents INTEGER,
        paymentId TEXT UNIQUE,
        chargeId TEXT,
        CHECK (
          (status IN ('held', 'expired', 'cancelled') AND confirmKey IS NULL
            AND amountCents IS NULL AND paymentId IS NULL AND chargeId IS NULL)
          OR
          (confirmKey IS NOT NULL AND amountCents IS NOT NULL AND amountCents > 0
            AND paymentId IS NOT NULL AND (
              (status = 'pending' AND chargeId IS NULL)
              OR (status = 'confirmed' AND chargeId IS NOT NULL)
            ))
        )
      ) STRICT;
      CREATE UNIQUE INDEX IF NOT EXISTS active_slot ON holds (slotId)
        WHERE status IN ('held', 'pending', 'confirmed');
      CREATE INDEX IF NOT EXISTS held_by_slot ON holds (slotId, expiresAt) WHERE status = 'held';
      CREATE INDEX IF NOT EXISTS pending_holds ON holds (holdId) WHERE status = 'pending';
    `);
  }

  // Never run an await or a network call inside this transaction.
  private immediate<T>(change: () => T): T {
    this.db.exec("BEGIN IMMEDIATE");
    try {
      const result = change();
      this.db.exec("COMMIT");
      return result;
    } catch (error) {
      if (this.db.isTransaction) this.db.exec("ROLLBACK");
      throw error;
    }
  }

  create(slotId: string, customerId: string, ttlMs: number): { holdId: string; expiresAt: number } | undefined {
    return this.immediate(() => {
      const now = Date.now();
      const expiresAt = now + ttlMs;
      if (!Number.isSafeInteger(expiresAt)) throw new RangeError("Hold duration is too large");
      const slot = JSON.stringify(slotId);
      this.db.prepare(`UPDATE holds SET status = 'expired'
        WHERE slotId = ? AND status = 'held' AND expiresAt <= ?`).run(slot, now);
      const holdId = randomUUID();
      const { changes } = this.db.prepare(`
        INSERT INTO holds (holdId, slotId, customerId, expiresAt, status) VALUES (?, ?, ?, ?, 'held')
        ON CONFLICT (slotId) WHERE status IN ('held', 'pending', 'confirmed') DO NOTHING
      `).run(holdId, slot, JSON.stringify(customerId), expiresAt);
      return changes ? { holdId, expiresAt } : undefined;
    });
  }

  get(holdId: string): Hold | undefined {
    const row = this.db.prepare("SELECT * FROM holds WHERE holdId = ?").get(holdId) as Hold | undefined;
    return row && unpack(row);
  }

  private expire(holdId: string): void {
    this.db.prepare(`UPDATE holds SET status = 'expired'
      WHERE holdId = ? AND status = 'held' AND expiresAt <= ?`).run(holdId, Date.now());
  }

  cancel(holdId: string): Hold | undefined {
    return this.immediate(() => {
      this.expire(holdId);
      this.db.prepare(`UPDATE holds SET status = 'cancelled' WHERE holdId = ? AND status = 'held'`).run(holdId);
      return this.get(holdId);
    });
  }

  beginConfirm(holdId: string, key: string, amountCents: number): ConfirmDecision {
    return this.immediate(() => {
      this.expire(holdId);
      const hold = this.get(holdId);
      if (!hold) return { kind: "missing" };
      if (hold.status === "pending" || hold.status === "confirmed") {
        if (hold.confirmKey !== key || hold.amountCents !== amountCents) return { kind: "conflict" };
        if (hold.status === "confirmed") return { kind: "confirmed", hold };
        return { kind: "capture", hold, fresh: false };
      }
      if (hold.status !== "held") return { kind: "conflict" };

      // From this commit onward, neither the deadline nor cancel can free the
      // slot. This payment ID and its terms survive a crash before/after send.
      const paymentId = randomUUID();
      this.db.prepare(`UPDATE holds SET status = 'pending', paymentId = ?, confirmKey = ?, amountCents = ?
        WHERE holdId = ?`).run(paymentId, JSON.stringify(key), amountCents, holdId);
      return { kind: "capture", fresh: true, hold: { ...hold, status: "pending", paymentId, confirmKey: key, amountCents } };
    });
  }

  recordReceipt(intent: PendingHold, chargeId: string): ConfirmedHold {
    return this.immediate(() => {
      this.db.prepare(`UPDATE holds SET status = 'confirmed', chargeId = ?
        WHERE holdId = ? AND paymentId = ? AND status = 'pending'`)
        .run(JSON.stringify(chargeId), intent.holdId, intent.paymentId);
      const hold = this.get(intent.holdId);
      if (hold?.status !== "confirmed" || hold.paymentId !== intent.paymentId || hold.chargeId !== chargeId) {
        throw new Error("Receipt does not match the ledger");
      }
      return hold;
    });
  }

  pending(): PendingHold[] {
    const rows = this.db.prepare("SELECT * FROM holds WHERE status = 'pending'").all() as PendingHold[];
    return rows.map(row => { unpack(row); return row; });
  }
}
