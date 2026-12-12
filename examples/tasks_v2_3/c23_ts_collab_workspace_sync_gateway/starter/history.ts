import { members, requireMember, requireOwner } from "./acl.ts";
import { reject } from "./protocol.ts";
import type { Edit, Event, Header, Op, Removal } from "./protocol.ts";

export function edits(header: Header, events: Event[]): Set<string> {
  const current = members(header);
  for (const event of events) if (event.kind === "revoke") current.delete(event.member);
  return current;
}

export function pull(doc: string, actor: string, since: number, header: Header, events: Event[]) {
  requireMember(edits(header, events), actor);
  if (since > events.length) reject("CONFLICT");
  return { doc, version: events.length, changes: events.slice(since) };
}

export function edit(actor: string, requestId: string, base: number, ops: Op[],
                     header: Header, events: Event[], append: (event: Event) => void): number {
  requireMember(edits(header, events), actor);
  if (base !== events.length) reject("CONFLICT");
  const previous = events.find((e): e is Edit => e.kind === "edit" && e.actor === actor && e.requestId === requestId);
  if (previous) {
    if (base !== previous.base || JSON.stringify(ops) !== JSON.stringify(previous.ops)) reject("REQUEST_ID_REUSED");
    return previous.version;
  }
  if (base !== events.length) reject("CONFLICT");
  const event: Edit = { version: events.length + 1, kind: "edit", actor, requestId, base, ops };
  append(event);
  return event.version;
}

export function revoke(actor: string, member: string, header: Header, events: Event[],
                       append: (event: Event) => void): number {
  requireOwner(header.owner, actor, member);
  if (!header.editors.includes(member)) reject("NOT_FOUND");
  const previous = events.find((e): e is Removal => e.kind === "revoke" && e.member === member);
  if (previous) return previous.version;
  const event: Removal = { version: events.length + 1, kind: "revoke", actor, member };
  append(event);
  return event.version;
}
