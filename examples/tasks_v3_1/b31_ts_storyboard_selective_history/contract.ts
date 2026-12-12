// One artist per tablet. The frame IDs are fixed for the session.
// The UI only offers drops outside the moving frame's current subtree.
export type Gesture =
  | { drop: string; into: string | null }
  | { drag: string[]; dx: number; dy: number }
  | { history: string; enabled: boolean }; // ID of a known drag or drop

// Local IDs are globally unique, opaque, with no time or sort semantics.
// Each artist has one local action stream. After reopening, all their earlier
// records and their dependencies arrive before any new local input.
// The store persists one JSON packet per local action, including history choices.
// It can feed these back in any order, including to a fresh instance on reopen.
// A visible record means any fully received action, even one with no current
// effect (e.g. an undone drop or a refused history choice).
// Only delivery of a record itself counts as receipt of its ID.
export type Input =
  | { id: string; local: Gesture }
  | { id: string; author: string; packet: unknown };

export type Scene = Record<string, { parent: string | null; x: number; y: number }>;
export interface Tablet {
  // Synchronous. Return the whole rendered scene, plus a packet for local input.
  step(input: Input): { scene: Scene; packet?: unknown };
}
