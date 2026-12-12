import { randomUUID } from 'node:crypto';

export type Change = { version: number; status: 'draft' | 'submitted' };
export type DraftView = Change & { body: string };
export type Draft = DraftView & {
  tabs: { id: string; token: string }[];
  history: Change[];
};

export class DraftError extends Error {
  readonly code: string;

  constructor(code: string, message: string) {
    super(message);
    this.code = code;
  }
}

export function newDraft(): Draft {
  return { version: 0, status: 'draft', body: '', tabs: [], history: [] };
}

export function view(draft: Draft): DraftView {
  const { version, status, body } = draft;
  return { version, status, body };
}

export function openTab(draft: Draft, id: string): { token: string; created: boolean } {
  const existing = draft.tabs.find((tab) => tab.id === id);
  if (existing) return { token: existing.token, created: false };
  const token = randomUUID();
  draft.tabs.push({ id, token });
  return { token, created: true };
}

function requireEditable(draft: Draft, tab: string): void {
  if (!draft.tabs.some(({ id }) => id === tab)) {
    throw new DraftError('tab_not_open', 'Open this document with the tab before editing it.');
  }
  if (draft.status === 'submitted') {
    throw new DraftError('submitted', 'This document has already been submitted.');
  }
}

function advance(draft: Draft, status: Change['status']): Change {
  draft.version += 1;
  draft.status = status;
  const change = { version: draft.version, status };
  draft.history.push(change);
  return change;
}

export function autosave(draft: Draft, tab: string, body: string): Change {
  requireEditable(draft, tab);
  draft.body = body;
  return advance(draft, 'draft');
}

export function submit(draft: Draft, tab: string): Change {
  requireEditable(draft, tab);
  return advance(draft, 'submitted');
}
