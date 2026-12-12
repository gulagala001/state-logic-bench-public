import { reject } from "./protocol.ts";
import type { Header } from "./protocol.ts";

export function members(header: Header): Set<string> {
  return new Set([header.owner, ...header.editors]);
}

export function requireMember(current: Set<string>, actor: string): void {
  if (!current.has(actor)) reject("FORBIDDEN");
}

export function requireOwner(owner: string, actor: string, member: string): void {
  if (owner !== actor || actor === member) reject("FORBIDDEN");
}
