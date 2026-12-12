// Sliding two-deck pipeline. Preload only when the foreground has started.
pub mod contract;
use contract::{Deck, Device, Event, Item};
use std::collections::BTreeSet;

struct Slot {
    entry: u64,
    deck: Deck,
    ready: bool,
}

pub struct Player {
    list: Vec<Item>,
    target: Option<u64>,
    bad: BTreeSet<u64>,
    selected: Option<Slot>,
    warm: Option<Slot>,
    started: bool,
    hold: bool,
    now: u64,
    since: u64,
    patience: u64,
}

impl Player {
    pub fn new(patience: u64) -> Self {
        Self {
            list: vec![],
            target: None,
            bad: BTreeSet::new(),
            selected: None,
            warm: None,
            started: false,
            hold: false,
            now: 0,
            since: 0,
            patience,
        }
    }

    fn after(&self, live: &[Item]) -> Option<u64> {
        let pos = self.list.iter().position(|it| Some(it.id) == self.target)?;
        self.list[pos + 1..]
            .iter()
            .find(|it| !self.bad.contains(&it.id) && live.contains(it))
            .map(|it| it.id)
    }

    fn select(&mut self, target: Option<u64>, device: &mut dyn Device) {
        if self.started {
            device.release(self.selected.take().unwrap().deck);
            self.started = false;
        }
        self.target = target;
        self.since = self.now;
    }

    pub fn handle(&mut self, event: Event, device: &mut dyn Device) {
        match event {
            Event::Edit(order) => {
                if self.target.is_some() && !order.iter().any(|it| Some(it.id) == self.target) {
                    self.select(self.after(&order), device);
                }
                self.list = order;
            }
            Event::Jump(id) => {
                self.bad.remove(&id);
                self.select(Some(id), device);
            }
            Event::Stop => {
                self.select(None, device);
                self.hold = false;
            }
            Event::Pause(value) => {
                if self.started && self.hold != value {
                    device.pause(self.selected.as_ref().unwrap().deck, value);
                }
                self.hold = value;
            }
            Event::Tick(now) => {
                self.now = now;
                if now - self.since >= self.patience
                    && self.selected.as_ref().is_some_and(|s| !s.ready)
                {
                    self.bad.insert(self.target.unwrap());
                    self.select(self.after(&self.list), device);
                }
            }
            Event::Ready(d) => {
                for slot in [&mut self.selected, &mut self.warm].into_iter().flatten() {
                    if slot.deck == d {
                        slot.ready = true;
                    }
                }
            }
            Event::Ended(d) | Event::Failed(d) => {
                if self.selected.as_ref().is_some_and(|s| s.deck == d) {
                    if matches!(event, Event::Failed(_)) {
                        self.bad.insert(self.target.unwrap());
                    }
                    self.select(self.after(&self.list), device);
                } else if self.warm.as_ref().is_some_and(|s| s.deck == d) {
                    self.bad.insert(self.warm.take().unwrap().entry);
                    device.release(d);
                }
            }
        }
        let next = self.after(&self.list);
        // Transfers can also go backwards: a jump may demote a pending selection.
        if self
            .warm
            .as_ref()
            .is_some_and(|s| Some(s.entry) == self.target)
            || self
                .selected
                .as_ref()
                .is_some_and(|s| Some(s.entry) == next)
        {
            std::mem::swap(&mut self.selected, &mut self.warm);
        }
        for (slot, wanted) in [(&mut self.selected, self.target), (&mut self.warm, next)] {
            if slot.as_ref().is_some_and(|s| Some(s.entry) != wanted) {
                device.release(slot.take().unwrap().deck);
            }
        }
        let Some(id) = self.target else { return };
        let load = |entry, dev: &mut dyn Device| {
            let item = *self.list.iter().find(|it| it.id == entry).unwrap();
            Slot {
                entry,
                deck: dev.prepare(item),
                ready: false,
            }
        };
        let front = self.selected.get_or_insert_with(|| load(id, device));
        if front.ready && !self.hold && !self.started {
            device.start(front.deck);
            self.started = true;
        }
        if self.started && self.warm.is_none() {
            self.warm = next.map(|id| load(id, device));
        }
    }
}
