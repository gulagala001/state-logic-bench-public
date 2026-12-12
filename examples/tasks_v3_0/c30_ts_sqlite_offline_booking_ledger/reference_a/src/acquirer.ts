export type ChargeTerms = { paymentId: string; holdId: string; amountCents: number };

export class Acquirer {
  private readonly charges: string;

  constructor(base: string) {
    const url = new URL(base);
    if (url.protocol !== "http:" && url.protocol !== "https:") throw new Error("Invalid acquirer protocol");
    url.pathname = `${url.pathname.replace(/\/+$/, "")}/`;
    this.charges = new URL("charges", url).href;
  }

  capture(terms: ChargeTerms): Promise<string | undefined> {
    return this.receipt(this.charges, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(terms),
    });
  }

  lookup(paymentId: string): Promise<string | undefined> {
    return this.receipt(`${this.charges}/${encodeURIComponent(paymentId)}`, { method: "GET" });
  }

  private async receipt(url: string, init: RequestInit): Promise<string | undefined> {
    try {
      const response = await fetch(url, { ...init, redirect: "error", signal: AbortSignal.timeout(1000) });
      if (!response.ok) {
        await response.body?.cancel();
        return undefined;
      }
      const body = await response.json();
      return typeof body?.chargeId === "string" ? body.chargeId : undefined;
    } catch {
      // A timeout, lost body, or transport failure is not proof of nonpayment.
      return undefined;
    }
  }
}
