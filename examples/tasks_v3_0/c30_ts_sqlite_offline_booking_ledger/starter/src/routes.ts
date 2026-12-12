import type { IncomingMessage, ServerResponse } from "node:http";
import type { Acquirer } from "./acquirer.ts";
import type { Ledger } from "./db.ts";

function send(res: ServerResponse, code: number, value: unknown): void {
  res.writeHead(code, { "content-type": "application/json" });
  res.end(JSON.stringify(value));
}

async function read(req: IncomingMessage): Promise<Record<string, unknown>> {
  let raw = "";
  for await (const chunk of req) raw += chunk;
  return JSON.parse(raw);
}

function positive(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0;
}

export async function route(req: IncomingMessage, res: ServerResponse, ledger: Ledger, acquirer: Acquirer) {
  const path = new URL(req.url ?? "/", "http://localhost").pathname;
  if (req.method === "GET" && path === "/health") return send(res, 200, { ready: true });
  if (req.method === "POST" && path === "/holds") {
    const { slotId, customerId, ttlMs } = await read(req);
    if (typeof slotId !== "string" || !slotId || typeof customerId !== "string" || !customerId || !positive(ttlMs)) {
      return send(res, 400, { error: "Specify slot, customer and hold duration" });
    }
    if (ledger.occupied(slotId)) return send(res, 409, { error: "Seat taken" });
    return send(res, 201, ledger.add(slotId, customerId, ttlMs));
  }
  const match = /^\/holds\/([^/]+)(?:\/(confirm|cancel))?$/.exec(path);
  const hold = match && ledger.get(decodeURIComponent(match[1]));
  if (!hold || !match) return send(res, 404, { error: "Unknown hold" });
  if (req.method === "GET" && !match[2]) {
    const status = hold.status === "held" && hold.expiresAt <= Date.now() ? "expired" : hold.status;
    return send(res, 200, { ...hold, status });
  }
  if (req.method === "POST" && match[2] === "cancel") {
    return ledger.cancel(hold.holdId) ? send(res, 200, { status: "cancelled" })
      : send(res, 409, { error: "Cannot cancel" });
  }
  if (req.method === "POST" && match[2] === "confirm") {
    const { idempotencyKey, amountCents } = await read(req);
    if (typeof idempotencyKey !== "string" || !idempotencyKey || !positive(amountCents)) {
      return send(res, 400, { error: "Specify a confirmation key and amount" });
    }
    if (hold.status === "confirmed" && hold.confirmKey === idempotencyKey && hold.amountCents === amountCents) {
      return send(res, 200, { holdId: hold.holdId, status: "confirmed", chargeId: hold.chargeId });
    }
    if (hold.status !== "held" || hold.expiresAt <= Date.now()) return send(res, 409, { error: "Hold unavailable" });
    try {
      const chargeId = await acquirer.capture(hold.holdId, amountCents);
      return send(res, 200, ledger.confirm(hold.holdId, idempotencyKey, amountCents, chargeId));
    } catch {
      return send(res, 503, { error: "Cannot reach acquirer" });
    }
  }
  return send(res, 404, { error: "Unknown route" });
}
