import { randomUUID } from "node:crypto";
import { mkdirSync } from "node:fs";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";
import type { StatementSync } from "node:sqlite";

export type Capture = { holdId: string; paymentId: string; amountCents: number };
type Payment = Omit<Capture, "holdId"> & { idempotencyKey: string };
type HoldState =
  | { status: "held" | "expired" | "cancelled" }
  | { status: "pending"; payment: Payment }
  | { status: "confirmed"; payment: Payment; chargeId: string };
type HoldDetails = { holdId: string; slotId: string; customerId: string; expiresAt: number };
type Hold = HoldDetails & { state: HoldState };
type Event =
  | ({ type: "held" } & HoldDetails)
  | { type: "expired" | "cancelled"; holdId: string }
  | { type: "capture-requested"; holdId: string; payment: Payment }
  | { type: "capture-recorded"; holdId: string; chargeId: string };
type Entry = { sequence: number; event: Event };

export class Rejection extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

function snapshot(hold: Hold, now = Date.now()) {
  const { holdId, slotId, customerId, expiresAt, state } = hold;
  if (state.status === "confirmed") return { holdId, status: state.status, chargeId: state.chargeId };
  const status = state.status === "held" && expiresAt <= now ? "expired" : state.status;
  return { holdId, slotId, customerId, expiresAt, status };
}

export class Journal {
  private db: DatabaseSync;
  private insert: StatementSync;
  private readAfter: StatementSync;
  private sequence = 0;
  private holds = new Map<string, Hold>();
  private owners = new Map<string, string>();
  private unpaid = new Set<Hold>();
  private pending = new Set<Hold>();

  constructor(dir: string) {
    mkdirSync(dir, { recursive: true });
    this.db = new DatabaseSync(join(dir, "booking-journal.sqlite"));
    this.db.exec(`
      PRAGMA busy_timeout = 5000;
      PRAGMA journal_mode = WAL;
      PRAGMA synchronous = FULL;
      CREATE TABLE IF NOT EXISTS booking_events (
        sequence INTEGER PRIMARY KEY,
        event TEXT NOT NULL CHECK (json_valid(event))
      ) STRICT;
    `);
    this.insert = this.db.prepare("INSERT INTO booking_events (event) VALUES (?)");
    this.readAfter = this.db.prepare("SELECT sequence, event FROM booking_events WHERE sequence > ? ORDER BY sequence");
    this.refresh();
  }

  create(slotId: string, customerId: string, ttlMs: number) {
    return this.write(append => {
      const now = Date.now();
      const expiresAt = now + ttlMs;
      if (!Number.isSafeInteger(expiresAt)) throw new Rejection(400, "Hold duration is too large");
      const ownerId = this.owners.get(slotId);
      if (ownerId !== undefined) {
        const owner = this.requireHold(ownerId);
        if (owner.state.status !== "held" || owner.expiresAt > now) {
          throw new Rejection(409, "Slot is occupied");
        }
        // Reuse an expired slot even if the timer has not run yet.
        append({ type: "expired", holdId: ownerId });
      }
      const holdId = randomUUID();
      append({ type: "held", holdId, slotId, customerId, expiresAt });
      return { holdId, expiresAt };
    });
  }

  get(holdId: string) {
    this.refresh();
    return snapshot(this.requireHold(holdId));
  }

  confirm(holdId: string, idempotencyKey: string, amountCents: number) {
    this.write(append => {
      const hold = this.requireHold(holdId);
      const { state } = hold;
      if (state.status === "pending" || state.status === "confirmed") {
        if (state.payment.idempotencyKey !== idempotencyKey || state.payment.amountCents !== amountCents) {
          throw new Rejection(409, "Confirmation terms differ from the original");
        }
        return;
      }
      if (state.status !== "held" || hold.expiresAt <= Date.now()) {
        throw new Rejection(409, "Hold is no longer available");
      }
      // The committed event both reserves the slot beyond expiry and enqueues
      // a capture with an identity that survives restarts.
      append({ type: "capture-requested", holdId, payment: { paymentId: randomUUID(), idempotencyKey, amountCents } });
    });
    return snapshot(this.requireHold(holdId));
  }

  cancel(holdId: string) {
    this.write(append => {
      const hold = this.requireHold(holdId);
      switch (hold.state.status) {
        case "held":
          append({ type: hold.expiresAt <= Date.now() ? "expired" : "cancelled", holdId });
          return;
        case "expired":
        case "cancelled":
          return;
        default:
          throw new Rejection(409, "Cannot cancel a pending or confirmed payment");
      }
    });
    return snapshot(this.requireHold(holdId));
  }

  settle(capture: Capture, chargeId: string): void {
    this.write(append => {
      const { state } = this.requireHold(capture.holdId);
      if (state.status === "pending" && state.payment.paymentId === capture.paymentId) {
        append({ type: "capture-recorded", holdId: capture.holdId, chargeId });
      }
    });
  }

  sweep(): void {
    this.refresh();
    const now = Date.now();
    for (const candidate of this.unpaid) {
      if (candidate.expiresAt > now) continue;
      this.write(append => {
        const cutoff = Date.now();
        for (const hold of this.unpaid) {
          if (hold.expiresAt <= cutoff) append({ type: "expired", holdId: hold.holdId });
        }
      });
      return;
    }
  }

  pendingCaptures(): Capture[] {
    this.refresh();
    const work: Capture[] = [];
    for (const { holdId, state } of this.pending) {
      if (state.status !== "pending") throw new Error("Invalid pending projection");
      const { paymentId, amountCents } = state.payment;
      work.push({ holdId, paymentId, amountCents });
    }
    return work;
  }

  private requireHold(holdId: string): Hold {
    const hold = this.holds.get(holdId);
    if (!hold) throw new Rejection(404, "Unknown hold");
    return hold;
  }

  private write<T>(operation: (append: (event: Event) => void) => T): T {
    // Read the latest journal under the writer lock before checking any
    // preconditions. No network I/O or await occurs inside a transaction.
    this.db.exec("BEGIN IMMEDIATE");
    const appended: Entry[] = [];
    let result: T;
    try {
      this.refresh();
      result = operation(event => {
        const { lastInsertRowid } = this.insert.run(JSON.stringify(event));
        appended.push({ sequence: Number(lastInsertRowid), event });
      });
      this.db.exec("COMMIT");
    } catch (error) {
      this.db.exec("ROLLBACK");
      throw error;
    }
    // Never publish an event to the in-memory read model before commit.
    for (const entry of appended) this.project(entry);
    return result;
  }

  private refresh(): void {
    const entries = this.readAfter.iterate(this.sequence) as Iterable<{ sequence: number; event: string }>;
    for (const row of entries) this.project({ sequence: row.sequence, event: JSON.parse(row.event) as Event });
  }

  private project({ sequence, event }: Entry): void {
    const { holdId } = event;
    if (event.type === "held") {
      const { slotId, customerId, expiresAt } = event;
      const hold: Hold = { holdId, slotId, customerId, expiresAt, state: { status: "held" } };
      this.holds.set(holdId, hold);
      this.owners.set(slotId, holdId);
      this.unpaid.add(hold);
    } else {
      const hold = this.requireHold(holdId);
      switch (event.type) {
        case "expired":
        case "cancelled":
          this.unpaid.delete(hold);
          this.owners.delete(hold.slotId);
          hold.state = { status: event.type };
          break;
        case "capture-requested":
          this.unpaid.delete(hold);
          this.pending.add(hold);
          hold.state = { status: "pending", payment: event.payment };
          break;
        case "capture-recorded":
          if (hold.state.status !== "pending") throw new Error("Receipt without a pending capture");
          this.pending.delete(hold);
          hold.state = { status: "confirmed", payment: hold.state.payment, chargeId: event.chargeId };
          break;
      }
    }
    this.sequence = sequence;
  }
}
