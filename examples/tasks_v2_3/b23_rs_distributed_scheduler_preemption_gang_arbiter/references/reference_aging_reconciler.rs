//! Reconciliation over attempts; rebuild capacity and recompute ranks every event.
//! Instead of a sticky node window, admit backfill only if it does not lower
//! the aged leader's prospective capacity deficit after current drains.
pub mod contract;

use contract::*;
use std::cmp::Reverse;
use std::collections::{BTreeMap, BTreeSet};

const HEALTH: u64 = 13;
const GRACE: u64 = 8;
const AGING: u64 = 11;

#[derive(Clone, Copy)]
struct NodeView {
    key: Machine,
    total: Resources,
    pulse: u64,
}
struct JobView {
    width: usize,
    need: Resources,
    priority: i32,
    since: u64,
    serial: u64,
    phase: Phase,
}
enum Phase {
    Pending,
    Running(AttemptView),
    Succeeded,
}
struct AttemptView {
    id: Attempt,
    crew: Vec<Machine>,
    completed: BTreeSet<Machine>,
    released: BTreeSet<Machine>,
    draining: Option<(u64, Job)>,
}
type Stock = BTreeMap<Machine, Resources>;
#[derive(Default)]
pub struct Scheduler {
    now: u64,
    nodes: BTreeMap<Node, NodeView>,
    jobs: BTreeMap<Job, JobView>,
    sequence: u64,
}

fn fits(have: Resources, want: Resources) -> bool {
    have.cpu >= want.cpu && have.gpu >= want.gpu
}
fn deduct(stock: &mut Stock, key: Machine, need: Resources) {
    if let Some(cap) = stock.get_mut(&key) {
        cap.cpu = cap.cpu.saturating_sub(need.cpu);
        cap.gpu = cap.gpu.saturating_sub(need.gpu);
    }
}

impl Scheduler {
    fn fleet(&self) -> Stock {
        self.nodes
            .values()
            .filter(|node| self.now - node.pulse < HEALTH)
            .map(|node| (node.key, node.total))
            .collect()
    }
    fn stock(&self, fleet: &Stock, omit: &BTreeSet<Job>) -> Stock {
        let mut stock = fleet.clone();
        for (&job, v) in &self.jobs {
            if omit.contains(&job) {
                continue;
            }
            if let Phase::Running(r) = &v.phase {
                for &m in &r.crew {
                    if !r.released.contains(&m) {
                        deduct(&mut stock, m, v.need);
                    }
                }
            }
        }
        stock
    }
    fn crew(stock: &Stock, req: &JobView) -> Vec<Machine> {
        stock
            .iter()
            .filter(|(_, cap)| fits(**cap, req.need))
            .map(|(&m, _)| m)
            .take(req.width)
            .collect()
    }
    fn deficit(projected: &Stock, fleet: &Stock, head: &JobView) -> u64 {
        let mut gaps: Vec<_> = projected
            .iter()
            .filter(|(m, _)| fits(fleet[m], head.need))
            .map(|(_, have)| {
                u64::from(head.need.cpu.saturating_sub(have.cpu))
                    + u64::from(head.need.gpu.saturating_sub(have.gpu))
            })
            .collect();
        gaps.sort_unstable();
        gaps.into_iter().take(head.width).sum()
    }

    fn victims(&self, fleet: &Stock, job: Job, drains: &BTreeSet<Job>) -> Option<BTreeSet<Job>> {
        let req = &self.jobs[&job];
        let mut omit = drains.clone();
        for (&id, other) in &self.jobs {
            if other.priority < req.priority && matches!(other.phase, Phase::Running(_)) {
                omit.insert(id);
            }
        }
        if Self::crew(&self.stock(fleet, &omit), req).len() != req.width {
            return None;
        }
        // Remove every unnecessary victim from the feasible set. More important
        // victims are kept running whenever possible. This operates on whole runs.
        let mut choices: Vec<_> = omit.difference(drains).copied().collect();
        choices.sort_by_key(|id| (Reverse(self.jobs[id].priority), *id));
        for id in choices {
            omit.remove(&id);
            if Self::crew(&self.stock(fleet, &omit), req).len() != req.width {
                omit.insert(id);
            }
        }
        Some(omit)
    }
    fn ingest(&mut self, event: Event) {
        match event {
            Event::Clock { now } => self.now = self.now.max(now),
            Event::Join { machine, capacity } => {
                if self
                    .nodes
                    .get(&machine.node)
                    .is_none_or(|n| n.key.incarnation < machine.incarnation)
                {
                    self.nodes.insert(
                        machine.node,
                        NodeView {
                            key: machine,
                            total: capacity,
                            pulse: self.now,
                        },
                    );
                }
            }
            Event::Heartbeat {
                machine,
                observed_at,
            } => {
                if let Some(n) = self
                    .nodes
                    .get_mut(&machine.node)
                    .filter(|n| n.key == machine)
                {
                    if observed_at <= self.now {
                        n.pulse = n.pulse.max(observed_at);
                    }
                }
            }
            Event::Submit {
                job,
                width,
                worker,
                priority,
            } => {
                if !self.jobs.contains_key(&job) {
                    self.sequence += 1;
                    self.jobs.insert(
                        job,
                        JobView {
                            width,
                            need: worker,
                            priority,
                            since: self.now,
                            serial: self.sequence,
                            phase: Phase::Pending,
                        },
                    );
                }
            }
            Event::Report {
                job,
                attempt,
                machine,
                report,
            } => {
                if let Some(JobView {
                    phase: Phase::Running(run),
                    ..
                }) = self.jobs.get_mut(&job)
                {
                    if run.id == attempt
                        && run.crew.contains(&machine)
                        && !run.released.contains(&machine)
                    {
                        match report {
                            WorkerReport::Finished => {
                                run.completed.insert(machine);
                            }
                            WorkerReport::Released if run.draining.is_some() => {
                                run.released.insert(machine);
                            }
                            WorkerReport::Released => {}
                        }
                    }
                }
            }
        }
    }
    pub fn step(&mut self, event: Event) -> Vec<Action> {
        self.ingest(event);
        let fleet = self.fleet();
        // The beneficiary of a drain gets first use of those yields, including
        // on the very event that closes the last victim. No node is reserved.
        let beneficiaries: BTreeSet<_> = self
            .jobs
            .values()
            .filter_map(|v| match &v.phase {
                Phase::Running(r) => r.draining.map(|(_, job)| job),
                _ => None,
            })
            .collect();
        let mut actions = Vec::new();
        for (&job, v) in &mut self.jobs {
            if let Phase::Running(r) = &v.phase {
                let intact = r.crew.iter().all(|m| fleet.contains_key(m));
                let attempt = r.id;
                if intact && r.completed.len() == r.crew.len() && r.released.is_empty() {
                    actions.push(Action::Complete { job, attempt });
                    v.phase = Phase::Succeeded;
                } else if !intact
                    || r.released.len() == r.crew.len()
                    || r.draining.is_some_and(|(then, _)| self.now - then >= GRACE)
                {
                    actions.push(Action::Fence { job, attempt });
                    v.phase = Phase::Pending;
                    v.since = self.now;
                    self.sequence += 1;
                    v.serial = self.sequence;
                }
            }
        }
        let mut order: Vec<_> = self
            .jobs
            .iter()
            .filter(|(_, v)| {
                matches!(v.phase, Phase::Pending)
                    && v.width != 0
                    && Self::crew(&fleet, v).len() == v.width
            })
            .map(|(&j, _)| j)
            .collect();
        order.sort_by_key(|j| {
            let v = &self.jobs[j];
            let age = self.now - v.since;
            // Overtake the ordinary priority bands once the wait is significant.
            (
                !beneficiaries.contains(j),
                age < AGING,
                if age >= AGING { v.serial } else { 0 },
                Reverse(v.priority),
                v.serial,
            )
        });
        let mut drains: BTreeSet<_> = self
            .jobs
            .iter()
            .filter_map(|(&j, v)| match &v.phase {
                Phase::Running(r) if r.draining.is_some() => Some(j),
                _ => None,
            })
            .collect();
        let mut leader: Option<Job> = None;
        let mut active_reclaim = false;
        let mut capacity = self.stock(&fleet, &BTreeSet::new());
        for job in order {
            let v = &self.jobs[&job];
            let crew = if let Some(head) = leader {
                let head = &self.jobs[&head];
                let mut projected = self.stock(&fleet, &drains);
                let baseline = Self::deficit(&projected, &fleet, head);
                let mut crew = Vec::new();
                for (&m, &cap) in &capacity {
                    if !fits(cap, v.need) {
                        continue;
                    }
                    let original = projected[&m];
                    deduct(&mut projected, m, v.need);
                    if Self::deficit(&projected, &fleet, head) == baseline {
                        crew.push(m);
                        if crew.len() == v.width {
                            break;
                        }
                    } else {
                        projected.insert(m, original);
                    }
                }
                crew
            } else {
                Self::crew(&capacity, v)
            };
            if crew.len() == v.width {
                for &m in &crew {
                    deduct(&mut capacity, m, v.need);
                }
                self.sequence += 1;
                let attempt = self.sequence;
                self.jobs.get_mut(&job).unwrap().phase = Phase::Running(AttemptView {
                    id: attempt,
                    crew: crew.clone(),
                    completed: BTreeSet::new(),
                    released: BTreeSet::new(),
                    draining: None,
                });
                actions.push(Action::Launch {
                    job,
                    attempt,
                    machines: crew,
                });
            } else if !active_reclaim
                && leader.is_none_or(|head| self.jobs[&head].priority < v.priority)
            {
                if let Some(plan) = self.victims(&fleet, job, &drains) {
                    if let Some(head) = leader {
                        if !plan
                            .difference(&drains)
                            .any(|id| self.jobs[id].priority >= self.jobs[&head].priority)
                        {
                            continue;
                        }
                    }
                    for victim in plan.difference(&drains) {
                        if let Phase::Running(run) = &mut self.jobs.get_mut(victim).unwrap().phase {
                            run.draining = Some((self.now, job));
                            actions.push(Action::Checkpoint {
                                job: *victim,
                                attempt: run.id,
                            });
                        }
                    }
                    drains = plan;
                    leader = Some(job);
                    active_reclaim = true;
                } else if leader.is_none() && self.now - v.since >= AGING {
                    leader = Some(job);
                }
            }
        }
        actions
    }
}
