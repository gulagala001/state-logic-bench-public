import {
  closeSync, existsSync, fsyncSync, mkdirSync, openSync, readFileSync, readdirSync,
  renameSync, truncateSync, unlinkSync, writeFileSync,
} from "node:fs";
import { randomUUID } from "node:crypto";
import { dirname, join, resolve } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { setTimeout as delay } from "node:timers/promises";
import { requireMember } from "./acl.ts";
import { edit, edits, pull, revoke } from "./history.ts";
import { reject } from "./protocol.ts";
import type { Event, Header, Op } from "./protocol.ts";

function syncFile(path: string): void {
  const fd = openSync(path, "r");
  try { fsyncSync(fd); } finally { closeSync(fd); }
}

export class Store {
  root: string;
  constructor(root: string) {
    this.root = resolve(root);
    const created = mkdirSync(this.root, { recursive: true });
    if (created) {
      for (let dir = this.root;; dir = dirname(dir)) {
        syncFile(dirname(dir));
        if (dir === created) break;
      }
    }
  }

  file(doc: string): string { return join(this.root, `${encodeURIComponent(doc)}.jsonl`); }

  docs(): string[] {
    return readdirSync(this.root).filter(f => f.endsWith(".jsonl")).map(f => decodeURIComponent(f.slice(0, -6)));
  }

  // This database is only a process-owned mutex: no rows or leases.
  // A stopped live writer retains ownership; SIGKILL releases the OS lock.
  private async withDoc<T>(doc: string, action: () => T): Promise<T> {
    const mutex = new DatabaseSync(this.file(doc) + ".guard", { timeout: 0 });
    try {
      for (;;) {
        try { mutex.exec("BEGIN IMMEDIATE"); break; }
        catch (err) {
          if (!(err instanceof Error) || ![5, 6].includes((Reflect.get(err, "errcode") ?? 0) & 255)) throw err;
          await delay(12 + Math.random() * 20);
        }
      }
      return action();
    } finally {
      mutex.close();
    }
  }

  private replace(path: string, data: string): void {
    const temp = join(this.root, ".tmp-" + randomUUID());
    try {
      writeFileSync(temp, data, { flag: "wx", flush: true, mode: 0o600 });
      renameSync(temp, path);
      syncFile(this.root);
    } finally {
      if (existsSync(temp)) unlinkSync(temp);
    }
  }

  private read(doc: string): [Header, ...Event[]] {
    const path = this.file(doc);
    if (!existsSync(path)) reject("NOT_FOUND");
    const bytes = readFileSync(path);
    const end = bytes.lastIndexOf(10) + 1;
    if (!end) throw new Error(`missing document header: ${doc}`);
    const [header, ...events] = bytes.subarray(0, end - 1).toString("utf8").split("\n").map(line => JSON.parse(line));
    if (header.kind !== "create" || header.version !== 0 || events.some((event, i) => event.version !== i + 1)) {
      throw new Error(`broken document history: ${doc}`);
    }
    if (end !== bytes.length) truncateSync(path, end);
    // A process might die after writing a full line but before flushing it.
    // Make the visible prefix durable before exposing it.
    syncFile(path);
    syncFile(this.root);
    return [header, ...events];
  }

  private append(doc: string, event: Event): void {
    writeFileSync(this.file(doc), JSON.stringify(event) + "\n", { flag: "a", flush: true });
  }

  create(doc: string, owner: string, editors: string[]) {
    return this.withDoc(doc, () => {
      if (existsSync(this.file(doc))) reject("EXISTS");
      const header: Header = { version: 0, kind: "create", owner, editors: [...new Set(editors.filter(e => e !== owner))] };
      this.replace(this.file(doc), JSON.stringify(header) + "\n");
      return { doc, version: 0 };
    });
  }

  preflight(doc: string, actor: string) {
    return this.withDoc(doc, () => {
      const [header, ...events] = this.read(doc);
      requireMember(edits(header, events), actor);
    });
  }

  pull(doc: string, actor: string, since: number) {
    return this.withDoc(doc, () => {
      const [header, ...events] = this.read(doc);
      return pull(doc, actor, since, header, events);
    });
  }

  push(doc: string, actor: string, requestId: string, base: number, ops: Op[]) {
    return this.withDoc(doc, () => {
      const [header, ...events] = this.read(doc);
      return { doc, version: edit(actor, requestId, base, ops, header, events, event => this.append(doc, event)) };
    });
  }

  revoke(doc: string, actor: string, member: string) {
    return this.withDoc(doc, () => {
      const [header, ...events] = this.read(doc);
      return { doc, version: revoke(actor, member, header, events, event => this.append(doc, event)) };
    });
  }

  cursor(doc: string): number {
    const file = this.file(doc) + ".cursor";
    try {
      const value = Number(readFileSync(file, "utf8"));
      if (!Number.isSafeInteger(value) || value < 0) throw new Error(`invalid audit receipt: ${doc}`);
      return value;
    } catch (err) {
      if (err instanceof Error && Reflect.get(err, "code") === "ENOENT") return 0;
      throw err;
    }
  }

  pending(doc: string): Promise<Event | undefined> {
    return this.withDoc(doc, () => {
      const [, ...events] = this.read(doc);
      return events[this.cursor(doc)];
    });
  }

  delivered(doc: string, version: number): Promise<void> {
    return this.withDoc(doc, () => {
      // Replies to older requests, including ones from a resumed worker,
      // cannot move the cursor backwards or over an undispatched revision.
      if (version === this.cursor(doc) + 1) this.replace(this.file(doc) + ".cursor", String(version));
    });
  }
}
