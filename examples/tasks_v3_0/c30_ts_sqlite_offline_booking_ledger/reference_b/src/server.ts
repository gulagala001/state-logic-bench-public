import { createServer } from "node:http";
import type { IncomingMessage, ServerResponse } from "node:http";
import { parseArgs } from "node:util";
import { Journal, Rejection } from "./journal.ts";
import { Worker } from "./worker.ts";

function send(response: ServerResponse, status: number, body: unknown): void {
  response.writeHead(status, { "content-type": "application/json" });
  response.end(JSON.stringify(body));
}

async function readBody(request: IncomingMessage): Promise<Record<string, unknown>> {
  request.setEncoding("utf8");
  let text = "";
  for await (const chunk of request.iterator({ destroyOnReturn: false })) {
    text += chunk;
    if (text.length > 65536) {
      request.resume();
      throw new Rejection(413, "Request body is too large");
    }
  }
  try {
    const value = JSON.parse(text);
    if (value !== null && typeof value === "object" && !Array.isArray(value)) return value;
  } catch {
    // Use the same error for a malformed body and a non-object JSON value.
  }
  throw new Rejection(400, "Expected a JSON object");
}

function nonempty(value: unknown): value is string {
  return typeof value === "string" && value.length > 0;
}

function positiveInteger(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0;
}

async function route(request: IncomingMessage, response: ServerResponse, journal: Journal): Promise<void> {
  const { method } = request;
  const path = new URL(request.url ?? "/", "http://127.0.0.1").pathname;
  if (method === "GET" && path === "/health") return send(response, 200, { ready: true });
  if (method === "POST" && path === "/holds") {
    const { slotId, customerId, ttlMs } = await readBody(request);
    if (!nonempty(slotId) || !nonempty(customerId) || !positiveInteger(ttlMs)) {
      throw new Rejection(400, "Specify slot, customer, and positive hold duration");
    }
    return send(response, 201, journal.create(slotId, customerId, ttlMs));
  }
  const match = /^\/holds\/([^/]+)(?:\/(confirm|cancel))?$/.exec(path);
  if (!match) throw new Rejection(404, "Unknown route");
  let holdId: string;
  try {
    holdId = decodeURIComponent(match[1]);
  } catch {
    throw new Rejection(400, "Invalid hold ID");
  }
  const action = match[2];
  if (method === "GET" && !action) return send(response, 200, journal.get(holdId));
  if (method === "POST" && action === "cancel") return send(response, 200, journal.cancel(holdId));
  if (method === "POST" && action === "confirm") {
    const { idempotencyKey, amountCents } = await readBody(request);
    if (!nonempty(idempotencyKey) || !positiveInteger(amountCents)) {
      throw new Rejection(400, "Specify confirmation key and positive amount");
    }
    const hold = journal.confirm(holdId, idempotencyKey, amountCents);
    return send(response, hold.status === "confirmed" ? 200 : 202, hold);
  }
  throw new Rejection(404, "Unknown route");
}

const { values } = parseArgs({ options: {
  port: { type: "string" },
  "data-dir": { type: "string" },
  "acquirer-url": { type: "string" },
} });
const port = Number(values.port);
if (!Number.isInteger(port) || port < 1 || port > 65535 || !values["data-dir"] || !values["acquirer-url"]) {
  throw new Error("Set --port, --data-dir and --acquirer-url");
}
const journal = new Journal(values["data-dir"]);
const worker = new Worker(journal, values["acquirer-url"]);
createServer((request, response) => {
  void route(request, response, journal).catch(error => {
    if (response.destroyed || response.writableEnded) return;
    if (error instanceof Rejection) {
      send(response, error.status, { error: error.message });
    } else {
      console.error(error);
      send(response, 500, { error: "Internal error" });
    }
  });
}).listen(port, "127.0.0.1", () => worker.start());
