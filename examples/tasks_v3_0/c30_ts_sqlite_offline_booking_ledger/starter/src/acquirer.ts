import { randomUUID } from "node:crypto";

export class Acquirer {
  private url: string;

  constructor(url: string) {
    this.url = url.replace(/\/$/, "");
  }

  async capture(holdId: string, amountCents: number): Promise<string> {
    const response = await fetch(`${this.url}/charges`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ paymentId: randomUUID(), holdId, amountCents }),
      signal: AbortSignal.timeout(1000),
    });
    if (!response.ok) throw new Error("Acquirer unavailable");
    const { chargeId } = await response.json();
    if (typeof chargeId !== "string") throw new Error("Missing charge receipt");
    return chargeId;
  }
}
