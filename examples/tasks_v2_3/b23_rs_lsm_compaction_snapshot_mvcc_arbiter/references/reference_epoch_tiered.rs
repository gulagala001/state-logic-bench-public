//! Size-tiered runs with snapshot-epoch reduction. Runs of the same tier may
//! be merged together; a lower tier is *not* a mandatory compaction partner.
//! Instead, the epoch sweep treats every unselected version as an immutable
//! anchor, including versions in arbitrarily deep runs.

pub mod contract;

use std::cmp::Reverse;
use std::collections::{BTreeMap, BTreeSet};

use contract::{Config, Event, FileId, JobId, Record, Reply, SnapshotId, Span, Table, World};

const FAN_IN: usize = 4;

fn overlaps(a: &Span, b: &Span) -> bool {
    a.first <= b.last && b.first <= a.last
}

struct Lease {
    cut: u64,
    last_use: u64,
}

struct Flight {
    inputs: Vec<FileId>,
    span: Span,
    writes_output: bool,
}

struct Run<'a> {
    table: &'a Table,
    span: Span,
    queued: u64,
    sealed_at: u64,
}

type Version<'a> = (FileId, &'a Record);

struct RunMap<'a> {
    runs: Vec<Run<'a>>,
    chains: BTreeMap<&'a str, Vec<Version<'a>>>,
    cuts: Vec<u64>,
}

impl<'a> RunMap<'a> {
    fn new(files: &'a [Table], queued: &BTreeMap<FileId, u64>, mut cuts: Vec<u64>) -> Self {
        let mut chains: BTreeMap<&str, Vec<Version<'_>>> = BTreeMap::new();
        let mut runs = Vec::new();
        for table in files {
            let Some(first) = table.records.iter().map(|r| &r.key).min() else {
                continue;
            };
            let last = table.records.iter().map(|r| &r.key).max().unwrap();
            let mut sealed_at = 0;
            for row in &table.records {
                chains.entry(&row.key).or_default().push((table.id, row));
                sealed_at = sealed_at.max(row.seq);
            }
            runs.push(Run {
                table,
                span: Span {
                    first: first.clone(),
                    last: last.clone(),
                },
                queued: queued[&table.id],
                sealed_at,
            });
        }
        // Close old cohorts first, independent of manifest enumeration order.
        runs.sort_unstable_by_key(|r| (r.queued, r.sealed_at, r.table.id));
        for chain in chains.values_mut() {
            chain.sort_unstable_by_key(|&(_, row)| row.seq);
        }
        cuts.sort_unstable();
        cuts.dedup();
        Self { runs, chains, cuts }
    }

    /// Replay only the observation epochs, from oldest to newest. A value
    /// winner is a pin; a tombstone winner needs a pin only if the residual
    /// (outside + already pinned) history would otherwise read as present.
    fn pins(&self, cohort: &[&Run<'_>]) -> Vec<u64> {
        let files: BTreeSet<_> = cohort.iter().map(|r| r.table.id).collect();
        let keys: BTreeSet<_> = cohort
            .iter()
            .flat_map(|r| r.table.records.iter().map(|row| row.key.as_str()))
            .collect();
        let mut keep = BTreeSet::new();
        for key in keys {
            let mut versions = self.chains[key].iter().peekable();
            let (mut original, mut outside, mut pinned) = (None, None, None);
            for &cut in &self.cuts {
                while let Some(&&(file, row)) = versions.peek() {
                    if row.seq > cut {
                        break;
                    }
                    versions.next();
                    original = Some(row);
                    if !files.contains(&file) {
                        outside = Some(row);
                    }
                }
                let Some(winner) = original else { continue };
                let residual = outside.into_iter().chain(pinned).max_by_key(|r| r.seq);
                let needs_pin = if winner.value.is_some() {
                    residual.is_none_or(|r| r.seq != winner.seq)
                } else {
                    residual.is_some_and(|r| r.value.is_some())
                };
                if needs_pin {
                    keep.insert(winner.seq);
                    pinned = Some(winner);
                }
            }
        }
        keep.into_iter().collect()
    }
}

struct Plan {
    inputs: Vec<FileId>,
    tier: u32,
    span: Span,
    keep: Vec<u64>,
    stop: Vec<JobId>,
}

pub struct Arbiter {
    config: Config,
    now: u64,
    leases: BTreeMap<SnapshotId, Lease>,
    active: BTreeMap<JobId, Flight>,
    queue_epoch: u64,
    queued: BTreeMap<FileId, u64>,
    admissions: u64,
}

impl Arbiter {
    pub fn new(config: Config) -> Self {
        Self {
            config,
            now: 0,
            leases: BTreeMap::new(),
            active: BTreeMap::new(),
            queue_epoch: 0,
            queued: BTreeMap::new(),
            admissions: 0,
        }
    }

    fn cancel(&mut self, job: JobId, world: &mut dyn World) {
        if self.active.remove(&job).is_some() {
            world.cancel(job);
        }
    }

    fn collect(&self, candidates: impl IntoIterator<Item = FileId>, world: &mut dyn World) {
        let visible: BTreeSet<_> = world.manifest().into_iter().map(|t| t.id).collect();
        for file in candidates {
            if !visible.contains(&file)
                && !self.active.values().any(|f| f.inputs.contains(&file))
                && world.exists(file)
            {
                world.unlink(file);
            }
        }
    }

    fn finish(&mut self, job: JobId, output: Option<FileId>, ok: bool, world: &mut dyn World) {
        // Only this receipt can consume a reservation. A retry after failure or
        // cancellation can allocate a file but cannot regain edit authority.
        if let Some(flight) = self.active.remove(&job)
            && ok
            && output.is_some() == flight.writes_output
        {
            let visible: BTreeSet<_> = world.manifest().into_iter().map(|t| t.id).collect();
            if flight.inputs.iter().all(|id| visible.contains(id))
                && output.is_none_or(|id| world.exists(id) && !visible.contains(&id))
            {
                world.edit(&flight.inputs, output);
                self.collect(flight.inputs, world);
                return;
            }
        }
        // A duplicate can name a still-installed file, or one already deleted.
        self.collect(output, world);
    }

    fn pick(
        &self,
        runs: &RunMap<'_>,
        urgent: Option<&Span>,
        preempt: bool,
        l0_pressure: bool,
    ) -> Option<Plan> {
        if !preempt && self.active.len() >= self.config.worker_slots {
            return None;
        }
        let ready: Vec<_> = runs
            .runs
            .iter()
            .filter(|r| preempt || !self.active.values().any(|f| overlaps(&f.span, &r.span)))
            .collect();
        let mut best = None;
        for &seed in &ready {
            if urgent.is_some_and(|want| !overlaps(want, &seed.span)) {
                continue;
            }
            let source = seed.table.level;
            let mut cohort = vec![seed];
            cohort.extend(
                ready
                    .iter()
                    .copied()
                    .filter(|p| {
                        p.table.id != seed.table.id
                            && p.table.level == source
                            && overlaps(&p.span, &seed.span)
                    })
                    .take(FAN_IN - 1),
            );
            // A singleton is useful for L0 relief or for vacuum, never just to
            // rewrite a bottom run. It is also an alternative to evicting extra
            // workers when only the seed range needs an urgent repair.
            for size in 1..=cohort.len() {
                let group = &cohort[..size];
                let span = Span {
                    first: group.iter().map(|p| &p.span.first).min().unwrap().clone(),
                    last: group.iter().map(|p| &p.span.last).max().unwrap().clone(),
                };
                let mut stop: Vec<_> = self
                    .active
                    .iter()
                    .filter_map(|(&job, f)| overlaps(&f.span, &span).then_some(job))
                    .collect();
                if !preempt && !stop.is_empty() {
                    continue;
                }
                if stop.is_empty() && self.active.len() >= self.config.worker_slots {
                    // Preserve the oldest dispatched work if a slot, rather
                    // than a particular range, is the only conflict.
                    stop.push(*self.active.keys().next_back()?);
                }
                let rank = (
                    stop.len(),
                    l0_pressure && source != 0,
                    group.iter().map(|p| p.queued).min().unwrap(),
                    Reverse(group.len()),
                    group.iter().map(|p| p.sealed_at).min().unwrap(),
                    seed.table.id,
                );
                if best.as_ref().is_some_and(|(other, _)| *other <= rank) {
                    continue;
                }
                let keep = runs.pins(group);
                if source > 0
                    && group.len() == 1
                    && seed
                        .table
                        .records
                        .iter()
                        .all(|r| keep.binary_search(&r.seq).is_ok())
                {
                    continue;
                }
                let tier = if source == 0 || group.len() > 1 {
                    source.saturating_add(1)
                } else {
                    source
                };
                best = Some((
                    rank,
                    Plan {
                        inputs: group.iter().map(|p| p.table.id).collect(),
                        tier,
                        keep,
                        span,
                        stop,
                    },
                ));
            }
        }
        best.map(|(_, p)| p)
    }

    fn dispatch(&mut self, plan: Plan, world: &mut dyn World) {
        for job in plan.stop {
            self.cancel(job, world);
        }
        let job = world.start(&plan.inputs, plan.tier, &plan.keep);
        self.active.insert(
            job,
            Flight {
                inputs: plan.inputs,
                span: plan.span,
                writes_output: !plan.keep.is_empty(),
            },
        );
        self.admissions = self.admissions.wrapping_add(1);
    }

    fn maintain(&mut self, urgent: Option<&Span>, world: &mut dyn World) {
        if self.config.worker_slots == 0 {
            return;
        }
        let manifest = world.manifest();
        self.queue_epoch = self.queue_epoch.saturating_add(1);
        let visible: BTreeSet<_> = manifest.iter().map(|t| t.id).collect();
        self.queued.retain(|file, _| visible.contains(file));
        for &file in &visible {
            self.queued.entry(file).or_insert(self.queue_epoch);
        }
        let l0 = manifest.iter().filter(|t| t.level == 0).count();
        let horizon = world.sequence();
        let cuts = self
            .leases
            .values()
            .map(|s| s.cut)
            .chain([horizon])
            .collect();
        let runs = RunMap::new(&manifest, &self.queued, cuts);
        // A cut opened during a flight is at or above `horizon`. For each key
        // in that flight, it either sees a later flush (outside the inputs) or
        // the preserved horizon. A concurrent merge cannot alter any anchor
        // for such a key: its input span would conflict with the reservation.
        if let Some(want) = urgent
            && !self.active.values().any(|f| overlaps(&f.span, want))
            && let Some(plan) = self.pick(&runs, Some(want), true, false)
        {
            self.dispatch(plan, world);
        }
        while self.active.len() < self.config.worker_slots {
            // Periodically use queue age alone even at capacity, so a busy
            // shallow tier cannot indefinitely hide old maintenance debt.
            let pressure = l0 >= self.config.l0_capacity && self.admissions % 4 != 3;
            let plan = urgent
                .and_then(|want| self.pick(&runs, Some(want), false, pressure))
                .or_else(|| self.pick(&runs, None, false, pressure));
            let Some(plan) = plan else { break };
            self.dispatch(plan, world);
        }
    }

    pub fn step(&mut self, event: Event, world: &mut dyn World) -> Reply {
        match event {
            Event::Write { key, value } => {
                if world.manifest().iter().filter(|t| t.level == 0).count()
                    >= self.config.l0_capacity
                {
                    return Reply::Busy;
                }
                world.flush(&key, value.as_deref());
                Reply::Written
            }
            Event::Open { snapshot } => {
                self.leases.insert(
                    snapshot,
                    Lease {
                        cut: world.sequence(),
                        last_use: self.now,
                    },
                );
                Reply::Opened
            }
            Event::Read { snapshot, key } => {
                let cut = match snapshot {
                    None => world.sequence(),
                    Some(id) => {
                        let Some(lease) = self.leases.get_mut(&id) else {
                            return Reply::Gone;
                        };
                        lease.last_use = self.now;
                        lease.cut
                    }
                };
                let row = world
                    .manifest()
                    .into_iter()
                    .flat_map(|table| table.records)
                    .filter(|r| r.key == key && r.seq <= cut)
                    .max_by_key(|r| r.seq);
                Reply::Value(row.and_then(|r| r.value))
            }
            Event::Renew { snapshot } => {
                if let Some(lease) = self.leases.get_mut(&snapshot) {
                    lease.last_use = self.now;
                }
                Reply::Idle
            }
            Event::Close { snapshot } => {
                self.leases.remove(&snapshot);
                Reply::Idle
            }
            Event::Clock { now } => {
                self.now = self.now.max(now);
                self.leases
                    .retain(|_, lease| self.now - lease.last_use < self.config.snapshot_idle);
                Reply::Idle
            }
            Event::Maintain { urgent } => {
                self.maintain(urgent.as_ref(), world);
                Reply::Idle
            }
            Event::Cancel { job } => {
                self.cancel(job, world);
                Reply::Idle
            }
            Event::Finished { job, output, ok } => {
                self.finish(job, output, ok, world);
                Reply::Idle
            }
        }
    }
}
