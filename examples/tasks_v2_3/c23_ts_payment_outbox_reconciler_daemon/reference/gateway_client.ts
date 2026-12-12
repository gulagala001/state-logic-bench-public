import { request as httpRequest } from "node:http";
import { request as httpsRequest } from "node:https";
import type { Receipt } from "./ledger.ts";

export type Operation = "charge" | "refund";
type Transaction = { status: "succeeded"; transactionId: string };

export class Gateway {
  base: URL;

  constructor(base: string) {
    this.base = new URL(base);
    if (!["http:", "https:"].includes(this.base.protocol)) throw new Error("Invalid gateway URL");
  }

  async lookup(reference: string, operation: Operation): Promise<Transaction | null> {
    return this.exchange("GET", `/transactions/${encodeURIComponent(reference)}/${operation}`);
  }

  async send(operation: Operation, receipt: Receipt): Promise<Transaction> {
    const { id: reference, account, amount, chargeId } = receipt;
    const body = operation === "refund" ? { reference, account, amount, chargeId } : { reference, account, amount };
    const tx = await this.exchange("POST", `/${operation}s`, JSON.stringify(body), `${operation}/${encodeURIComponent(reference)}`);
    if (!tx) throw new Error("Gateway did not return a transaction");
    return tx;
  }

  private exchange(method: "GET" | "POST", suffix: string, body?: string, key?: string): Promise<Transaction | null> {
    const request = this.base.protocol === "https:" ? httpsRequest : httpRequest;
    const headers = body === undefined ? {} : {
      "Content-Type": "application/json", "Content-Length": Buffer.byteLength(body), "Idempotency-Key": key,
    };
    const path = this.base.pathname.replace(/\/$/, "") + suffix;
    return new Promise((resolve, reject) => {
      const req = request(this.base, { method, path, headers, signal: AbortSignal.timeout(2500) }, response => {
        const chunks: Buffer[] = [];
        let size = 0;
        response.on("error", reject);
        response.on("data", (chunk: Buffer) => {
          size += chunk.length;
          if (size > 16384) response.destroy(new Error("Gateway response too large"));
          else chunks.push(chunk);
        });
        response.on("end", () => {
          if (method === "GET" && response.statusCode === 404) return resolve(null);
          if (response.statusCode !== 200) return reject(new Error(`Gateway HTTP ${response.statusCode}`));
          try {
            const value = JSON.parse(Buffer.concat(chunks).toString("utf8")) as Partial<Transaction>;
            if (value?.status !== "succeeded" || typeof value.transactionId !== "string" || !value.transactionId) {
              throw new Error("Invalid gateway transaction");
            }
            resolve({ status: value.status, transactionId: value.transactionId });
          } catch (error) { reject(error); }
        });
      });
      req.on("error", reject);
      req.end(body);
    });
  }
}
