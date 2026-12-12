import type { IncomingMessage, ServerResponse } from "node:http";
import type { Hold, Ledger } from "./db.ts";
import type { Payments } from "./payments.ts";

class RequestError extends Error {
  readonly status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

function send(res: ServerResponse, code: number, value: unknown): void {
  const data = JSON.stringify(value);
  res.writeHead(code, { "content-type": "application/json", "cache-control": "no-store" });
  res.end(data);
}

async function read(req: IncomingMessage): Promise<Record<string, unknown>> {
  const chunks: Buffer[] = [];
  let length = 0;
  for await (const chunk of req.iterator({ destroyOnReturn: false })) {
    length += chunk.length;
    if (length > 64 * 1024) {
      req.resume();
      throw new RequestError(413, "Request body is too large");
    }
    chunks.push(chunk);
  }
  try {
    const value = JSON.parse(Buffer.concat(chunks).toString("utf8"));
    if (value !== null && typeof value === "object" && !Array.isArray(value)) return value;
  } catch {
    // Use the same error for malformed JSON and a non-object body.
  }
  throw new RequestError(400, "Expected a JSON object");
}

function positiveInteger(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0;
}

function view(hold: Hold) {
  const { holdId, status, slotId, customerId, expiresAt } = hold;
  if (hold.status === "confirmed") return { holdId, status: hold.status, chargeId: hold.chargeId };
  return { holdId, status: status === "held" && expiresAt <= Date.now() ? "expired" : status,
    slotId, customerId, expiresAt };
}

async function dispatch(req: IncomingMessage, res: ServerResponse, ledger: Ledger, payments: Payments): Promise<void> {
  // Only the origin-form path is relevant; ignore the query string.
  const path = (req.url ?? "/").split("?", 1)[0];
  if (req.method === "GET" && path === "/health") return send(res, 200, { ready: true });
  if (req.method === "POST" && path === "/holds") {
    const { slotId, customerId, ttlMs } = await read(req);
    if (typeof slotId !== "string" || typeof customerId !== "string" || !positiveInteger(ttlMs)) {
      throw new RequestError(400, "Specify slot, customer and a positive hold duration");
    }
    let hold: ReturnType<Ledger["create"]>;
    try {
      hold = ledger.create(slotId, customerId, ttlMs);
    } catch (error) {
      if (error instanceof RangeError) throw new RequestError(400, error.message);
      throw error;
    }
    if (!hold) throw new RequestError(409, "Slot is occupied");
    return send(res, 201, hold);
  }

  const match = /^\/holds\/([^/]+)(?:\/(confirm|cancel))?$/.exec(path);
  if (!match) throw new RequestError(404, "Unknown route");
  let holdId: string;
  try {
    holdId = decodeURIComponent(match[1]);
  } catch {
    throw new RequestError(400, "Invalid hold ID");
  }
  const action = match[2];
  if (req.method === "GET" && !action) {
    const hold = ledger.get(holdId);
    if (!hold) throw new RequestError(404, "Unknown hold");
    return send(res, 200, view(hold.status === "pending" ? await payments.lookup(hold) : hold));
  }
  if (req.method === "POST" && action === "cancel") {
    const hold = ledger.cancel(holdId);
    if (!hold) throw new RequestError(404, "Unknown hold");
    if (hold.status === "confirmed" || hold.status === "pending") {
      throw new RequestError(409, "Payment has already started");
    }
    return send(res, 200, view(hold));
  }
  if (req.method === "POST" && action === "confirm") {
    const { idempotencyKey, amountCents } = await read(req);
    if (typeof idempotencyKey !== "string" || !positiveInteger(amountCents)) {
      throw new RequestError(400, "Specify a confirmation key and a positive amount");
    }
    const decision = ledger.beginConfirm(holdId, idempotencyKey, amountCents);
    if (decision.kind === "missing") throw new RequestError(404, "Unknown hold");
    if (decision.kind === "conflict") throw new RequestError(409, "Cannot confirm hold with those terms");
    if (decision.kind === "confirmed") return send(res, 200, view(decision.hold));
    const hold = await payments.capture(decision.hold, decision.fresh);
    return send(res, hold.status === "confirmed" ? 200 : 202, view(hold));
  }
  throw new RequestError(404, "Unknown route");
}

export async function route(req: IncomingMessage, res: ServerResponse, ledger: Ledger, payments: Payments): Promise<void> {
  try {
    await dispatch(req, res, ledger, payments);
  } catch (error) {
    if (res.destroyed) return;
    if (res.headersSent) {
      res.destroy();
    } else if (error instanceof RequestError) {
      send(res, error.status, { error: error.message });
    } else {
      console.error(error);
      send(res, 500, { error: "Internal error" });
    }
  }
}
