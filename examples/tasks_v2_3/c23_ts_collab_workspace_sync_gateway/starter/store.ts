import { appendFileSync, existsSync, mkdirSync, readFileSync, readdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { requireMember } from "./acl.ts";
import { edit, edits, pull, revoke } from "./history.ts";
import { reject } from "./protocol.ts";
import type { Event, Header, Op } from "./protocol.ts";

export class Store {
  root: string;
  constructor(root: string) {
    this.root = root;
    mkdirSync(root, { recursive: true });
  }

  // Workspace maintenance reads <encodeURIComponent(doc)>.jsonl: a version-0
  // create record, then one JSON record per revision, each ending in LF.
  file(doc: string): string { return join(this.root, `${encodeURIComponent(doc)}.jsonl`); }

  docs(): string[] {
    return readdirSync(this.root).filter(f => f.endsWith(".jsonl")).map(f => decodeURIComponent(f.slice(0, -6)));
  }

  read(doc: string): [Header, ...Event[]] {
    if (!existsSync(this.file(doc))) reject("NOT_FOUND");
    return readFileSync(this.file(doc), "utf8").trimEnd().split("\n").map(line => JSON.parse(line)) as [Header, ...Event[]];
  }

  append(doc: string, event: Header | Event): void {
    appendFileSync(this.file(doc), JSON.stringify(event) + "\n");
  }

  create(doc: string, owner: string, editors: string[]) {
    if (existsSync(this.file(doc))) reject("EXISTS");
    this.append(doc, { version: 0, kind: "create", owner, editors: [...new Set(editors.filter(e => e !== owner))] });
    return { doc, version: 0 };
  }

  preflight(doc: string, actor: string) {
    const [header, ...events] = this.read(doc);
    requireMember(edits(header, events), actor);
  }

  pull(doc: string, actor: string, since: number) {
    const [header, ...events] = this.read(doc);
    return pull(doc, actor, since, header, events);
  }

  push(doc: string, actor: string, requestId: string, base: number, ops: Op[]) {
    const [header, ...events] = this.read(doc);
    return { doc, version: edit(actor, requestId, base, ops, header, events, event => this.append(doc, event)) };
  }

  revoke(doc: string, actor: string, member: string) {
    const [header, ...events] = this.read(doc);
    return { doc, version: revoke(actor, member, header, events, event => this.append(doc, event)) };
  }

  cursor(doc: string): number {
    const file = this.file(doc) + ".cursor";
    return existsSync(file) ? Number(readFileSync(file, "utf8")) : 0;
  }

  pending(doc: string): Event | undefined {
    const [, ...events] = this.read(doc);
    return events[this.cursor(doc)];
  }

  delivered(doc: string, version: number): void {
    writeFileSync(this.file(doc) + ".cursor", String(version));
  }
}
