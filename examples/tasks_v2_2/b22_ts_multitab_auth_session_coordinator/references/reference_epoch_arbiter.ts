import type { AuthCoordinator, Event, Status, Tokens, World } from "./contract.ts";

type Dispatch = { kind: "dispatch"; family: number; revision: number; deadline: number; tab: string };
type Entry = Dispatch | { kind: "login" | "signout" | "reject" | "rotate" }
  | { kind: "returned"; ticket: string };
// Only metadata goes in the journal; replaced credentials are not kept in history.
type Durable = { journal: Entry[]; tokens: Tokens | null };
type Attempt = Dispatch & { ticket: string; returned: boolean };
type Epoch = {
  family: number; revision: number; signedIn: boolean; rejected: boolean; latest: Attempt | null;
};
type Image = {
  epoch: Epoch | null; reservation: Attempt | null; attempts: Map<string, Attempt>;
};
type Pending = { family: number | null; access?: string };

function reduce(image: Image, entry: Entry, seq: number): void {
  switch (entry.kind) {
    case "login":
    case "rotate":
      image.epoch = {
        family: entry.kind === "login" ? seq : image.epoch!.family,
        revision: seq, signedIn: true, rejected: false, latest: null,
      };
      break;
    case "signout":
      image.epoch!.signedIn = false;
      break;
    case "reject":
      image.epoch!.rejected = true;
      break;
    case "dispatch": {
      const attempt = { ...entry, ticket: `attempt:${seq}`, returned: false };
      image.attempts.set(attempt.ticket, attempt);
      image.epoch!.latest = image.reservation = attempt;
      break;
    }
    case "returned": {
      const attempt = image.attempts.get(entry.ticket)!;
      attempt.returned = true;
      // A late callback must not release the slot of a newer attempt.
      if (image.reservation === attempt) image.reservation = null;
      break;
    }
  }
}

export class Coordinator implements AuthCoordinator {
  private readonly world: World;
  private readonly seen = new Set<string>();
  private readonly pending = new Map<string, Pending>();
  private online = true;
  private hintPending = false;
  private view: Status;

  constructor(world: World) {
    this.world = world;
    this.view = (world.read() as Durable | null)?.tokens ? "signed_in" : "signed_out";
    world.publish(this.view);
  }

  step(event: Event): void {
    if (this.seen.has(event.eid)) return;
    this.seen.add(event.eid);

    const world = this.world;
    const data: Durable = (world.read() as Durable | null) ?? { journal: [], tokens: null };
    const image: Image = { epoch: null, reservation: null, attempts: new Map() };
    data.journal.forEach((entry, i) => reduce(image, entry, i + 1));
    let changed = false;
    const append = (entry: Entry) => {
      reduce(image, entry, data.journal.push(entry));
      changed = true;
    };
    const install = (kind: "login" | "rotate" | "signout", tokens: Tokens | null) => {
      append({ kind });
      data.tokens = tokens;
      this.hintPending = true;
    };
    const prior = image.epoch;
    let ok: string | undefined;
    switch (event.kind) {
      case "login":
        install("login", event.tokens);
        break;
      case "logout":
        if (prior?.signedIn) install("signout", null);
        break;
      case "link":
        this.online = event.online;
        break;
      case "request":
        this.pending.set(event.id, { family: prior?.signedIn ? prior.family : null });
        break;
      case "reply": {
        const req = this.pending.get(event.id);
        if (!prior?.signedIn || req?.family !== prior.family || req.access !== event.access) break;
        if (event.status === 200) {
          this.pending.delete(event.id);
          ok = event.id;
        } else {
          delete req.access;
          // A 401 on an already replaced access only requeues this request.
          if (!prior.rejected && data.tokens!.access === event.access) append({ kind: "reject" });
        }
        break;
      }
      case "refreshed": {
        const attempt = image.attempts.get(event.ticket);
        if (!attempt || attempt.tab !== world.self || attempt.returned) break;
        append({ kind: "returned", ticket: attempt.ticket });
        // Transport retirement is separate from authority to modify the live family.
        if (!prior?.signedIn || prior.family !== attempt.family) break;
        if (event.result === "revoked") {
          install("signout", null);
        } else if (event.result !== "retry" && prior.latest === attempt) {
          install("rotate", event.result);
        }
        break;
      }
      // Packet contents never carry authority; every new event reads durable state.
      case "packet":
      case "clock":
        break;
    }

    const epoch = image.epoch;
    const tokens = data.tokens;
    const family = epoch?.signedIn ? epoch.family : null;
    const usable = tokens !== null && tokens.expiresAt > world.now && !epoch!.rejected;
    const slot = image.reservation;
    let launch: Attempt | null = null;
    if (this.online && epoch?.signedIn && !usable && (!slot || world.now >= slot.deadline)) {
      const waiting = [...this.pending.values()].some(p => p.family === family && p.access === undefined);
      if (waiting || epoch.rejected || epoch.latest) {
        // A revision names the operation across timeouts, callbacks, and tabs.
        append({ kind: "dispatch", family: epoch.family, revision: epoch.revision,
          deadline: world.now + world.timeoutMs, tab: world.self });
        launch = epoch.latest;
      }
    }

    if (changed) world.write(data);
    if (this.online && this.hintPending) {
      this.hintPending = false;
      world.broadcast(null);
    }
    const status = family === null ? "signed_out" : "signed_in";
    if (this.view !== status) {
      this.view = status;
      world.publish(status);
    }
    if (ok !== undefined) world.finish(ok, "ok");
    for (const [id, req] of this.pending) {
      if (family === null || req.family !== family) {
        this.pending.delete(id);
        world.finish(id, "signed_out");
      } else if (this.online && usable && req.access === undefined) {
        req.access = tokens.access;
        world.api(id, req.access);
      }
    }
    if (launch) world.refresh(launch.ticket, `operation:${launch.revision}`, tokens!.refresh);
  }
}
