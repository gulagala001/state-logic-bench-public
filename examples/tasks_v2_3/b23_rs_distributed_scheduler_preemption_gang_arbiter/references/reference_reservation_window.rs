//! Incremental resource ledger plus a sticky, topology-scoped reservation.
pub mod contract;

use contract::*;
use std::collections::{BTreeMap, BTreeSet};

const SILENCE: u64 = 10;
const DRAIN: u64 = 6;
const RESERVE_AFTER: u64 = 8;

struct Host {
    machine: Machine,
    total: Resources,
    free: Resources,
    last: u64,
}
struct Request {
    width: usize,
    worker: Resources,
    priority: i32,
    queued: u64,
}
#[derive(Clone, Copy, PartialEq, Eq)]
enum Slot {
    Working,
    Finished,
    Yielded,
}
struct Run {
    attempt: Attempt,
    slots: BTreeMap<Machine, Slot>,
    stop_at: Option<u64>,
}
struct Window {
    job: Job,
    target: Vec<Machine>,
    until: u64,
    passive: bool,
}
#[derive(Default)]
pub struct Scheduler {
    now: u64,
    next: Attempt,
    hosts: BTreeMap<Node, Host>,
    requests: BTreeMap<Job, Request>,
    runs: BTreeMap<Job, Run>,
    done: BTreeSet<Job>,
    window: Option<Window>,
}

fn fits(free: Resources, need: Resources) -> bool {
    free.cpu >= need.cpu && free.gpu >= need.gpu
}
impl Scheduler {
    fn healthy(&self, m: Machine) -> bool {
        self.hosts
            .get(&m.node)
            .is_some_and(|h| h.machine == m && self.now - h.last < SILENCE)
    }
    fn give_back(&mut self, m: Machine, amount: Resources) {
        if let Some(h) = self.hosts.get_mut(&m.node).filter(|h| h.machine == m) {
            h.free.cpu += amount.cpu;
            h.free.gpu += amount.gpu;
        }
    }
    fn close(&mut self, job: Job, success: bool, out: &mut Vec<Action>) {
        let run = self.runs.remove(&job).unwrap();
        let req = self.requests.get_mut(&job).unwrap();
        req.queued = self.now;
        let worker = req.worker;
        for (m, slot) in run.slots {
            if slot != Slot::Yielded {
                self.give_back(m, worker);
            }
        }
        let attempt = run.attempt;
        if success {
            self.done.insert(job);
            out.push(Action::Complete { job, attempt });
        } else {
            out.push(Action::Fence { job, attempt });
        }
    }
    fn start(&mut self, job: Job, machines: Vec<Machine>, out: &mut Vec<Action>) {
        let worker = self.requests[&job].worker;
        for m in &machines {
            let h = self.hosts.get_mut(&m.node).unwrap();
            h.free.cpu -= worker.cpu;
            h.free.gpu -= worker.gpu;
        }
        self.next += 1;
        let attempt = self.next;
        self.runs.insert(
            job,
            Run {
                attempt,
                slots: machines.iter().map(|&m| (m, Slot::Working)).collect(),
                stop_at: None,
            },
        );
        out.push(Action::Launch {
            job,
            attempt,
            machines,
        });
    }
    fn free_plan(&self, job: Job) -> Option<Vec<Machine>> {
        let req = &self.requests[&job];
        let mut crew = Vec::new();
        for h in self.hosts.values().filter(|h| self.healthy(h.machine)) {
            let mut free = h.free;
            if let Some(w) = self
                .window
                .as_ref()
                .filter(|w| w.job != job && w.target.contains(&h.machine))
            {
                let hold = self.requests[&w.job].worker;
                let mut after_drain = free;
                for (&id, run) in &self.runs {
                    if run.stop_at.is_some()
                        && run
                            .slots
                            .get(&h.machine)
                            .is_some_and(|s| *s != Slot::Yielded)
                    {
                        let load = self.requests[&id].worker;
                        after_drain.cpu += load.cpu;
                        after_drain.gpu += load.gpu;
                    }
                }
                free.cpu = free.cpu.min(after_drain.cpu.saturating_sub(hold.cpu));
                free.gpu = free.gpu.min(after_drain.gpu.saturating_sub(hold.gpu));
            }
            if fits(free, req.worker) {
                crew.push(h.machine);
            }
            if crew.len() == req.width {
                return Some(crew);
            }
        }
        None
    }
    fn new_window(&self, job: Job, aged: bool) -> Option<(Window, BTreeSet<Job>)> {
        let req = &self.requests[&job];
        let mut options = Vec::new();
        for h in self
            .hosts
            .values()
            .filter(|h| self.healthy(h.machine) && fits(h.total, req.worker))
        {
            let mut free = h.free;
            let mut victims = BTreeSet::new();
            let mut occupants: Vec<_> = self
                .runs
                .iter()
                .filter(|(_, r)| r.slots.get(&h.machine).is_some_and(|s| *s != Slot::Yielded))
                .collect();
            occupants.sort_by_key(|(j, r)| (r.stop_at.is_none(), self.requests[j].priority, **j));
            for (&j, r) in occupants {
                if fits(free, req.worker) {
                    break;
                }
                if r.stop_at.is_some() || self.requests[&j].priority < req.priority {
                    let load = self.requests[&j].worker;
                    free.cpu += load.cpu;
                    free.gpu += load.gpu;
                    victims.insert(j);
                }
            }
            let cost = if fits(free, req.worker) {
                victims.len()
            } else if aged {
                victims.clear(); // Waiting for natural completions, not a forced eviction plan.
                usize::MAX
            } else {
                continue;
            };
            options.push((cost, h.machine, victims));
        }
        if options.len() < req.width || req.width == 0 {
            return None;
        }
        options.sort_by_key(|(cost, m, _)| (*cost, *m));
        let chosen = &options[..req.width];
        let mut victims: BTreeSet<_> = if chosen.iter().any(|(cost, _, _)| *cost == usize::MAX) {
            BTreeSet::new() // Don't checkpoint anyone for a still-incomplete reclaim plan.
        } else {
            chosen
                .iter()
                .flat_map(|(_, _, victims)| victims.iter().copied())
                .collect()
        };
        let target: Vec<_> = chosen.iter().map(|(_, m, _)| *m).collect();
        // A single victim may free multiple target slots. Don't drain two
        // runs when the first one alone leaves the entire crew placeable.
        let mut order: Vec<_> = victims.iter().copied().collect();
        order.sort_by_key(|j| {
            (
                self.runs[j].stop_at.is_some(),
                std::cmp::Reverse(self.requests[j].priority),
                *j,
            )
        });
        for j in order {
            victims.remove(&j);
            if !target.iter().all(|m| {
                let mut free = self.hosts[&m.node].free;
                for (&id, run) in &self.runs {
                    if (victims.contains(&id) || run.stop_at.is_some())
                        && run.slots.get(m).is_some_and(|s| *s != Slot::Yielded)
                    {
                        let load = self.requests[&id].worker;
                        free.cpu += load.cpu;
                        free.gpu += load.gpu;
                    }
                }
                fits(free, req.worker)
            }) {
                victims.insert(j);
            }
        }
        Some((
            Window {
                job,
                target,
                until: self.now.saturating_add(24),
                passive: chosen.iter().any(|(cost, _, _)| *cost == usize::MAX),
            },
            victims,
        ))
    }

    pub fn step(&mut self, event: Event) -> Vec<Action> {
        match event {
            Event::Clock { now } => self.now = self.now.max(now),
            Event::Join { machine, capacity } => {
                if self
                    .hosts
                    .get(&machine.node)
                    .is_none_or(|h| h.machine.incarnation < machine.incarnation)
                {
                    self.hosts.insert(
                        machine.node,
                        Host {
                            machine,
                            total: capacity,
                            free: capacity,
                            last: self.now,
                        },
                    );
                }
            }
            Event::Heartbeat {
                machine,
                observed_at,
            } => {
                if let Some(h) = self
                    .hosts
                    .get_mut(&machine.node)
                    .filter(|h| h.machine == machine)
                {
                    if observed_at <= self.now {
                        h.last = h.last.max(observed_at);
                    }
                }
            }
            Event::Submit {
                job,
                width,
                worker,
                priority,
            } => {
                self.requests.entry(job).or_insert(Request {
                    width,
                    worker,
                    priority,
                    queued: self.now,
                });
            }
            Event::Report {
                job,
                attempt,
                machine,
                report,
            } => {
                if self.healthy(machine) {
                    let mut release = false;
                    if let Some(r) = self.runs.get_mut(&job).filter(|r| r.attempt == attempt) {
                        if let Some(s) = r.slots.get_mut(&machine).filter(|s| **s != Slot::Yielded)
                        {
                            match report {
                                WorkerReport::Finished => *s = Slot::Finished,
                                WorkerReport::Released if r.stop_at.is_some() => {
                                    *s = Slot::Yielded;
                                    release = true;
                                }
                                WorkerReport::Released => {}
                            }
                        }
                    }
                    if release {
                        self.give_back(machine, self.requests[&job].worker);
                    }
                }
            }
        }
        let mut out = Vec::new();
        let closed: Vec<_> = self
            .runs
            .iter()
            .filter_map(|(&j, r)| {
                let intact = r.slots.keys().all(|&m| self.healthy(m));
                let success = intact && r.slots.values().all(|&s| s == Slot::Finished);
                (success
                    || !intact
                    || r.stop_at.is_some_and(|at| self.now >= at)
                    || r.slots.values().all(|&s| s == Slot::Yielded))
                .then_some((j, success))
            })
            .collect();
        for (j, success) in closed {
            self.close(j, success, &mut out);
        }

        if self
            .window
            .as_ref()
            .is_some_and(|w| self.now >= w.until || w.target.iter().any(|&m| !self.healthy(m)))
        {
            self.window = None;
        }
        if let Some(w) = self.window.as_ref() {
            let j = w.job;
            if let Some(crew) = self.free_plan(j) {
                self.window = None;
                self.start(j, crew, &mut out);
            }
        }
        let mut waiting: Vec<_> = self
            .requests
            .keys()
            .copied()
            .filter(|j| !self.done.contains(j) && !self.runs.contains_key(j))
            .collect();
        waiting.sort_by_key(|j| {
            let r = &self.requests[j];
            (
                self.now - r.queued < RESERVE_AFTER,
                if self.now - r.queued >= RESERVE_AFTER {
                    r.queued
                } else {
                    0
                },
                std::cmp::Reverse(r.priority),
                *j,
            )
        });
        for job in waiting {
            if self.window.as_ref().is_some_and(|w| w.job == job) {
                continue;
            }
            if let Some(crew) = self.free_plan(job) {
                self.start(job, crew, &mut out);
            } else {
                let primary = self.window.as_ref();
                if primary.is_some_and(|w| {
                    !w.passive || self.requests[&w.job].priority >= self.requests[&job].priority
                }) {
                    continue;
                }
                let aged = self.now - self.requests[&job].queued >= RESERVE_AFTER;
                if let Some((window, victims)) = self.new_window(job, aged) {
                    if let Some(head) = primary {
                        if !victims.iter().any(|j| {
                            self.runs[j].stop_at.is_none()
                                && self.requests[j].priority >= self.requests[&head.job].priority
                        }) {
                            continue;
                        }
                    }
                    self.window = Some(window);
                    for victim in victims {
                        let r = self.runs.get_mut(&victim).unwrap();
                        if r.stop_at.is_none() {
                            r.stop_at = Some(self.now.saturating_add(DRAIN));
                            out.push(Action::Checkpoint {
                                job: victim,
                                attempt: r.attempt,
                            });
                        }
                    }
                }
            }
        }
        out
    }
}
