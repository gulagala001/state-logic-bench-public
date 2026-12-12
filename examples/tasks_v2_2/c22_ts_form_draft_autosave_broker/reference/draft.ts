import { randomUUID } from 'node:crypto';

export type Status = 'draft' | 'submitted';
export type Receipt = { version: number; status: Status };
export type Draft = Receipt & { body: string };
type Revision = { kind: 'save'; id: string; body: string } | { kind: 'submit'; id: string };
export type Record = { tabs: { id: string; token: string }[]; revisions: Revision[] };

export class DraftError extends Error {
  readonly code: string;
  readonly version?: number;

  constructor(code: string, message = code, version?: number) {
    super(message);
    this.code = code;
    this.version = version;
  }
}

export function openTab(record: Record, id: string): { view: Draft & { token: string }; changed: boolean } {
  let tab = record.tabs.find(tab => tab.id === id);
  const changed = tab === undefined;
  if (!tab) {
    tab = { id, token: randomUUID() };
    record.tabs.push(tab);
  }
  return { view: { ...readDraft(record), token: tab.token }, changed };
}

export function readDraft(record: Record): Draft {
  const body = record.revisions.findLast(revision => revision.kind === 'save')?.body ?? '';
  return { ...receipt(record, record.revisions.length), body };
}

export function history(record: Record): Receipt[] {
  return record.revisions.map((_, i) => receipt(record, i + 1));
}

function receipt(record: Record, version: number): Receipt {
  return { version, status: record.revisions[version - 1]?.kind === 'submit' ? 'submitted' : 'draft' };
}

function requireTab(record: Record, tab: string): void {
  if (!record.tabs.some(session => session.id === tab)) {
    throw new DraftError('unknown_tab', 'open this document in the tab before making changes');
  }
}

function requireVersion(draft: Receipt, base: number): void {
  if (draft.version !== base) {
    throw new DraftError('version_conflict', `draft is now at version ${draft.version}`, draft.version);
  }
}

type Attempt = { result: Receipt; changed: boolean };

export function autosave(record: Record, tab: string, base: number, id: string, body: string): Attempt {
  requireTab(record, tab);
  const index = record.revisions.findIndex(revision => revision.kind === 'save' && revision.id === id);
  if (index !== -1) {
    const old = record.revisions[index];
    if (old.kind !== 'save' || old.body !== body) {
      throw new DraftError('save_id_conflict', 'that save ID already has different contents');
    }
    return { result: receipt(record, index + 1), changed: false };
  }
  const draft = receipt(record, record.revisions.length);
  if (draft.status === 'submitted') throw new DraftError('submitted');
  requireVersion(draft, base);
  record.revisions.push({ kind: 'save', id, body });
  return { result: receipt(record, draft.version + 1), changed: true };
}

export function submit(record: Record, tab: string, base: number, id: string): Attempt {
  requireTab(record, tab);
  const index = record.revisions.findIndex(revision => revision.kind === 'submit' && revision.id === id);
  if (index !== -1) return { result: receipt(record, index + 1), changed: false };
  const draft = receipt(record, record.revisions.length);
  if (draft.status !== 'draft') throw new DraftError('submitted');
  requireVersion(draft, base);
  record.revisions.push({ kind: 'submit', id });
  return { result: receipt(record, draft.version + 1), changed: true };
}
