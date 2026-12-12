// Eager cache of the whole playable prefix that fits. Recompute demand after
// every event, starting from the stable occurrence, not its queue index.
pub mod contract;
use contract::{Deck, Device, Event, Item};
use std::collections::{BTreeMap, HashSet};

#[derive(Default)]
pub struct Player {
    order: Vec<Item>,
    cursor: Option<u64>,
    blocked: HashSet<u64>,
    owners: BTreeMap<Deck, u64>,
    ready: HashSet<Deck>,
    playing: Option<Deck>,
    paused: bool,
    tick: u64,
    waiting_since: u64,
    wait: u64,
}

impl Player {
    pub fn new(patience: u64) -> Self {
        Self {
            wait: patience,
            ..Self::default()
        }
    }

    pub fn handle(&mut self, event: Event, audio: &mut dyn Device) {
        let old = self.cursor;
        let mut advance = false;
        let mut retire = None;
        match event {
            Event::Edit(list) => {
                if let Some(cur) = old {
                    self.cursor = self
                        .order
                        .iter()
                        .skip_while(|item| item.id != cur)
                        .find(|item| list.contains(item) && !self.blocked.contains(&item.id))
                        .map(|item| item.id);
                }
                self.order = list;
            }
            Event::Jump(entry) => {
                self.cursor = Some(entry);
                self.blocked.remove(&entry);
                self.waiting_since = self.tick;
                retire = self.playing;
            }
            Event::Pause(value) => {
                if let Some(deck) = self.playing {
                    if self.paused != value {
                        audio.pause(deck, value);
                    }
                }
                self.paused = value;
            }
            Event::Stop => {
                self.cursor = None;
                self.paused = false;
            }
            Event::Ready(d) => {
                if self.owners.contains_key(&d) {
                    self.ready.insert(d);
                }
            }
            Event::Failed(d) => {
                if let Some(&id) = self.owners.get(&d) {
                    self.blocked.insert(id);
                    advance = Some(id) == old;
                }
            }
            Event::Ended(d) => advance = Some(d) == self.playing,
            Event::Tick(now) => {
                self.tick = now;
                if let Some(id) = old {
                    if now - self.waiting_since >= self.wait
                        && !self.ready.iter().any(|d| self.owners.get(d) == Some(&id))
                    {
                        self.blocked.insert(id);
                        advance = true;
                    }
                }
            }
        }
        if advance {
            self.cursor = self
                .order
                .iter()
                .skip_while(|item| Some(item.id) != old)
                .skip(1)
                .find(|item| !self.blocked.contains(&item.id))
                .map(|item| item.id);
        }
        if self.cursor != old {
            retire = self.playing;
            self.waiting_since = self.tick;
        }
        let wanted: Vec<_> = self
            .order
            .iter()
            .skip_while(|item| Some(item.id) != self.cursor)
            .filter(|item| !self.blocked.contains(&item.id))
            .take(audio.capacity())
            .copied()
            .collect();
        self.owners.retain(|d, id| {
            if Some(*d) != retire && wanted.iter().any(|item| item.id == *id) {
                return true;
            }
            audio.release(*d);
            self.ready.remove(d);
            if Some(*d) == self.playing {
                self.playing = None;
            }
            false
        });
        for item in wanted {
            if !self.owners.values().any(|id| *id == item.id) {
                self.owners.insert(audio.prepare(item), item.id);
            }
        }
        if self.playing.is_none() && !self.paused {
            if let Some((&d, _)) = self
                .owners
                .iter()
                .find(|(d, id)| Some(**id) == self.cursor && self.ready.contains(d))
            {
                audio.start(d);
                self.playing = Some(d);
            }
        }
    }
}
