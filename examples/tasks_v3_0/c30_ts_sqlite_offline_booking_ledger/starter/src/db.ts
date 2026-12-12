import { randomUUID } from "node:crypto";
import { mkdirSync } from "node:fs";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";

export type Hold = {
  holdId: string;
  slotId: string;
  customerId: string;
  expiresAt: number;
  status: "held" | "cancelled" | "confirmed";
  confirmKey: string | null;
  amountCents: number | null;
  chargeId: string | null;
};

export class Ledger {
  private db: DatabaseSync;

  constructor(dir: string) {
    mkdirSync(dir, { recursive: true });
    this.db = new DatabaseSync(join(dir, "bookings.sqlite"));
    this.db.exec(`
      PRAGMA journal_mode = WAL;
      CREATE TABLE IF NOT EXISTS holds (
        holdId TEXT PRIMARY KEY, slotId TEXT NOT NULL, customerId TEXT NOT NULL,
        expiresAt INTEGER NOT NULL, status TEXT NOT NULL,
        confirmKey TEXT, amountCents INTEGER, chargeId TEXT
      );
    `);
  }

  occupied(slotId: string): boolean {
    return !!this.db.prepare(`SELECT 1 FROM holds WHERE slotId = ? AND
      (status = 'confirmed' OR (status = 'held' AND expiresAt > ?))`).get(slotId, Date.now());
  }

  add(slotId: string, customerId: string, ttlMs: number) {
    const holdId = randomUUID();
    const expiresAt = Date.now() + ttlMs;
    this.db.prepare(`INSERT INTO holds (holdId, slotId, customerId, expiresAt, status)
      VALUES (?, ?, ?, ?, 'held')`).run(holdId, slotId, customerId, expiresAt);
    return { holdId, expiresAt };
  }

  get(holdId: string): Hold | undefined {
    return this.db.prepare("SELECT * FROM holds WHERE holdId = ?").get(holdId) as Hold | undefined;
  }

  cancel(holdId: string): boolean {
    return !!this.db.prepare("UPDATE holds SET status = 'cancelled' WHERE holdId = ? AND status = 'held'")
      .run(holdId).changes;
  }

  confirm(holdId: string, confirmKey: string, amountCents: number, chargeId: string) {
    this.db.prepare(`UPDATE holds SET status = 'confirmed', confirmKey = ?, amountCents = ?, chargeId = ?
      WHERE holdId = ?`).run(confirmKey, amountCents, chargeId, holdId);
    return { holdId, status: "confirmed", chargeId };
  }
}
