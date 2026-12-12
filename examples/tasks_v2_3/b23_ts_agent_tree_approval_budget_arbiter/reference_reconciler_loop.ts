import type { AgentArbiter, Event, Owner, Report, Work, World } from "./contract.ts";

// The approval lease is independent of the execution lease. Pressure can
// shorten the latter, but only for competing work of strictly lower priority.
const RUN_LEASE = 52;
const APPROVAL_LEASE = 68;
const PRESSURE_SILENCE = 28;

interface Demand {
  work: Work;
  parent: Demand | null;
  sequence: number;
  excluded: boolean;
  children: Map<string, Demand>;
}

interface Revision {
  root: Demand;
  handles: Set<string>;
}

interface Goal {
  id: string;
  priority: number;
  deadline: number;
  cancelled: boolean;
  revision: Revision;
}

interface Approval {
  at: number;
  decision?: boolean;
}

interface Live {
  kind: "live";
  handle: string;
  demand: Demand;
  lastActivity: number;
  awaiting: Map<string, Approval>;
  seenRequests: Set<string>;
}

type Observation = Live | { kind: "ended"; handle: string; result: string | undefined };

type Admission = { goal: Goal; demand: Demand; owner: Owner };

interface ReclaimBranch {
  root: Demand;
  priority: number;
  waiting: boolean;
  above: ReclaimBranch | undefined;
  slots: number;
  credits: number;
  healthy: number;
}

interface Snapshot {
  wanted: Set<string>;
  expired: Demand[];
  queue: Admission[];
  branches: ReclaimBranch[];
  responses: { run: Live; request: string; allow: boolean }[];
  joined: { goal: Goal; report: Report }[];
  freeSlots: number;
  freeCredits: number;
}

export class Arbiter implements AgentArbiter {
  private readonly world: World;
  private now = 0;
  private spent = 0;
  private sequence = 0;
  private readonly goals = new Map<string, Goal>();
  private readonly goalIds = new Set<string>();
  private readonly bindings = new Map<string, Demand>();
  private readonly observed = new WeakMap<Demand, Observation>();
  private readonly live = new Map<string, Live>();

  constructor(world: World) {
    this.world = world;
  }

  step(event: Event): void {
    this.observe(event);
    this.reconcile();
  }

  private demand(work: Work, parent: Demand | null): Demand {
    return {
      work: { id: work.id, budget: work.budget }, parent,
      sequence: this.sequence++, excluded: false, children: new Map(),
    };
  }

  private revision(work: Work): Revision {
    return { root: this.demand(work, null), handles: new Set() };
  }

  private forget(revision: Revision): void {
    for (const handle of revision.handles) this.bindings.delete(handle);
    revision.handles.clear();
  }

  // Inputs only change intent or observations. Host effects are produced by
  // the reconciliation loop, never by a worker/user event's handler.
  private observe(event: Event): void {
    switch (event.kind) {
      case "clock_tick":
        this.now = Math.max(this.now, event.now);
        break;
      case "user_goal":
        if (!this.goalIds.has(event.goal)) {
          this.goalIds.add(event.goal);
          this.goals.set(event.goal, {
            id: event.goal, priority: event.priority, deadline: event.deadline,
            cancelled: false, revision: this.revision(event.work),
          });
        }
        break;
      case "user_steer": {
        const goal = this.goals.get(event.goal);
        if (goal && !goal.cancelled) {
          this.forget(goal.revision);
          goal.revision = this.revision(event.work);
        }
        break;
      }
      case "user_cancel": {
        if ("goal" in event.target) {
          const goal = this.goals.get(event.target.goal);
          if (goal) goal.cancelled = true;
        } else {
          const node = this.bindings.get(event.target.worker);
          if (node) node.excluded = true;
        }
        break;
      }
      case "worker_progress": {
        const run = this.live.get(event.worker);
        if (!run) break;
        run.lastActivity = Math.max(run.lastActivity, event.at);
        const child = event.child;
        const parent = run.demand;
        if (child && !parent.children.has(child.id)) {
          parent.children.set(child.id, this.demand(child, parent));
        }
        break;
      }
      case "worker_request_approval": {
        const run = this.live.get(event.worker);
        if (run && !run.seenRequests.has(event.request)) {
          run.seenRequests.add(event.request);
          run.lastActivity = Math.max(run.lastActivity, event.at);
          run.awaiting.set(event.request, { at: event.at });
        }
        break;
      }
      case "approval_decision": {
        const request = this.live.get(event.worker)?.awaiting.get(event.request);
        if (request && request.decision === undefined) request.decision = event.allow;
        break;
      }
      case "worker_finished": {
        const run = this.live.get(event.worker);
        if (run) {
          this.recordEnd(run, event.spent, run.awaiting.size === 0 ? event.result : undefined);
        }
        break;
      }
    }
  }

  private recordEnd(run: Live, spent: number, result?: string): void {
    this.live.delete(run.handle);
    this.observed.set(run.demand, { kind: "ended", handle: run.handle, result });
    this.spent += spent;
  }

  private expired(run: Live): boolean {
    if (run.awaiting.size === 0) return this.now - run.lastActivity >= RUN_LEASE;
    for (const approval of run.awaiting.values()) {
      if (this.now - approval.at >= APPROVAL_LEASE) return true;
    }
    return false;
  }

  private snapshot(): Snapshot {
    let reserved = 0;
    for (const run of this.live.values()) reserved += run.demand.work.budget;
    const view: Snapshot = {
      wanted: new Set(), expired: [], queue: [], branches: [], responses: [], joined: [],
      freeSlots: this.world.slots - this.live.size,
      freeCredits: this.world.credits - this.spent - reserved,
    };
    for (const goal of this.goals.values()) {
      const closing = goal.cancelled || this.now >= goal.deadline;
      let incomplete = closing;
      let outstanding = false;
      const results: string[] = [];
      const walk: { node: Demand; excluded: boolean; branch: ReclaimBranch | undefined }[] = [
        { node: goal.revision.root, excluded: closing, branch: undefined },
      ];
      while (walk.length > 0) {
        const frame = walk.pop()!;
        const { node } = frame;
        const observed = this.observed.get(node);
        let excluded = frame.excluded || node.excluded;
        let branch = frame.branch;
        if (!excluded && observed?.kind === "live" && this.expired(observed)) {
          excluded = true;
          view.expired.push(node);
        }
        if (excluded) incomplete = true;

        // Prior trustworthy completions survive a local cut; the cut drops
        // unrealized work and live executions, not already accepted outputs.
        if (observed?.kind === "ended") {
          if (observed.result === undefined) incomplete = true;
          else results.push(observed.result);
        } else if (!excluded) {
          outstanding = true;
          if (!observed) {
            const owner: Owner = node.parent
              ? { worker: this.observed.get(node.parent)!.handle }
              : { goal: goal.id };
            view.queue.push({ goal, demand: node, owner });
          } else {
            view.wanted.add(observed.handle);
            const waiting = observed.awaiting.size > 0;
            const suspended = waiting || this.now - observed.lastActivity >= PRESSURE_SILENCE;
            if (suspended) {
              branch = {
                root: node, priority: goal.priority, waiting, above: branch,
                slots: 0, credits: 0, healthy: 0,
              };
              view.branches.push(branch);
            }
            if (branch) {
              branch.slots++;
              branch.credits += node.work.budget;
              if (!suspended) branch.healthy++;
            }
            for (const [request, approval] of observed.awaiting) {
              if (approval.decision !== undefined) {
                view.responses.push({ run: observed, request, allow: approval.decision });
              }
            }
          }
        }
        for (const child of node.children.values()) walk.push({ node: child, excluded, branch });
      }
      if (!outstanding) {
        const outcome = goal.cancelled ? "cancelled" : incomplete ? "incomplete" : "completed";
        view.joined.push({ goal, report: { outcome, results: goal.cancelled ? [] : results } });
      }
    }
    // Nested suspended branches contribute to the cost of cutting an ancestor.
    for (let i = view.branches.length - 1; i >= 0; i--) {
      const branch = view.branches[i];
      if (!branch.above) continue;
      branch.above.slots += branch.slots;
      branch.above.credits += branch.credits;
      branch.above.healthy += branch.healthy;
    }
    view.queue.sort((a, b) => b.goal.priority - a.goal.priority ||
      a.goal.deadline - b.goal.deadline || a.demand.sequence - b.demand.sequence);
    return view;
  }

  private reclaim(view: Snapshot, next: Admission): Demand | undefined {
    const candidates = view.branches.filter(b => b.priority < next.goal.priority);
    if (candidates.length === 0) return;
    const slots = Math.max(0, 1 - view.freeSlots);
    const credits = Math.max(0, next.demand.work.budget - view.freeCredits);
    const sufficient = (limit: number): boolean => {
      let availableSlots = 0;
      let availableCredits = 0;
      for (const branch of candidates) {
        // Count the union, without crediting nested victims twice.
        if (branch.healthy > limit || (branch.above && branch.above.healthy <= limit)) continue;
        availableSlots += branch.slots;
        availableCredits += branch.credits;
      }
      return availableSlots >= slots && availableCredits >= credits;
    };
    if (!sufficient(Infinity)) return;

    // Find a feasible collateral bound (zero first, when possible). Reservation
    // is only an upper bound on recovery; the next pass uses actual stop spend.
    let lo = 0;
    let hi = this.live.size;
    while (lo < hi) {
      const mid = Math.floor((lo + hi) / 2);
      if (sufficient(mid)) hi = mid;
      else lo = mid + 1;
    }
    const fits = (b: ReclaimBranch) => b.slots >= slots && b.credits >= credits;
    const eligible = candidates.filter(b => b.healthy <= lo);
    eligible.sort((a, b) => Number(fits(b)) - Number(fits(a)) ||
      (fits(a) && fits(b)
        ? a.healthy - b.healthy || a.slots - b.slots
        : b.credits - a.credits) ||
      Number(b.waiting) - Number(a.waiting) || a.priority - b.priority ||
      a.root.sequence - b.root.sequence);
    return eligible[0]?.root;
  }

  private reconcile(): void {
    for (;;) {
      const view = this.snapshot();
      for (const node of view.expired) node.excluded = true;

      // A parent necessarily spawns before its descendants. Stop physical
      // surplus deepest-first, even across already-finished intermediates.
      const surplus = [...this.live.values()].filter(run => !view.wanted.has(run.handle)).reverse();
      if (surplus.length > 0) {
        for (const run of surplus) this.recordEnd(run, this.world.stop(run.handle));
        continue;
      }
      for (const { run, request, allow } of view.responses) {
        run.awaiting.delete(request);
        run.lastActivity = Math.max(run.lastActivity, this.now);
        this.world.respond_approval(run.handle, request, allow);
      }
      if (view.responses.length > 0) continue;

      for (const { goal, report } of view.joined) {
        this.goals.delete(goal.id);
        this.forget(goal.revision);
        this.world.reply_user(goal.id, report);
      }

      let changed = false;
      for (const next of view.queue) {
        const { demand, owner } = next;
        if (this.world.slots === 0 || demand.work.budget > this.world.credits - this.spent) {
          demand.excluded = true;
        } else if (view.freeSlots > 0 && demand.work.budget <= view.freeCredits) {
          const handle = this.world.spawn(owner, demand.work);
          const run: Live = {
            kind: "live", handle, demand, lastActivity: this.now,
            awaiting: new Map(), seenRequests: new Set(),
          };
          next.goal.revision.handles.add(handle);
          this.bindings.set(handle, demand);
          this.observed.set(demand, run);
          this.live.set(handle, run);
        } else {
          const victim = this.reclaim(view, next);
          if (!victim) continue;
          victim.excluded = true;
        }
        changed = true;
        break;
      }
      if (!changed) return;
    }
  }
}
