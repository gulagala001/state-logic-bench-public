mod date;
mod wire;
use std::collections::HashMap;
use std::sync::Mutex;
use wire::{Change, Command, Row};

fn main() {
    let _storage = wire::directory();
    let calendars = Mutex::new(HashMap::<String, (usize, Vec<Row>)>::new());
    wire::serve(move |request| {
        let (id, cmd) = wire::parse(request)?;
        let mut all = calendars.lock().ok()?;
        match cmd {
            Command::Create(slots, title) => {
                if all.contains_key(id) {
                    return None;
                }
                all.insert(
                    id.to_owned(),
                    (
                        1,
                        slots.into_iter().map(|d| (d, d, title.clone())).collect(),
                    ),
                );
                Some((1, vec![]))
            }
            Command::View(from, until) => {
                let (revision, items) = all.get(id)?;
                Some((
                    *revision,
                    items
                        .iter()
                        .filter(|(_, day, _)| (from..until).contains(day))
                        .cloned()
                        .collect(),
                ))
            }
            Command::Edit(base, original, change) => {
                let (revision, items) = all.get_mut(id)?;
                if *revision != base {
                    return None;
                }
                let index = items.iter().position(|item| item.0 == original)?;
                match change {
                    Change::One(date, title) => items[index] = (original, date, title),
                    Change::Cancel => {
                        items.remove(index);
                    }
                    Change::Future(date, title) => {
                        for item in &mut items[index..] {
                            item.1 = item.1.shifted(date.0 - original.0)?;
                            item.2 = title.clone();
                        }
                    }
                    Change::Reset => return None,
                }
                *revision += 1;
                Some((*revision, vec![]))
            }
        }
    });
}
