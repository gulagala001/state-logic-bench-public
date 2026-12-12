import type { Capture, Journal } from "./journal.ts";

const WORK_INTERVAL_MS = 40;
const RETRY_DELAY_MS = 120;
const ACQUIRER_TIMEOUT_MS = 800;
const MAX_IN_FLIGHT = 8;

export class Worker {
  private journal: Journal;
  private chargesUrl: string;
  private inFlight = new Set<string>();
  private retryAt = new Map<string, number>();

  constructor(journal: Journal, acquirerUrl: string) {
    this.journal = journal;
    this.chargesUrl = `${acquirerUrl.replace(/\/+$/, "")}/charges`;
  }

  start(): void {
    this.tick();
    setInterval(() => this.tick(), WORK_INTERVAL_MS).unref();
  }

  private tick(): void {
    try {
      this.journal.sweep();
      const work = this.journal.pendingCaptures();
      const pendingIds = new Set(work.map(capture => capture.paymentId));
      for (const id of this.retryAt.keys()) {
        if (!pendingIds.has(id)) this.retryAt.delete(id);
      }
      const now = Date.now();
      for (const capture of work) {
        const id = capture.paymentId;
        if (this.inFlight.size >= MAX_IN_FLIGHT) break;
        if (this.inFlight.has(id) || (this.retryAt.get(id) ?? 0) > now) continue;
        this.inFlight.add(id);
        void this.reconcile(capture).catch(error => {
          console.error("Could not record payment receipt", error);
        }).finally(() => {
          this.inFlight.delete(id);
          this.retryAt.set(id, Date.now() + RETRY_DELAY_MS);
        });
      }
    } catch (error) {
      console.error("Could not read booking journal", error);
    }
  }

  private async reconcile(capture: Capture): Promise<void> {
    // A pending event may already have charged before a crash or timeout.
    // Look up its receipt first, even when running the job after startup.
    let chargeId = await this.receipt(`${this.chargesUrl}/${encodeURIComponent(capture.paymentId)}`);
    if (chargeId === undefined) {
      // A missing receipt (or a failed lookup) doesn't establish a failed
      // charge. This retry always uses the journaled identity and terms.
      chargeId = await this.receipt(this.chargesUrl, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(capture),
      });
    }
    if (chargeId !== undefined) this.journal.settle(capture, chargeId);
  }

  private async receipt(url: string, init?: RequestInit): Promise<string | undefined> {
    try {
      const response = await fetch(url, { ...init, redirect: "error", signal: AbortSignal.timeout(ACQUIRER_TIMEOUT_MS) });
      if (!response.ok) {
        await response.body?.cancel();
        return undefined;
      }
      const { chargeId } = await response.json();
      return typeof chargeId === "string" ? chargeId : undefined;
    } catch {
      // Keep the slot reserved and let the next pass reconcile the same job.
      return undefined;
    }
  }
}
