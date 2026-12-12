import { createServer } from "node:http";
import type { IncomingMessage, ServerResponse } from "node:http";

export type Reply = { reply_id: string; body: string };
export type Thread = {
  thread_id: string; anchor: string; body: string; revision: number; resolved: boolean; replies: Reply[];
};
export type Edit = { expected_rev: number; body?: string; resolved?: boolean };
export type Op = { op_id: string; thread_id: string; expected_rev: number } &
  ({ kind: "edit"; body: string } | ({ kind: "reply" } & Reply));
export type Mention = { key: string; doc_id: string; thread_id: string; recipient: string; reply_id?: string };
export type Review = {
  get(doc: string, thread: string): Thread;
  create(doc: string, thread: string, anchor: string, body: string): Thread[];
  reply(doc: string, thread: string, reply: Reply): Thread[];
  edit(doc: string, thread: string, patch: Edit): Thread[];
  batch(doc: string, ops: Op[]): Thread[];
};

export class Rejected extends Error {
  constructor(message: string, publicStatus = 400) { super(message); this.status = publicStatus; }
  readonly status: number;
}

export function mentions(body: string): string[] {
  return [...new Set(Array.from(body.matchAll(/(?<![\w@])@([A-Za-z0-9_]+)/g), match => match[1]))];
}

function text(value: unknown, max = 160): string {
  if (typeof value !== "string" || !value.trim() || value.length > max || value.includes("\0")) {
    throw new Rejected("invalid text field");
  }
  return value;
}
const comment = (value: unknown) => text(value, 128 * 1024);
function revision(value: unknown): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 0) throw new Rejected("invalid revision");
  return value;
}
function object(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Rejected("expected a JSON object");
  return value as Record<string, unknown>;
}
function operation(value: unknown): Op {
  const raw = object(value);
  const base = { op_id: text(raw.op_id), thread_id: text(raw.thread_id), expected_rev: revision(raw.expected_rev) };
  if (raw.kind === "reply") return { ...base, kind: "reply", reply_id: text(raw.reply_id), body: comment(raw.body) };
  if (raw.kind === "edit") return { ...base, kind: "edit", body: comment(raw.body) };
  throw new Rejected("unknown offline operation");
}
async function json(req: IncomingMessage) {
  const chunks: Buffer[] = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > 2 * 1024 * 1024) throw new Rejected("request too large", 413);
    chunks.push(chunk);
  }
  try { return object(JSON.parse(Buffer.concat(chunks).toString("utf8"))); }
  catch { throw new Rejected("expected a JSON object"); }
}

class Stream {
  #blocked = false;
  #queued: string[] = [];
  #bytes = 0;
  readonly res: ServerResponse;
  constructor(res: ServerResponse) {
    this.res = res;
    res.on("drain", () => {
      this.#blocked = false;
      while (!this.#blocked && this.#queued.length) {
        const frame = this.#queued.shift()!;
        this.#bytes -= Buffer.byteLength(frame);
        this.send(frame);
      }
    });
  }
  send(frame: string) {
    if (this.res.destroyed) return;
    if (!this.#blocked) this.#blocked = !this.res.write(frame);
    else {
      this.#bytes += Buffer.byteLength(frame);
      // A stuck socket owns only a bounded queue. It can reconnect and refetch.
      if (this.#bytes > 512 * 1024) this.res.destroy();
      else this.#queued.push(frame);
    }
  }
}

export function serve(port: number, store: Review, onChange: (doc: string) => void) {
  const listeners = new Map<string, Set<Stream>>();
  const keepAlive = setInterval(() => {
    for (const streams of listeners.values()) for (const stream of streams) stream.send(": heartbeat\n\n");
  }, 15_000);
  keepAlive.unref();
  createServer((req, res) => {
    function respond(status: number, value: unknown) {
      res.writeHead(status, { "Content-Type": "application/json" }).end(JSON.stringify(value));
    }
    async function route() {
      const path = new URL(req.url ?? "/", "http://localhost").pathname.split("/").slice(1).map(decodeURIComponent);
      const method = req.method;
      if (method === "GET" && path.length === 1 && path[0] === "health") return respond(200, { ok: true });
      const [scope, rawDoc, resource, rawThread, action] = path;
      if (scope !== "docs" || rawDoc === undefined) throw new Rejected("route not found", 404);
      const doc = text(rawDoc);
      if (method === "GET" && resource === "events" && path.length === 3) {
        const streams = listeners.get(doc) ?? new Set<Stream>();
        listeners.set(doc, streams);
        res.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-cache" });
        res.flushHeaders();
        const stream = new Stream(res);
        streams.add(stream);
        res.on("close", () => {
          streams.delete(stream);
          if (!streams.size) listeners.delete(doc);
        });
        stream.send(": connected\n\n");
        return;
      }
      let updates: Thread[];
      if (method === "POST" && resource === "batch" && path.length === 3) {
        const { ops } = await json(req);
        if (!Array.isArray(ops)) throw new Rejected("expected ops array");
        updates = store.batch(doc, ops.map(operation));
      } else if (method === "POST" && resource === "threads" && path.length === 3) {
        const data = await json(req);
        updates = store.create(doc, text(data.thread_id), text(data.anchor, 4096), comment(data.body));
      } else if (resource === "threads" && rawThread !== undefined) {
        const thread = text(rawThread);
        if (method === "GET" && path.length === 4) return respond(200, store.get(doc, thread));
        if (method === "POST" && path.length === 5 && action === "replies") {
          const data = await json(req);
          updates = store.reply(doc, thread, { reply_id: text(data.reply_id), body: comment(data.body) });
        } else if (method === "PATCH" && path.length === 4) {
          const data = await json(req);
          const patch: Edit = { expected_rev: revision(data.expected_rev) };
          if (data.body !== undefined) patch.body = comment(data.body);
          if (typeof data.resolved === "boolean") patch.resolved = data.resolved;
          if (patch.body === undefined && patch.resolved === undefined) throw new Rejected("no edit supplied");
          updates = store.edit(doc, thread, patch);
        } else throw new Rejected("route not found", 404);
      } else throw new Rejected("route not found", 404);
      const streams = listeners.get(doc);
      if (streams?.size) for (const thread of updates) {
        const frame = `data: ${JSON.stringify(thread)}\n\n`;
        for (const stream of streams) stream.send(frame);
      }
      onChange(doc);
      respond(200, { accepted: true });
    }
    route().catch(err => {
      if (res.headersSent) { res.destroy(); return; }
      if (err instanceof Rejected) respond(err.status, { error: err.message });
      else if (err instanceof URIError) respond(400, { error: "invalid path" });
      else {
        console.error(err);
        respond(500, { error: "could not complete review request" });
      }
    });
  }).listen(port, "127.0.0.1");
}
