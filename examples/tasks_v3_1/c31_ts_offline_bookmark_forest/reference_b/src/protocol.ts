export type Edit = { id: string; after: string[]; item: string } & (
  | { kind: 'add'; title: string; parent: string; url?: string }
  | { kind: 'rename'; title: string }
  | { kind: 'move'; parent: string }
  | { kind: 'trash' | 'restore' }
);
export type Bookmark = {
  item: string; parent: string; title: string; url?: string; trashed: boolean;
};

export interface Library {
  // A packet with a conflicting edit ID must be refused, not partly accepted.
  receive(edits: Edit[]): boolean;
  edits(): Edit[];
  items(): Bookmark[];
}
