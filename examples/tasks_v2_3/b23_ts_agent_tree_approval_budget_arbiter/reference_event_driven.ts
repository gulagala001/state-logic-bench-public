import type { AgentArbiter, Event, Owner, Report, Work, World } from "./contract.ts";

const SILENCE_LEASE = 50;
const APPROVAL_LEASE = 70;

type Goal = {
  id: string;
  priority: number;
  root?: Job;
  deadline: Alarm;
  outstanding: number;
  incomplete: boolean;
  results: string[];
  handles: Set<string>;
};

type Job = {
  goal: Goal;
  parent?: Job;
  work: Work;
  order: number;
  state: "queued" | "live" | "finished" | "discarded";
  handle?: string;
  // Keep child IDs after completion or a cut: a replay is not a new obligation.
  children: Map<string, Job>;
  lastActivity: number;
  silence?: Alarm;
  requestIds: Set<string>;
  approvals: Map<string, Alarm>;
};

type AlarmTarget = { kind: "deadline"; goal: string } | { kind: "worker"; job: Job };
type Alarm = { due: number; index: number; target: AlarmTarget };

// Indexed timers: renewing a lease replaces its prior alarm rather than accumulating
// one timer per heartbeat. All timers use absolute times on the same virtual clock.
class Alarms {
  private heap: Alarm[] = [];

  set(alarm: Alarm, due: number): void {
    alarm.due = due;
    if (alarm.index < 0) {
      alarm.index = this.heap.length;
      this.heap.push(alarm);
    }
    this.fix(alarm.index);
  }

  remove(alarm: Alarm): void {
    const i = alarm.index;
    if (i < 0) return;
    const last = this.heap.pop()!;
    alarm.index = -1;
    if (i === this.heap.length) return;
    this.heap[i] = last;
    last.index = i;
    this.fix(i);
  }

  takeDue(now: number): Alarm | undefined {
    const alarm = this.heap[0];
    if (alarm === undefined || alarm.due > now) return;
    this.remove(alarm);
    return alarm;
  }

  private swap(i: number, j: number): void {
    const a = this.heap[i];
    const b = this.heap[j];
    this.heap[i] = b;
    b.index = i;
    this.heap[j] = a;
    a.index = j;
  }

  private fix(i: number): void {
    while (i > 0) {
      const parent = Math.floor((i - 1) / 2);
      if (this.heap[parent].due <= this.heap[i].due) break;
      this.swap(i, parent);
      i = parent;
    }
    for (;;) {
      const left = 2 * i + 1;
      if (left >= this.heap.length) break;
      const right = left + 1;
      const next = right < this.heap.length && this.heap[right].due < this.heap[left].due
        ? right : left;
      if (this.heap[i].due <= this.heap[next].due) break;
      this.swap(i, next);
      i = next;
    }
  }
}

type Effect =
  | { kind: "spawn"; job: Job; owner: Owner }
  | { kind: "stop"; worker: string }
  | { kind: "approval"; worker: string; request: string; allow: boolean }
  | { kind: "reply"; goal: string; report: Report };

type Cut = { job: Job; slots: number; ceiling: number; running: number };

export class Arbiter implements AgentArbiter {
  private readonly world: World;
  private now = 0;
  private order = 0;
  private spent = 0;
  private reserved = 0;
  private readonly goals = new Map<string, Goal>();
  private readonly seenGoals = new Set<string>();
  private readonly live = new Map<string, Job>();
  private readonly lineage = new Map<string, Job>();
  private readonly ready = new Set<Job>();
  private readonly changed = new Set<Goal>();
  private readonly alarms = new Alarms();
  private readonly inbox: Event[] = [];
  private processing = false;
  private admissionDirty = false;

  constructor(world: World) {
    this.world = world;
  }

  step(event: Event): void {
    // A synchronous World adapter may call back while an effect is being dispatched.
    // Do not process such an event until the current transition has committed.
    this.inbox.push(event);
    if (this.processing) return;
    this.processing = true;
    try {
      for (let i = 0; i < this.inbox.length; i++) {
        this.handle(this.inbox[i]);
        this.expire();
        if (this.admissionDirty) {
          this.admit();
          this.admissionDirty = false;
        }
        this.settle();
      }
    } finally {
      this.inbox.length = 0;
      this.processing = false;
    }
  }

  private handle(event: Event): void {
    switch (event.kind) {
      case "user_goal": {
        if (this.seenGoals.has(event.goal)) return;
        const goal: Goal = {
          id: event.goal, priority: event.priority,
          deadline: { due: event.deadline, index: -1, target: { kind: "deadline", goal: event.goal } },
          outstanding: 0, incomplete: false, results: [], handles: new Set(),
        };
        this.seenGoals.add(goal.id);
        this.goals.set(goal.id, goal);
        this.alarms.set(goal.deadline, event.deadline);
        goal.root = this.enqueue(goal, event.work);
        return;
      }
      case "user_steer": {
        const goal = this.goals.get(event.goal);
        if (goal === undefined) return;
        this.cutBranch(goal.root!);
        goal.results = [];
        goal.incomplete = false;
        goal.root = this.enqueue(goal, event.work);
        return;
      }
      case "user_cancel": {
        if ("goal" in event.target) {
          const goal = this.goals.get(event.target.goal);
          if (goal !== undefined) {
            this.cutBranch(goal.root!);
            this.reply(goal, "cancelled");
          }
        } else {
          const job = this.lineage.get(event.target.worker);
          if (job !== undefined) this.cutBranch(job);
        }
        return;
      }
      case "worker_progress": {
        const job = this.live.get(event.worker);
        if (job === undefined) return;
        if (event.child !== undefined) {
          if (job.children.has(event.child.id)) return;
          const child = this.enqueue(job.goal, event.child, job);
          job.children.set(child.work.id, child);
        }
        this.observe(job, event.at);
        return;
      }
      case "worker_request_approval": {
        const job = this.live.get(event.worker);
        if (job === undefined || job.requestIds.has(event.request)) return;
        job.requestIds.add(event.request);
        this.alarms.remove(job.silence!);
        const alarm: Alarm = { due: event.at + APPROVAL_LEASE, index: -1, target: { kind: "worker", job } };
        job.approvals.set(event.request, alarm);
        this.admissionDirty = true;
        this.alarms.set(alarm, alarm.due);
        this.observe(job, event.at);
        return;
      }
      case "approval_decision": {
        const job = this.live.get(event.worker);
        const alarm = job?.approvals.get(event.request);
        if (job === undefined || alarm === undefined) return;
        job.approvals.delete(event.request);
        this.alarms.remove(alarm);
        if (job.approvals.size === 0) {
          job.lastActivity = Math.max(job.lastActivity, this.now);
          this.alarms.set(job.silence!, job.lastActivity + SILENCE_LEASE);
        }
        this.dispatch({ kind: "approval", worker: event.worker, request: event.request, allow: event.allow });
        return;
      }
      case "worker_finished": {
        const job = this.live.get(event.worker);
        if (job === undefined) return;
        if (event.result === undefined || job.approvals.size > 0) job.goal.incomplete = true;
        else job.goal.results.push(event.result);
        this.retire(job);
        this.spent += event.spent;
        // Keep the node and any already reported child work, even though it no
        // longer owns a slot and cannot report any more children or approvals.
        return;
      }
      case "clock_tick":
        this.now = Math.max(this.now, event.now);
        return;
    }
  }

  private enqueue(goal: Goal, work: Work, parent?: Job): Job {
    const job: Job = {
      goal, parent, work: { id: work.id, budget: work.budget }, order: this.order++,
      state: "queued", children: new Map(), lastActivity: this.now,
      requestIds: new Set(), approvals: new Map(),
    };
    goal.outstanding++;
    this.ready.add(job);
    this.admissionDirty = true;
    return job;
  }

  private observe(job: Job, at: number): void {
    if (at <= job.lastActivity) return;
    job.lastActivity = at;
    if (job.approvals.size === 0) this.alarms.set(job.silence!, at + SILENCE_LEASE);
  }

  private expire(): void {
    for (let alarm = this.alarms.takeDue(this.now); alarm; alarm = this.alarms.takeDue(this.now)) {
      const target = alarm.target;
      if (target.kind === "deadline") {
        this.cutBranch(this.goals.get(target.goal)!.root!);
      } else {
        this.cutBranch(target.job);
      }
    }
  }

  private finishObligation(job: Job): void {
    job.goal.outstanding--;
    this.changed.add(job.goal);
  }

  private retire(job: Job): void {
    this.live.delete(job.handle!);
    this.admissionDirty = true;
    this.reserved -= job.work.budget;
    this.alarms.remove(job.silence!);
    for (const alarm of job.approvals.values()) this.alarms.remove(alarm);
    job.approvals.clear();
    job.requestIds.clear();
    job.state = "finished";
    this.finishObligation(job);
  }

  private branch(root: Job): Job[] {
    const nodes = [root];
    for (let i = 0; i < nodes.length; i++) {
      for (const child of nodes[i].children.values()) {
        if (child.state !== "discarded") nodes.push(child);
      }
    }
    return nodes;
  }

  private cutBranch(root: Job): void {
    if (root.state === "discarded") return;
    const nodes = this.branch(root);
    // Stop leaves before ancestors, traversing normal completions as well.
    for (let i = nodes.length - 1; i >= 0; i--) {
      const job = nodes[i];
      if (job.state === "queued") {
        this.ready.delete(job);
        this.finishObligation(job);
        job.goal.incomplete = true;
      } else if (job.state === "live") {
        const worker = job.handle!;
        this.retire(job);
        this.dispatch({ kind: "stop", worker });
        job.goal.incomplete = true;
      }
      if (job.handle !== undefined) {
        job.goal.handles.delete(job.handle);
        this.lineage.delete(job.handle);
      }
      job.state = "discarded";
      job.children.clear();
    }
  }

  private settle(): void {
    for (const goal of this.changed) {
      if (goal.outstanding === 0 && this.goals.has(goal.id)) {
        this.reply(goal, goal.incomplete ? "incomplete" : "completed");
      }
    }
    this.changed.clear();
  }

  private reply(goal: Goal, outcome: Report["outcome"]): void {
    this.goals.delete(goal.id);
    this.alarms.remove(goal.deadline);
    for (const handle of goal.handles) this.lineage.delete(handle);
    this.dispatch({ kind: "reply", goal: goal.id, report: { outcome, results: goal.results } });
  }

  private fits(job: Job): boolean {
    return this.live.size < this.world.slots &&
      job.work.budget <= this.world.credits - this.spent - this.reserved;
  }

  private impossible(job: Job): boolean {
    return !Number.isInteger(job.work.budget) || job.work.budget <= 0 ||
      this.world.slots <= 0 || job.work.budget > this.world.credits - this.spent;
  }

  private admit(): void {
    const queue = [...this.ready].sort((a, b) =>
      b.goal.priority - a.goal.priority || a.goal.deadline.due - b.goal.deadline.due || a.order - b.order,
    );
    for (const job of queue) {
      if (job.state !== "queued") continue; // an earlier cut may have dropped it
      if (!this.impossible(job) && !this.fits(job)) this.reclaim(job);
      if (this.impossible(job)) {
        this.cutBranch(job);
      } else if (this.fits(job)) {
        const owner: Owner = job.parent === undefined
          ? { goal: job.goal.id } : { worker: job.parent.handle! };
        this.dispatch({ kind: "spawn", job, owner });
      }
    }
    // Stops in the pass can increase spend after an earlier queued job was checked.
    for (const job of this.ready) if (this.impossible(job)) this.cutBranch(job);
  }

  private reclaim(waiter: Job): void {
    while (!this.fits(waiter)) {
      const creditGap = waiter.work.budget - (this.world.credits - this.spent - this.reserved);
      const slotGap = Math.max(0, this.live.size + 1 - this.world.slots);
      const eligible = [...this.live.values()].filter(job => job.goal.priority < waiter.goal.priority);
      const potential = eligible.reduce((sum, node) => sum + node.work.budget, 0);
      if (eligible.length === 0 || eligible.length < slotGap || potential < creditGap) return;
      const suspended = eligible.filter(job => job.approvals.size > 0);
      const cuts = (suspended.length > 0 ? suspended : eligible).map(job => {
        const cut: Cut = { job, slots: 0, ceiling: 0, running: 0 };
        for (const node of this.branch(job)) {
          if (node.state !== "live") continue;
          cut.slots++;
          cut.ceiling += node.work.budget;
          if (node.approvals.size === 0) cut.running++;
        }
        return cut;
      });
      const covers = (cut: Cut) => cut.slots >= slotGap && cut.ceiling >= creditGap;
      cuts.sort((a, b) => a.running - b.running || Number(covers(b)) - Number(covers(a)) ||
        (covers(a) && covers(b) ? a.slots - b.slots : b.ceiling - a.ceiling) ||
        a.job.goal.priority - b.job.goal.priority || a.job.order - b.job.order);
      this.cutBranch(cuts[0].job);
      // A reservation is only an upper bound on what stopping will free. Re-plan
      // after each cut with the actual spend returned by the physical adapter.
    }
  }

  private dispatch(effect: Effect): void {
    switch (effect.kind) {
      case "spawn": {
        const { job, owner } = effect;
        const handle = this.world.spawn(owner, job.work);
        job.handle = handle;
        job.state = "live";
        job.lastActivity = this.now;
        this.ready.delete(job);
        this.reserved += job.work.budget;
        this.live.set(handle, job);
        this.lineage.set(handle, job);
        job.goal.handles.add(handle);
        job.silence = { due: this.now + SILENCE_LEASE, index: -1, target: { kind: "worker", job } };
        this.alarms.set(job.silence, job.silence.due);
        return;
      }
      case "stop":
        this.spent += this.world.stop(effect.worker);
        return;
      case "approval":
        this.world.respond_approval(effect.worker, effect.request, effect.allow);
        return;
      case "reply":
        this.world.reply_user(effect.goal, effect.report);
        return;
    }
  }
}
