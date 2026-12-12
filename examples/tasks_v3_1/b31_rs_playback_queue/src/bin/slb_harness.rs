//! Private transport. Record physical calls in order, without ranking prefetch choices.
use slb_candidate::{
    Player,
    contract::{Deck, Device, Event, Item},
};
use std::io::{self, BufRead, Write};

struct Recorder {
    capacity: usize,
    serial: u64,
    effects: Vec<String>,
}

impl Device for Recorder {
    fn capacity(&self) -> usize {
        self.capacity
    }

    fn prepare(&mut self, item: Item) -> Deck {
        self.serial = self.serial.wrapping_add(0x9e3779b97f4a7c15);
        let deck = self.serial.rotate_left(29);
        self.effects
            .push(format!("[0,{deck},{},{}]", item.id, item.song));
        deck
    }

    fn start(&mut self, deck: Deck) {
        self.effects.push(format!("[1,{deck}]"));
    }

    fn pause(&mut self, deck: Deck, paused: bool) {
        self.effects.push(format!("[2,{deck},{paused}]"));
    }

    fn release(&mut self, deck: Deck) {
        self.effects.push(format!("[3,{deck}]"));
    }
}

fn main() -> io::Result<()> {
    let mut out = io::stdout().lock();
    let mut session = None;
    for line in io::stdin().lock().lines() {
        // Only unsigned integers cross the wire, without any string interpolation.
        let line = line?;
        let data: Vec<u64> = line
            .split(|ch: char| !ch.is_ascii_digit())
            .filter(|s| !s.is_empty())
            .map(|s| s.parse().unwrap())
            .collect();
        if let [0, capacity, patience, serial] = data[..] {
            session = Some((
                Player::new(patience),
                Recorder {
                    capacity: capacity as usize,
                    serial,
                    effects: Vec::new(),
                },
            ));
        }
        let (player, device) = session.as_mut().unwrap();
        let event = match data.as_slice() {
            [0, ..] => None,
            [1, items @ ..] => Some(Event::Edit(
                items
                    .chunks_exact(2)
                    .map(|a| Item {
                        id: a[0],
                        song: a[1],
                    })
                    .collect(),
            )),
            [2, id] => Some(Event::Jump(*id)),
            [3, held] => Some(Event::Pause(*held != 0)),
            [4] => Some(Event::Stop),
            [5, now] => Some(Event::Tick(*now)),
            [6, id] => Some(Event::Ready(*id)),
            [7, id] => Some(Event::Failed(*id)),
            [8, id] => Some(Event::Ended(*id)),
            _ => unreachable!(),
        };
        if let Some(event) = event {
            player.handle(event, device);
        }
        writeln!(out, "{{\"effects\":[{}]}}", device.effects.join(","))?;
        out.flush()?;
        device.effects.clear();
    }
    Ok(())
}
