import { mkdirSync } from "node:fs";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { mentions, Rejected } from "./http.ts";
import type { Edit, Mention, Op, Reply, Thread } from "./http.ts";

type Command = { type: "batch"; ops: Op[] } | ({ thread: string } & (
  { type: "create"; anchor: string; body: string } |
  { type: "reply"; reply: Reply } |
  { type: "edit"; edit: Edit }
));

type Projection = {
  threads: Map<string, Thread>;
  receipts: Map<string, string>;
  waiting: Map<string, Op[]>;
};

function empty(): Projection {
  return { threads: new Map(), receipts: new Map(), waiting: new Map() };
}

// No projection changes escape until the entire command has been validated and appended.
function project(previous: Projection, doc: string, command: Command) {
  const next = {
    threads: new Map(previous.threads), receipts: new Map(previous.receipts), waiting: new Map(previous.waiting),
  };
  const changes: Thread[] = [];
  const deliveries: Mention[] = [];
  function notify(thread: string, body: string, reply?: string) {
    for (const recipient of mentions(body)) {
      const key = Buffer.from(JSON.stringify([doc, thread, reply ?? null, recipient])).toString("base64url");
      deliveries.push({ key, doc_id: doc, thread_id: thread, recipient, reply_id: reply });
    }
  }
  function publish(thread: Thread) {
    next.threads.set(thread.thread_id, thread);
    changes.push(thread);
  }
  function addReply(thread: Thread, { reply_id, body }: Reply) {
    if (thread.replies.some(reply => reply.reply_id === reply_id)) return false;
    publish({ ...thread, revision: thread.revision + 1, replies: [...thread.replies, { reply_id, body }] });
    notify(thread.thread_id, body, reply_id);
    return true;
  }
  function editThread(thread: Thread, { body, resolved }: Edit) {
    publish({ ...thread, revision: thread.revision + 1, body: body ?? thread.body, resolved: resolved ?? thread.resolved });
    if (body !== undefined) notify(thread.thread_id, body);
  }
  function applyWaiting(id: string) {
    let thread = next.threads.get(id);
    if (!thread) return;
    const queue = (next.waiting.get(id) ?? []).slice().sort((a, b) => a.expected_rev - b.expected_rev ||
      Buffer.compare(Buffer.from(a.op_id), Buffer.from(b.op_id)));
    let index = 0;
    while (index < queue.length && queue[index].expected_rev <= thread.revision) {
      const op = queue[index++];
      if (op.expected_rev !== thread.revision) continue;
      if (op.kind === "reply") addReply(thread, op);
      else editThread(thread, op);
      thread = next.threads.get(id)!;
    }
    if (index === queue.length) next.waiting.delete(id);
    else next.waiting.set(id, queue.slice(index));
  }

  if (command.type === "batch") {
    const affected = new Set<string>();
    for (const op of command.ops) {
      const fingerprint = JSON.stringify(op);
      const receipt = next.receipts.get(op.op_id);
      if (receipt !== undefined && receipt !== fingerprint) throw new Rejected("op_id reused for different work", 409);
      if (receipt === undefined) {
        next.receipts.set(op.op_id, fingerprint);
        next.waiting.set(op.thread_id, [...(next.waiting.get(op.thread_id) ?? []), op]);
        affected.add(op.thread_id);
      }
    }
    for (const id of affected) applyWaiting(id);
  } else {
    const id = command.thread;
    const thread = next.threads.get(id);
    if (command.type === "create") {
      if (thread) throw new Rejected("thread already exists", 409);
      const { anchor, body } = command;
      publish({ thread_id: id, anchor, body, revision: 1, resolved: false, replies: [] });
      notify(id, body);
    } else if (!thread) throw new Rejected("thread not found", 404);
    else if (command.type === "reply") {
      if (!addReply(thread, command.reply)) throw new Rejected("reply already exists", 409);
    } else {
      if (thread.revision !== command.edit.expected_rev) throw new Rejected("thread revision changed", 409);
      editThread(thread, command.edit);
    }
    applyWaiting(id);
  }
  return { next, changes, deliveries };
}

export class Journal {
  readonly #db: DatabaseSync;
  readonly #docs = new Map<string, Projection>();
  readonly #seen = new Set<string>();
  readonly #pending = new Map<string, Mention>();

  constructor(dir: string) {
    mkdirSync(dir, { recursive: true });
    this.#db = new DatabaseSync(join(dir, "journal.sqlite"));
    this.#db.exec(`
      PRAGMA journal_mode=WAL;
      PRAGMA synchronous=FULL;
      CREATE TABLE IF NOT EXISTS journal (seq INTEGER PRIMARY KEY, doc TEXT NOT NULL, command TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS receipts (key TEXT PRIMARY KEY);
    `);
    const confirmed = new Set(this.#db.prepare("SELECT key FROM receipts").all().map(row => row.key as string));
    for (const row of this.#db.prepare("SELECT doc, command FROM journal ORDER BY seq").iterate()) {
      const doc = row.doc as string;
      const result = project(this.#docs.get(doc) ?? empty(), doc, JSON.parse(row.command as string));
      this.#install(doc, result, confirmed);
    }
  }

  #install(doc: string, result: ReturnType<typeof project>, confirmed?: Set<string>) {
    this.#docs.set(doc, result.next);
    for (const job of result.deliveries) {
      if (this.#seen.has(job.key)) continue;
      this.#seen.add(job.key);
      if (!confirmed?.has(job.key)) this.#pending.set(job.key, job);
    }
  }
  #submit(doc: string, command: Command): Thread[] {
    const result = project(this.#docs.get(doc) ?? empty(), doc, command);
    this.#db.prepare("INSERT INTO journal(doc, command) VALUES (?, ?)").run(doc, JSON.stringify(command));
    this.#install(doc, result);
    return result.changes;
  }

  get(doc: string, thread: string): Thread {
    const value = this.#docs.get(doc)?.threads.get(thread);
    if (!value) throw new Rejected("thread not found", 404);
    return value;
  }
  create(doc: string, thread: string, anchor: string, body: string) {
    return this.#submit(doc, { type: "create", thread, anchor, body });
  }
  reply(doc: string, thread: string, reply: Reply) {
    return this.#submit(doc, { type: "reply", thread, reply });
  }
  edit(doc: string, thread: string, edit: Edit) {
    return this.#submit(doc, { type: "edit", thread, edit });
  }
  batch(doc: string, ops: Op[]) {
    return this.#submit(doc, { type: "batch", ops });
  }

  pending(): Iterable<Mention> { return this.#pending.values(); }
  confirmed(key: string) {
    this.#db.prepare("INSERT OR IGNORE INTO receipts(key) VALUES (?)").run(key);
    this.#pending.delete(key);
  }
}
