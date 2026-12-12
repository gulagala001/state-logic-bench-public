import type { Bookmark, Edit, Library } from './protocol.ts';

// Single-device prototype. Assumes everything is delivered once, in order.
export function openLibrary(_dir: string): Library {
  const history: Edit[] = [];
  const items = new Map<string, Bookmark>();
  return {
    edits: () => history,
    items: () => [...items.values()],
    receive(edits) {
      for (const edit of edits) {
        history.push(edit);
        const current = items.get(edit.item);
        if (edit.kind === 'add') {
          const { item, title, parent, url } = edit;
          items.set(item, { item, title, parent, url, trashed: false });
        } else if (current) {
          if (edit.kind === 'rename') current.title = edit.title;
          else if (edit.kind === 'move') current.parent = edit.parent;
          else current.trashed = edit.kind === 'trash';
        }
      }
      return true;
    },
  };
}
