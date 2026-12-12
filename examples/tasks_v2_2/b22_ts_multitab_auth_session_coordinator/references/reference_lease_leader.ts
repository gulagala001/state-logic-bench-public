import type { AuthCoordinator, Event, Status, Tokens, World } from "./contract.ts";

type Recovery = { operation: string; latestTicket: string | null };
type Family = { id: number; tokens: Tokens; recovery: Recovery | null };
type Claim = { owner: string; ticket: string; until: number };
type Snapshot = { serial: number; family: Family | null; claim: Claim | null };
type Request = { family: number; sent: string | null };

export class Coordinator implements AuthCoordinator {
  private readonly world: World;
  private readonly seen = new Set<string>();
  private readonly pending = new Map<string, Request>();
  // A timed-out ticket can still report revocation for its family.
  private readonly issued = new Map<string, number>();
  private online = true;
  private pendingNotice = false;
  private status: Status | undefined;

  constructor(world: World) {
    this.world = world;
    this.publish(this.read().family);
  }

  private read(): Snapshot {
    return (this.world.read() as Snapshot | null) ?? { serial: 0, family: null, claim: null };
  }

  private publish(family: Family | null): void {
    const status = family === null ? "signed_out" : "signed_in";
    if (status !== this.status) {
      this.status = status;
      this.world.publish(status);
    }
  }

  private claim(state: Snapshot): [string, string, string] | null {
    const family = state.family;
    if (!this.online || !family?.recovery) return null;
    // The physical slot survives family changes. Only its callback or deadline frees it.
    if (state.claim && this.world.now < state.claim.until) return null;

    const ticket = `ticket-${++state.serial}`;
    state.claim = { owner: this.world.self, ticket, until: this.world.now + this.world.timeoutMs };
    family.recovery.latestTicket = ticket;
    this.issued.set(ticket, family.id);
    return [ticket, family.recovery.operation, family.tokens.refresh];
  }

  step(event: Event): void {
    if (this.seen.has(event.eid)) return;
    this.seen.add(event.eid);

    // Each step is serialized across tabs; even network replies use the latest snapshot.
    const state = this.read();
    let dirty = false;
    let notice = false;
    const done: [string, "ok" | "signed_out"][] = [];
    const block = (family: Family): void => {
      if (family.recovery !== null) return;
      family.recovery = { operation: `refresh-${++state.serial}`, latestTicket: null };
      dirty = true;
    };

    switch (event.kind) {
      case "login":
        state.family = { id: ++state.serial, tokens: { ...event.tokens }, recovery: null };
        dirty = notice = true;
        break;
      case "logout":
        if (state.family !== null) {
          state.family = null;
          dirty = notice = true;
        }
        break;
      case "link":
        this.online = event.online;
        break;
      case "request":
        if (state.family) this.pending.set(event.id, { family: state.family.id, sent: null });
        else done.push([event.id, "signed_out"]);
        break;
      case "reply": {
        const request = this.pending.get(event.id);
        const family = state.family;
        if (!request || !family || request.family !== family.id || request.sent !== event.access) break;
        if (event.status === 200) {
          this.pending.delete(event.id);
          done.push([event.id, "ok"]);
        } else {
          request.sent = null;
          // An old 401 queues only its request; it cannot invalidate a newer access token.
          if (family.tokens.access === event.access) block(family);
        }
        break;
      }
      case "refreshed": {
        const familyId = this.issued.get(event.ticket);
        if (familyId === undefined) break;
        this.issued.delete(event.ticket);
        if (state.claim?.ticket === event.ticket && state.claim.owner === this.world.self) {
          state.claim = null;
          dirty = true;
        }
        const family = state.family;
        if (!family || family.id !== familyId) break;
        if (event.result === "revoked") {
          state.family = null;
          dirty = notice = true;
        } else if (event.result !== "retry" && family.recovery?.latestTicket === event.ticket) {
          family.tokens = { ...event.result };
          family.recovery = null;
          dirty = notice = true;
        }
        // Retry (including ambiguous commit) leaves the operation and credential unchanged.
        break;
      }
      case "packet": // Packet data is only a hint, never a session update.
      case "clock":
        break;
    }

    const family = state.family;
    let queued = false;
    for (const [id, request] of this.pending) {
      if (request.family !== family?.id) {
        this.pending.delete(id);
        done.push([id, "signed_out"]);
      } else if (request.sent === null) {
        queued = true;
      }
    }
    if (family && queued && family.tokens.expiresAt <= this.world.now) block(family);

    const refresh = this.claim(state);
    if (dirty || refresh) this.world.write(state);
    // An offline receipt can change durable state; defer its hint to reconnect.
    this.pendingNotice ||= notice;
    if (this.online && this.pendingNotice) {
      this.pendingNotice = false;
      this.world.broadcast(null);
    }
    this.publish(family);
    for (const result of done) this.world.finish(...result);
    if (refresh) this.world.refresh(...refresh);

    if (this.online && family?.recovery === null && this.world.now < family.tokens.expiresAt) {
      for (const [id, request] of this.pending) {
        if (request.sent !== null) continue;
        request.sent = family.tokens.access;
        this.world.api(id, request.sent);
      }
    }
  }
}
