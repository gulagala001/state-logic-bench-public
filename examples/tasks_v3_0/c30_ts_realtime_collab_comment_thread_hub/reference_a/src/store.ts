import { mkdirSync } from "node:fs";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { mentions, Rejected } from "./http.ts";
import type { Edit, Mention, Op, Reply, Thread } from "./http.ts";

type ThreadRow = Omit<Thread, "resolved" | "replies"> & { resolved: number };

export class Store {
  readonly db: DatabaseSync;

  constructor(dir: string) {
    mkdirSync(dir, { recursive: true });
    this.db = new DatabaseSync(join(dir, "review.sqlite"));
    this.db.exec(`
      PRAGMA journal_mode=WAL;
      PRAGMA synchronous=FULL;
      CREATE TABLE IF NOT EXISTS threads (
        doc TEXT, thread_id TEXT, anchor TEXT NOT NULL, body TEXT NOT NULL,
        revision INTEGER NOT NULL, resolved INTEGER NOT NULL, PRIMARY KEY(doc, thread_id)
      );
      CREATE TABLE IF NOT EXISTS replies (
        doc TEXT, thread TEXT, reply_id TEXT, body TEXT NOT NULL, revision INTEGER NOT NULL,
        PRIMARY KEY(doc, thread, reply_id), FOREIGN KEY(doc, thread) REFERENCES threads(doc, thread_id)
      );
      CREATE TABLE IF NOT EXISTS inbox (
        doc TEXT, op_id TEXT, thread TEXT, expected_rev INTEGER, payload TEXT NOT NULL,
        pending INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(doc, op_id)
      );
      CREATE INDEX IF NOT EXISTS ready_ops ON inbox(doc, thread, expected_rev, op_id) WHERE pending=1;
      CREATE TABLE IF NOT EXISTS outbox (
        seq INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE, doc TEXT NOT NULL, payload TEXT NOT NULL,
        sent INTEGER NOT NULL DEFAULT 0
      );
      CREATE INDEX IF NOT EXISTS unsent ON outbox(doc, seq) WHERE sent=0;
    `);
  }

  #write(fn: () => Thread[]): Thread[] {
    this.db.exec("BEGIN IMMEDIATE");
    try {
      const snapshots = fn();
      this.db.exec("COMMIT");
      return snapshots;
    } catch (err) {
      this.db.exec("ROLLBACK");
      throw err;
    }
  }

  get(doc: string, thread: string): Thread {
    const row = this.db.prepare("SELECT thread_id, anchor, body, revision, resolved FROM threads WHERE doc=? AND thread_id=?")
      .get(doc, thread) as ThreadRow | undefined;
    if (!row) throw new Rejected("thread not found", 404);
    const replies = this.db.prepare("SELECT reply_id, body FROM replies WHERE doc=? AND thread=? ORDER BY revision")
      .all(doc, thread) as Reply[];
    return { ...row, resolved: !!row.resolved, replies };
  }

  create(doc: string, thread: string, anchor: string, body: string): Thread[] {
    return this.#write(() => {
      const result = this.db.prepare("INSERT OR IGNORE INTO threads VALUES (?, ?, ?, ?, 1, 0)").run(doc, thread, anchor, body);
      if (!result.changes) throw new Rejected("thread already exists", 409);
      this.#mention(doc, thread, body);
      return [this.get(doc, thread), ...this.#drain(doc, thread)];
    });
  }

  #addReply(doc: string, thread: string, nextRev: number, reply: Reply): boolean {
    const result = this.db.prepare("INSERT OR IGNORE INTO replies VALUES (?, ?, ?, ?, ?)")
      .run(doc, thread, reply.reply_id, reply.body, nextRev);
    if (!result.changes) return false;
    this.db.prepare("UPDATE threads SET revision=? WHERE doc=? AND thread_id=?").run(nextRev, doc, thread);
    this.#mention(doc, thread, reply.body, reply.reply_id);
    return true;
  }

  reply(doc: string, thread: string, reply: Reply): Thread[] {
    return this.#write(() => {
      if (!this.#addReply(doc, thread, this.get(doc, thread).revision + 1, reply)) {
        throw new Rejected("reply already exists", 409);
      }
      return [this.get(doc, thread), ...this.#drain(doc, thread)];
    });
  }

  #patch(doc: string, thread: string, edit: Edit) {
    const result = this.db.prepare(`UPDATE threads SET body=coalesce(?, body),
      resolved=coalesce(?, resolved), revision=revision+1 WHERE doc=? AND thread_id=? AND revision=?`)
      .run(edit.body ?? null, edit.resolved === undefined ? null : Number(edit.resolved), doc, thread, edit.expected_rev);
    if (!result.changes) throw new Rejected("thread revision changed", 409);
    if (edit.body !== undefined) this.#mention(doc, thread, edit.body);
  }

  edit(doc: string, thread: string, edit: Edit): Thread[] {
    return this.#write(() => {
      this.#patch(doc, thread, edit);
      return [this.get(doc, thread), ...this.#drain(doc, thread)];
    });
  }

  batch(doc: string, ops: Op[]): Thread[] {
    return this.#write(() => {
      const affected = new Set<string>();
      for (const op of ops) {
        const payload = JSON.stringify(op);
        const result = this.db.prepare("INSERT OR IGNORE INTO inbox(doc, op_id, thread, expected_rev, payload) VALUES (?, ?, ?, ?, ?)")
          .run(doc, op.op_id, op.thread_id, op.expected_rev, payload);
        if (!result.changes) {
          const prior = this.db.prepare("SELECT payload FROM inbox WHERE doc=? AND op_id=?").get(doc, op.op_id);
          if (prior?.payload !== payload) throw new Rejected("op_id reused for different work", 409);
        }
        affected.add(op.thread_id);
      }
      return [...affected].flatMap(thread => this.#drain(doc, thread));
    });
  }

  #drain(doc: string, thread: string): Thread[] {
    let revision = this.db.prepare("SELECT revision FROM threads WHERE doc=? AND thread_id=?")
      .get(doc, thread)?.revision as number | undefined;
    if (revision === undefined) return [];
    const discardStale = this.db.prepare("UPDATE inbox SET pending=0 WHERE doc=? AND thread=? AND pending=1 AND expected_rev<?");
    const next = this.db.prepare("SELECT op_id, payload FROM inbox WHERE doc=? AND thread=? AND pending=1 AND expected_rev=? ORDER BY op_id LIMIT 1");
    const finish = this.db.prepare("UPDATE inbox SET pending=0 WHERE doc=? AND op_id=?");
    const snapshots: Thread[] = [];
    while (true) {
      discardStale.run(doc, thread, revision);
      const row = next.get(doc, thread, revision) as { op_id: string; payload: string } | undefined;
      if (!row) return snapshots;
      const op = JSON.parse(row.payload) as Op;
      finish.run(doc, row.op_id);
      if (op.kind === "edit") this.#patch(doc, thread, op);
      else if (!this.#addReply(doc, thread, revision + 1, op)) continue;
      revision++;
      snapshots.push(this.get(doc, thread));
    }
  }

  #mention(doc: string, thread: string, body: string, reply?: string) {
    const insert = this.db.prepare("INSERT OR IGNORE INTO outbox(key, doc, payload) VALUES (?, ?, ?)");
    for (const recipient of mentions(body)) {
      const key = JSON.stringify([doc, thread, reply ?? null, recipient]);
      const job: Mention = { key, doc_id: doc, thread_id: thread, recipient, reply_id: reply };
      insert.run(key, doc, JSON.stringify(job));
    }
  }

  pendingDocs(): string[] {
    return this.db.prepare("SELECT DISTINCT doc FROM outbox WHERE sent=0").all().map(row => row.doc as string);
  }

  nextMention(doc: string): Mention | undefined {
    const row = this.db.prepare("SELECT payload FROM outbox WHERE doc=? AND sent=0 ORDER BY seq LIMIT 1").get(doc);
    return row && JSON.parse(row.payload as string);
  }

  delivered(key: string) {
    this.db.prepare("UPDATE outbox SET sent=1 WHERE key=?").run(key);
  }
}
