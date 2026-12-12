import { mkdirSync } from "node:fs";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { Rejected } from "./http.ts";
import type { Edit, Op, Reply, Thread } from "./http.ts";
import type { Notifier } from "./notifier.ts";

// The prototype keeps each review thread as a single SQLite value.
export class Store {
  readonly db: DatabaseSync;
  readonly notifier: Notifier;
  constructor(dir: string, notifier: Notifier) {
    this.notifier = notifier;
    mkdirSync(dir, { recursive: true });
    this.db = new DatabaseSync(join(dir, "review.sqlite"));
    this.db.exec(`PRAGMA journal_mode=WAL;
      CREATE TABLE IF NOT EXISTS threads (doc TEXT, thread TEXT, snapshot TEXT, PRIMARY KEY(doc, thread));`);
  }
  get(doc: string, thread: string): Thread {
    const row = this.db.prepare("SELECT snapshot FROM threads WHERE doc=? AND thread=?").get(doc, thread);
    if (!row) throw new Rejected("thread not found", 404);
    return JSON.parse(row.snapshot as string);
  }
  #save(doc: string, thread: Thread) {
    this.db.prepare("INSERT OR REPLACE INTO threads VALUES (?, ?, ?)").run(doc, thread.thread_id, JSON.stringify(thread));
    return [thread];
  }
  create(doc: string, thread: string, anchor: string, body: string) {
    const snapshot = { thread_id: thread, anchor, body, revision: 1, resolved: false, replies: [] };
    const result = this.db.prepare("INSERT OR IGNORE INTO threads VALUES (?, ?, ?)").run(doc, thread, JSON.stringify(snapshot));
    if (!result.changes) throw new Rejected("thread already exists", 409);
    this.notifier.send(doc, thread, body);
    return [snapshot];
  }
  reply(doc: string, thread: string, reply: Reply) {
    const snapshot = this.get(doc, thread);
    snapshot.replies.push({ reply_id: reply.reply_id, body: reply.body });
    snapshot.revision++;
    const result = this.#save(doc, snapshot);
    this.notifier.send(doc, thread, reply.body, reply.reply_id);
    return result;
  }
  edit(doc: string, thread: string, patch: Edit) {
    const snapshot = this.get(doc, thread);
    if (patch.body !== undefined) snapshot.body = patch.body;
    if (patch.resolved !== undefined) snapshot.resolved = patch.resolved;
    snapshot.revision++;
    const result = this.#save(doc, snapshot);
    if (patch.body !== undefined) this.notifier.send(doc, thread, patch.body);
    return result;
  }
  batch(doc: string, ops: Op[]) {
    return ops.flatMap(op => op.kind === "reply" ? this.reply(doc, op.thread_id, op) : this.edit(doc, op.thread_id, op));
  }
}
