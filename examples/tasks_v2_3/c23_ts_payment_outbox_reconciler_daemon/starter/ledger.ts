import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";

// Receipt states: pending, processing, charged, canceled, refund_pending,
// refunding, refunded. IDs refer to the two distinct acquirer transactions.
export type Receipt = {
  id: string;
  account: string;
  amount: number;
  status: string;
  chargeId: string | null;
  refundId: string | null;
};

export class Ledger {
  path: string;

  constructor(dir: string) {
    mkdirSync(dir, { recursive: true });
    this.path = join(dir, "orders.json");
  }

  all(): Receipt[] {
    try {
      return JSON.parse(readFileSync(this.path, "utf8"));
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === "ENOENT") return [];
      throw error;
    }
  }

  save(rows: Receipt[]): void { writeFileSync(this.path, JSON.stringify(rows)); }

  get(id: string): Receipt {
    const row = this.all().find(row => row.id === id);
    if (!row) throw new Error(`Unknown order: ${id}`);
    return row;
  }

  submit(id: string, account: string, amount: number): Receipt {
    const rows = this.all();
    const prior = rows.find(row => row.id === id);
    if (prior) return prior;
    const row = { id, account, amount, status: "pending", chargeId: null, refundId: null };
    rows.push(row);
    this.save(rows);
    return row;
  }

  cancel(id: string): Receipt {
    return this.update(id, row => { if (row.status === "pending") row.status = "canceled"; });
  }

  refund(id: string): Receipt {
    return this.update(id, row => { if (row.status === "charged") row.status = "refund_pending"; });
  }

  update(id: string, apply: (row: Receipt) => void): Receipt {
    const rows = this.all();
    const row = rows.find(row => row.id === id);
    if (!row) throw new Error(`Unknown order: ${id}`);
    apply(row);
    this.save(rows);
    return row;
  }

  close(): void {}
}
