//! A log index with exact snapshot locators and reference-counted file pins.
pub mod contract;

use contract::{Event, Reader, Record, Reply, Segment, World};
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

#[derive(Clone, Copy)]
struct Locator {
    file: Segment,
    version: u64,
}

struct Placement {
    file: Segment,
    live: bool,
}

struct Snapshot {
    values: HashMap<String, Locator>,
    pins: Vec<Segment>,
    last_activity: u64,
}

pub struct Compactor {
    lease_ticks: u64,
    now: u64,
    seen: HashSet<u64>,
    snapshots: HashMap<Reader, Snapshot>,
    activity: BTreeSet<(u64, Reader)>,
    pins: HashMap<Segment, usize>,
    // Once the head is indexed, each resident version has one placement.
    // The last entry is current; older entries track tombstone dependencies.
    history: HashMap<String, BTreeMap<u64, Placement>>,
    indexed_through: u64,
    head_dirty: bool,
    // Only sealed files have an age, and only unpinned ones enter the queue.
    // Age is independent of the IDs issued by the World.
    seal_age: u128,
    sealed: HashMap<Segment, u128>,
    eligible: BTreeSet<(u128, Segment)>,
}

impl Compactor {
    pub fn new(lease_ticks: u64) -> Self {
        Self {
            lease_ticks,
            now: 0,
            seen: HashSet::new(),
            snapshots: HashMap::new(),
            activity: BTreeSet::new(),
            pins: HashMap::new(),
            history: HashMap::new(),
            indexed_through: 0,
            head_dirty: false,
            seal_age: 0,
            sealed: HashMap::new(),
            eligible: BTreeSet::new(),
        }
    }

    pub fn step(&mut self, id: u64, event: Event, world: &mut dyn World) -> Reply {
        if !self.seen.insert(id) {
            return Reply::Idle;
        }

        match event {
            Event::Put { key, value } => self.append(&key, Some(&value), world),
            Event::Delete { key } => self.append(&key, None, world),
            Event::OpenReader { reader } => {
                self.refresh_head(world);
                return self.open(reader);
            }
            Event::ReadKey { reader, key } => return self.read(reader, &key, world),
            Event::CloseReader { reader } => self.close(reader),
            Event::Rotate => {
                self.refresh_head(world);
                let old_head = world.head();
                world.rotate();
                if world.head() != old_head {
                    self.seal(old_head);
                }
            }
            Event::CompactTick => self.compact(world),
            Event::Clock { now } => {
                self.now = now;
                while let Some(&(at, reader)) = self.activity.first() {
                    // Subtraction avoids overflowing a computed deadline.
                    if self.now - at < self.lease_ticks {
                        break;
                    }
                    self.close(reader);
                }
            }
        }
        Reply::Idle
    }

    fn append(&mut self, key: &str, value: Option<&str>, world: &mut dyn World) {
        world.append(key, value);
        self.head_dirty = true;
    }

    fn refresh_head(&mut self, world: &dyn World) {
        if !self.head_dirty {
            return;
        }
        // Append does not return the assigned version. Amortize the bridge
        // read by ingesting new head records just before they are needed.
        let file = world.head();
        let before = self.indexed_through;
        for record in world.records(file) {
            if record.version > before {
                self.indexed_through = self.indexed_through.max(record.version);
                self.index(file, record);
            }
        }
        self.head_dirty = false;
    }

    fn index(&mut self, file: Segment, record: Record) {
        self.history.entry(record.key).or_default().insert(
            record.version,
            Placement {
                file,
                live: record.value.is_some(),
            },
        );
    }

    fn open(&mut self, reader: Reader) -> Reply {
        let mut values = HashMap::new();
        let mut files = BTreeSet::new();
        for (key, versions) in &self.history {
            if let Some((&version, placement)) = versions.last_key_value() {
                if placement.live {
                    let file = placement.file;
                    values.insert(key.clone(), Locator { file, version });
                    files.insert(file);
                }
            }
        }
        let files: Vec<_> = files.into_iter().collect();
        // A zero-length lease expires at the instant of the open.
        if self.lease_ticks != 0 {
            for &file in &files {
                let count = self.pins.entry(file).or_default();
                if *count == 0 {
                    if let Some(&age) = self.sealed.get(&file) {
                        self.eligible.remove(&(age, file));
                    }
                }
                *count += 1;
            }
            self.activity.insert((self.now, reader));
            self.snapshots.insert(
                reader,
                Snapshot {
                    values,
                    pins: files.clone(),
                    last_activity: self.now,
                },
            );
        }
        Reply::Opened(files)
    }

    fn read(&mut self, reader: Reader, key: &str, world: &dyn World) -> Reply {
        let Some(snapshot) = self.snapshots.get_mut(&reader) else {
            return Reply::Gone;
        };
        self.activity.remove(&(snapshot.last_activity, reader));
        snapshot.last_activity = self.now;
        self.activity.insert((self.now, reader));
        let value = snapshot.values.get(key).and_then(|locator| {
            world
                .records(locator.file)
                .into_iter()
                .find(|r| r.version == locator.version)
                .expect("a pinned snapshot version must remain resident")
                .value
        });
        Reply::Value(value)
    }

    fn close(&mut self, reader: Reader) {
        let Some(snapshot) = self.snapshots.remove(&reader) else {
            return;
        };
        self.activity.remove(&(snapshot.last_activity, reader));
        for file in snapshot.pins {
            let count = self.pins.get_mut(&file).expect("missing snapshot pin");
            *count -= 1;
            if *count == 0 {
                self.pins.remove(&file);
                if let Some(&age) = self.sealed.get(&file) {
                    self.eligible.insert((age, file));
                }
            }
        }
    }

    fn seal(&mut self, file: Segment) {
        let age = self.seal_age;
        self.seal_age += 1;
        self.sealed.insert(file, age);
        if !self.pins.contains_key(&file) {
            self.eligible.insert((age, file));
        }
    }

    fn needed(&self, record: &Record, victim: Segment, partner: Option<Segment>) -> bool {
        let versions = &self.history[&record.key];
        let latest = versions
            .last_key_value()
            .expect("history must contain this record");
        if *latest.0 != record.version {
            return false;
        }
        // No older record in either input will be copied. Outside the inputs,
        // only the newest surviving record can be exposed by dropping a tombstone.
        latest.1.live
            || versions
                .values()
                .rev()
                .find(|placement| placement.file != victim && Some(placement.file) != partner)
                .is_some_and(|placement| placement.live)
    }

    fn compact(&mut self, world: &mut dyn World) {
        if self.eligible.is_empty() {
            return;
        }
        self.refresh_head(world);
        let mut queue = self.eligible.iter();
        let Some(&(_, victim)) = queue.next() else {
            return;
        };
        let records = world.records(victim);
        // A wholly obsolete victim costs no writes. Otherwise, if the queue
        // has another file, merge the pair rather than replacing like for like.
        // With two or more eligible files this always reduces their count.
        // A fresh output goes to the back, so older eligible files get served.
        let partner = queue
            .next()
            .filter(|_| records.iter().any(|r| self.needed(r, victim, None)))
            .map(|&(_, file)| file);
        let mut inputs = vec![(victim, records)];
        if let Some(file) = partner {
            inputs.push((file, world.records(file)));
        }
        let kept: Vec<_> = inputs
            .iter()
            .flat_map(|(_, records)| records)
            .filter(|r| self.needed(r, victim, partner))
            .cloned()
            .collect();
        if partner.is_none() && kept.len() == inputs[0].1.len() {
            return;
        }

        // Publish copies first, then retire the inputs and their locators.
        let output = (!kept.is_empty()).then(|| world.create(&kept));
        for (file, records) in inputs {
            world.remove(file);
            let age = self.sealed.remove(&file).expect("victim must be sealed");
            self.eligible.remove(&(age, file));
            for record in records {
                let versions = self
                    .history
                    .get_mut(&record.key)
                    .expect("victim must be indexed");
                versions.remove(&record.version);
                if versions.is_empty() {
                    self.history.remove(&record.key);
                }
            }
        }
        if let Some(file) = output {
            self.seal(file);
            for record in kept {
                self.index(file, record);
            }
        }
    }
}
