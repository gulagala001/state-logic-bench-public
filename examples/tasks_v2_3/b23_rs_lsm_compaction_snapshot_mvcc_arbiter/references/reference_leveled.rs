//! Leveled arbiter: overlap-closed tier runs and per-range in-flight reservations.
pub mod contract;

use std::collections::{BTreeMap, BTreeSet};

use contract::{Config, Event, FileId, JobId, Record, Reply, SnapshotId, Span, Table, World};

pub struct Arbiter {
    config: Config,
    now: u64,
    snapshots: BTreeMap<SnapshotId, Lease>,
    running: BTreeMap<JobId, Reservation>,
}

struct Lease {
    cut: u64,
    used: u64,
}

struct Reservation {
    inputs: Vec<FileId>,
    span: Span,
    expects_file: bool,
}

#[derive(Clone, Copy)]
struct Bounds<'a> {
    first: &'a str,
    last: &'a str,
}

impl<'a> Bounds<'a> {
    fn of(span: &'a Span) -> Self {
        Self {
            first: &span.first,
            last: &span.last,
        }
    }

    fn overlaps(self, other: Self) -> bool {
        self.first <= other.last && other.first <= self.last
    }

    fn owned(self) -> Span {
        Span {
            first: self.first.to_owned(),
            last: self.last.to_owned(),
        }
    }
}

struct Plan<'a> {
    inputs: Vec<FileId>,
    span: Bounds<'a>,
    level: u32,
    keep: Vec<u64>,
    priority: (bool, FileId, u32),
}

fn conflicts(plan: &Plan<'_>, job: &Reservation) -> bool {
    plan.span.overlaps(Bounds::of(&job.span))
}

struct Extent<'a> {
    table: &'a Table,
    span: Bounds<'a>,
}

struct Version<'a> {
    file: FileId,
    row: &'a Record,
}

struct Catalog<'a> {
    tiers: BTreeMap<u32, Vec<Extent<'a>>>,
    versions: BTreeMap<&'a str, Vec<Version<'a>>>,
}

impl<'a> Catalog<'a> {
    fn new(manifest: &'a [Table]) -> Self {
        let mut tiers: BTreeMap<u32, Vec<Extent<'a>>> = BTreeMap::new();
        let mut versions: BTreeMap<&str, Vec<Version<'a>>> = BTreeMap::new();
        for table in manifest {
            let mut keys = table.records.iter().map(|r| r.key.as_str());
            let Some(first) = keys.next() else { continue };
            let span = keys.fold(Bounds { first, last: first }, |s, key| Bounds {
                first: s.first.min(key),
                last: s.last.max(key),
            });
            tiers
                .entry(table.level)
                .or_default()
                .push(Extent { table, span });
            for row in &table.records {
                versions.entry(&row.key).or_default().push(Version {
                    file: table.id,
                    row,
                });
            }
        }
        for versions in versions.values_mut() {
            versions.sort_unstable_by_key(|v| v.row.seq);
        }
        Self { tiers, versions }
    }

    fn plans(&self, cuts: &BTreeSet<u64>) -> Vec<Plan<'a>> {
        let mut plans = Vec::new();
        for (&level, tier) in &self.tiers {
            let next = level.checked_add(1).and_then(|n| self.tiers.get(&n));
            let mut ordered: Vec<_> = tier.iter().chain(next.into_iter().flatten()).collect();
            ordered.sort_unstable_by_key(|extent| (extent.span.first, extent.table.id));

            // Each component is the transitive closure through the source and
            // its immediate destination tier. Inclusive bounds matter even
            // if two files have no actual key in common inside their ranges.
            let mut start = 0;
            while start < ordered.len() {
                let mut span = ordered[start].span;
                let mut end = start + 1;
                while end < ordered.len() && ordered[end].span.first <= span.last {
                    span.last = span.last.max(ordered[end].span.last);
                    end += 1;
                }
                let run = &ordered[start..end];
                start = end;
                let mut source = run.iter().filter(|f| f.table.level == level).peekable();
                if source.peek().is_none() {
                    continue;
                }
                let mut source_count = 0;
                let mut oldest = FileId::MAX;
                for f in source {
                    source_count += 1;
                    oldest = oldest.min(f.table.id);
                }
                let inputs: BTreeSet<_> = run.iter().map(|f| f.table.id).collect();
                let keep = self.retained(span, &inputs, cuts);
                let records: usize = run.iter().map(|f| f.table.records.len()).sum();
                // Drain L0 even when every version is needed. At positive levels,
                // repair overlapping peers or reclaim data; don't rewrite a clean
                // singleton (or push it downward forever).
                if level != 0 && source_count == 1 && keep.len() == records {
                    continue;
                }
                let destination = if run.len() > source_count {
                    level + 1
                } else {
                    level.max(1)
                };
                plans.push(Plan {
                    inputs: inputs.into_iter().collect(),
                    span,
                    level: destination,
                    keep,
                    priority: (level != 0, oldest, level),
                });
            }
        }
        plans.sort_unstable_by_key(|p| p.priority);
        plans
    }

    fn retained(
        &self,
        span: Bounds<'a>,
        inputs: &BTreeSet<FileId>,
        cuts: &BTreeSet<u64>,
    ) -> Vec<u64> {
        let mut keep = BTreeSet::new();
        for (_, rows) in self.versions.range(span.first..=span.last) {
            if !rows.iter().any(|v| inputs.contains(&v.file)) {
                continue;
            }
            let windows: Vec<_> = cuts
                .iter()
                .map(|&cut| &rows[..rows.partition_point(|v| v.row.seq <= cut)])
                .filter(|window| !window.is_empty())
                .collect();

            // Keep the value winner for each observed cut, not all versions
            // newer than the oldest reader. Exterior rows stay on disk.
            for winner in windows.iter().filter_map(|window| window.last()) {
                if winner.row.value.is_some() && inputs.contains(&winner.file) {
                    keep.insert(winner.row.seq);
                }
            }
            // Work through cuts oldest first. A selected tombstone only needs
            // to survive if a retained value (possibly in a deeper, exterior
            // file) would otherwise become visible at this cut.
            for window in windows {
                let Some(winner) = window.last() else {
                    continue;
                };
                if winner.row.value.is_some() || !inputs.contains(&winner.file) {
                    continue;
                }
                let exposes_value = window
                    .iter()
                    .rev()
                    .find(|v| !inputs.contains(&v.file) || keep.contains(&v.row.seq))
                    .is_some_and(|v| v.row.value.is_some());
                if exposes_value {
                    keep.insert(winner.row.seq);
                }
            }
        }
        keep.into_iter().collect()
    }
}

impl Arbiter {
    pub fn new(config: Config) -> Self {
        Self {
            config,
            now: 0,
            snapshots: BTreeMap::new(),
            running: BTreeMap::new(),
        }
    }

    pub fn step(&mut self, event: Event, world: &mut dyn World) -> Reply {
        match event {
            Event::Clock { now } => {
                self.now = self.now.max(now);
                self.snapshots
                    .retain(|_, lease| self.now - lease.used < self.config.snapshot_idle);
            }
            Event::Open { snapshot } => {
                self.snapshots.insert(
                    snapshot,
                    Lease {
                        cut: world.sequence(),
                        used: self.now,
                    },
                );
                return Reply::Opened;
            }
            Event::Close { snapshot } => {
                self.snapshots.remove(&snapshot);
            }
            Event::Renew { snapshot } => {
                let Some(lease) = self.snapshots.get_mut(&snapshot) else {
                    return Reply::Gone;
                };
                lease.used = self.now;
            }
            Event::Read { snapshot, key } => {
                let cut = match snapshot {
                    None => world.sequence(),
                    Some(snapshot) => {
                        let Some(lease) = self.snapshots.get_mut(&snapshot) else {
                            return Reply::Gone;
                        };
                        lease.used = self.now;
                        lease.cut
                    }
                };
                let value = world
                    .manifest()
                    .into_iter()
                    .flat_map(|f| f.records)
                    .filter(|r| r.key == key && r.seq <= cut)
                    .max_by_key(|r| r.seq)
                    .and_then(|r| r.value);
                return Reply::Value(value);
            }
            Event::Write { key, value } => {
                let occupancy = world.manifest().iter().filter(|f| f.level == 0).count();
                if occupancy >= self.config.l0_capacity {
                    return Reply::Busy;
                }
                world.flush(&key, value.as_deref());
                return Reply::Written;
            }
            Event::Maintain { urgent } => self.maintain(urgent.as_ref(), world),
            Event::Cancel { job } => self.cancel(job, world),
            Event::Finished { job, output, ok } => self.finished(job, output, ok, world),
        }
        Reply::Idle
    }

    fn maintain(&mut self, urgent: Option<&Span>, world: &mut dyn World) {
        let slots = self.config.worker_slots;
        if slots == 0 || (urgent.is_none() && self.running.len() == slots) {
            return;
        }
        let mut cuts: BTreeSet<_> = self.snapshots.values().map(|lease| lease.cut).collect();
        // Later opens can only take this latest cut or a newer one. For any
        // affected key a newer cut is served by this cut's winner or by a new
        // flush, so the in-flight plan remains valid without restarting it.
        cuts.insert(world.sequence());
        let manifest = world.manifest();
        let mut plans = Catalog::new(&manifest).plans(&cuts);
        if let Some(target) = urgent.filter(|s| s.first <= s.last).map(Bounds::of) {
            let already_served = self
                .running
                .values()
                .any(|j| target.overlaps(Bounds::of(&j.span)));
            if !already_served {
                let preferred = plans
                    .iter()
                    .enumerate()
                    .filter(|(_, p)| target.overlaps(p.span))
                    .map(|(i, p)| {
                        let mut victims: Vec<_> = self
                            .running
                            .iter()
                            .filter_map(|(&id, work)| conflicts(p, work).then_some(id))
                            .collect();
                        if victims.is_empty() && self.running.len() == slots {
                            // Only one extra slot is necessary. Let the oldest
                            // independent request continue when we have a choice.
                            victims.extend(self.running.last_key_value().map(|(&id, _)| id));
                        }
                        (i, victims)
                    })
                    .min_by_key(|(i, victims)| (victims.len(), *i));
                if let Some((index, victims)) = preferred {
                    for id in victims {
                        self.cancel(id, world);
                    }
                    self.launch(plans.remove(index), world);
                }
            }
            plans.sort_by_key(|p| !target.overlaps(p.span));
        }
        for plan in plans {
            if self.running.len() == slots {
                break;
            }
            if self.running.values().any(|j| conflicts(&plan, j)) {
                continue;
            }
            self.launch(plan, world);
        }
    }

    fn launch(&mut self, plan: Plan<'_>, world: &mut dyn World) {
        let id = world.start(&plan.inputs, plan.level, &plan.keep);
        self.running.insert(
            id,
            Reservation {
                inputs: plan.inputs,
                span: plan.span.owned(),
                expects_file: !plan.keep.is_empty(),
            },
        );
    }

    fn cancel(&mut self, job: JobId, world: &mut dyn World) {
        if self.running.remove(&job).is_some() {
            world.cancel(job);
        }
    }

    fn finished(&mut self, job: JobId, output: Option<FileId>, ok: bool, world: &mut dyn World) {
        if let Some(work) = self.running.remove(&job) {
            let visible: BTreeSet<_> = world.manifest().into_iter().map(|f| f.id).collect();
            let valid_result = output.is_some() == work.expects_file
                && output.is_none_or(|f| world.exists(f) && !visible.contains(&f));
            if ok && valid_result && work.inputs.iter().all(|f| visible.contains(f)) {
                world.edit(&work.inputs, output);
                self.reap(work.inputs, world);
                return;
            }
        }
        // Failed, stopped, replayed or otherwise unusable results may still
        // have materialized. A replay may instead name a committed SST.
        self.reap(output, world);
    }

    fn reap(&self, files: impl IntoIterator<Item = FileId>, world: &mut dyn World) {
        let mut files = files.into_iter().peekable();
        if files.peek().is_none() {
            return;
        }
        let visible: BTreeSet<_> = world.manifest().into_iter().map(|f| f.id).collect();
        for file in files {
            if world.exists(file)
                && !visible.contains(&file)
                && !self
                    .running
                    .values()
                    .any(|work| work.inputs.contains(&file))
            {
                world.unlink(file);
            }
        }
    }
}
