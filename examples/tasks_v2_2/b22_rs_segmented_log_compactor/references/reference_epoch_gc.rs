//! Version-cutoff snapshots with per-reader manifests and batch reclamation.
pub mod contract;

use contract::{Event, Reader, Record, Reply, Segment, World};
use std::collections::{BTreeMap, BTreeSet, HashSet};

type Disk = BTreeMap<Segment, Vec<Record>>;

struct Snapshot {
    cutoff: u64,
    manifest: BTreeSet<Segment>,
    last_activity: u64,
}

pub struct Compactor {
    lease_ticks: u64,
    now: u64,
    readers: BTreeMap<Reader, Snapshot>,
    seen: HashSet<u64>,
}

impl Compactor {
    pub fn new(lease_ticks: u64) -> Self {
        Self {
            lease_ticks,
            now: 0,
            readers: BTreeMap::new(),
            seen: HashSet::new(),
        }
    }

    fn scan(world: &dyn World) -> Disk {
        world
            .segments()
            .into_iter()
            .map(|segment| (segment, world.records(segment)))
            .collect()
    }

    fn index(disk: &Disk, include: impl Fn(Segment) -> bool) -> BTreeMap<&str, (Segment, &Record)> {
        let mut latest = BTreeMap::new();
        for (&segment, records) in disk {
            if !include(segment) {
                continue;
            }
            for record in records {
                let slot = latest
                    .entry(record.key.as_str())
                    .or_insert((segment, record));
                if record.version > slot.1.version {
                    *slot = (segment, record);
                }
            }
        }
        latest
    }

    fn open(&mut self, reader: Reader, world: &dyn World) -> Reply {
        let disk = Self::scan(world);
        let latest = Self::index(&disk, |_| true);
        // Future appends have larger versions, even when all history was reclaimed.
        let cutoff = latest.values().map(|(_, r)| r.version).max().unwrap_or(0);
        let mut manifest: BTreeSet<_> = latest
            .values()
            .filter_map(|&(segment, r)| r.value.is_some().then_some(segment))
            .collect();

        // A live key's source file may include a stale value for a deleted key.
        // Add its tombstone source only if it would otherwise reappear. Repeat
        // because that source file may expose a different stale value in turn.
        let mut pending: Vec<_> = manifest.iter().copied().collect();
        let mut visible = BTreeMap::new();
        let mut dirty = Vec::new();
        loop {
            while let Some(segment) = pending.pop() {
                for record in &disk[&segment] {
                    let key = record.key.as_str();
                    let slot = visible.entry(key).or_insert(record);
                    if record.version > slot.version {
                        *slot = record;
                    }
                    if record.value.is_some() {
                        dirty.push(key);
                    }
                }
            }
            let Some(key) = dirty.pop() else { break };
            let (segment, winner) = latest[key];
            if winner.value.is_none() && visible[key].value.is_some() && manifest.insert(segment) {
                pending.push(segment);
            }
        }

        let reply = Reply::Opened(manifest.iter().copied().collect());
        if self.lease_ticks > 0 {
            self.readers.insert(
                reader,
                Snapshot {
                    cutoff,
                    manifest,
                    last_activity: self.now,
                },
            );
        }
        reply
    }

    fn read(&mut self, reader: Reader, key: &str, world: &dyn World) -> Reply {
        let Some(snapshot) = self.readers.get_mut(&reader) else {
            return Reply::Gone;
        };
        snapshot.last_activity = self.now;
        let value = snapshot
            .manifest
            .iter()
            .flat_map(|&segment| world.records(segment))
            .filter(|r| r.version <= snapshot.cutoff && r.key == key)
            .max_by_key(|r| r.version)
            .and_then(|r| r.value);
        Reply::Value(value)
    }

    fn compact(&self, world: &mut dyn World) {
        let head = world.head();
        let pinned: BTreeSet<_> = self
            .readers
            .values()
            .flat_map(|snapshot| snapshot.manifest.iter().copied())
            .collect();
        let disk = Self::scan(world);
        let cohort: BTreeSet<_> = disk
            .keys()
            .copied()
            .filter(|s| *s != head && !pinned.contains(s))
            .collect();
        let Some(&first) = cohort.first() else {
            return;
        };

        let latest = Self::index(&disk, |_| true);
        let outside = Self::index(&disk, |s| !cohort.contains(&s));
        let survivors: Vec<_> = latest
            .into_iter()
            .filter_map(|(key, (_, winner))| {
                let remaining = outside.get(key).map(|&(_, r)| r);
                let copy = if winner.value.is_some() {
                    // An exact copy in the head or a pin already backs this key.
                    remaining.is_none_or(|r| r.version != winner.version)
                } else {
                    // Only a surviving put can resurrect a deleted key. Older
                    // puts beneath a surviving tombstone need no additional mask.
                    remaining.is_some_and(|r| r.value.is_some())
                };
                copy.then(|| winner.clone())
            })
            .collect();

        // Every survivor already has a copy within the cohort. With only one
        // input and no records to drop, there is nothing to compact.
        if cohort.len() == 1 && disk[&first].len() == survivors.len() {
            return;
        }
        // Publish each needed record before retiring its source.
        if !survivors.is_empty() {
            world.create(&survivors);
        }
        for segment in cohort {
            world.remove(segment);
        }
    }

    pub fn step(&mut self, id: u64, event: Event, world: &mut dyn World) -> Reply {
        if !self.seen.insert(id) {
            return Reply::Idle;
        }
        match event {
            Event::Put { key, value } => world.append(&key, Some(&value)),
            Event::Delete { key } => world.append(&key, None),
            Event::OpenReader { reader } => return self.open(reader, world),
            Event::ReadKey { reader, key } => return self.read(reader, &key, world),
            Event::CloseReader { reader } => {
                self.readers.remove(&reader);
            }
            Event::Rotate => world.rotate(),
            Event::CompactTick => self.compact(world),
            Event::Clock { now } => {
                self.now = now;
                // Elapsed time avoids overflow in last_activity + lease_ticks.
                self.readers
                    .retain(|_, r| now - r.last_activity < self.lease_ticks);
            }
        }
        Reply::Idle
    }
}
