// B: a single owner commits immutable commands. Reconstruct exceptions,
// plans and conflicts from the event stream, never from a rendered view.
mod date;
mod wire;
use date::Day;
use std::collections::HashMap;
use std::fs::{self, File};
use std::io::{self, Write};
use std::path::Path;
use std::sync::mpsc::{channel, Sender};
use wire::{Change, Command, Reply, Row};

struct Edit {
    original: Day,
    change: Change,
}

impl Edit {
    fn covers(&self, slot: Day) -> bool {
        self.original == slot || (self.original < slot && matches!(self.change, Change::Future(..)))
    }
    fn overlaps(&self, other: &Edit) -> bool {
        self.covers(other.original) || other.covers(self.original)
    }
}

struct Series {
    originals: Vec<Day>,
    title: String,
    log: Vec<Edit>,
}

impl Series {
    fn view(&self, from: Day, until: Day) -> Vec<Row> {
        let mut rows = vec![];
        for &slot in &self.originals {
            let mut plan = (slot, &self.title);
            let mut exception = None;
            for event in &self.log {
                if !event.covers(slot) {
                    continue;
                }
                match &event.change {
                    Change::Future(day, title) => {
                        plan = (Day(slot.0 + day.0 - event.original.0), title)
                    }
                    Change::One(day, title) => exception = Some(Some((*day, title))),
                    Change::Cancel => exception = Some(None),
                    Change::Reset => exception = None,
                }
            }
            if let Some((day, title)) = exception.unwrap_or(Some(plan)) {
                if (from..until).contains(&day) {
                    rows.push((slot, day, title.clone()));
                }
            }
        }
        rows
    }
}

type Catalog = HashMap<String, Series>;

fn commit(dir: &Path, index: usize, command: &str) -> io::Result<()> {
    let draft = dir.join("writing");
    let mut file = File::create(&draft)?;
    file.write_all(command.as_bytes())?;
    file.sync_all()?;
    fs::rename(draft, dir.join(index.to_string()))?;
    File::open(dir)?.sync_all()
}

fn process(all: &mut Catalog, line: &str, save: impl FnOnce() -> io::Result<()>) -> Reply {
    let (id, cmd) = wire::parse(line)?;
    match cmd {
        Command::Create(originals, title) => {
            if all.contains_key(id) {
                return None;
            }
            save().ok()?;
            all.insert(
                id.to_owned(),
                Series {
                    originals,
                    title,
                    log: vec![],
                },
            );
            Some((1, vec![]))
        }
        Command::View(from, until) => {
            let s = all.get(id)?;
            Some((s.log.len() + 1, s.view(from, until)))
        }
        Command::Edit(base, original, change) => {
            let s = all.get_mut(id)?;
            if let Change::Future(start, _) = &change {
                s.originals.last()?.shifted(start.0 - original.0)?;
            }
            let edit = Edit { original, change };
            let newer = s.log.get(base.checked_sub(1)?..)?;
            if !s.originals.contains(&original) || newer.iter().any(|other| edit.overlaps(other)) {
                return None;
            }
            save().ok()?;
            s.log.push(edit);
            Some((s.log.len() + 1, vec![]))
        }
    }
}

fn main() {
    let dir = wire::directory();
    let mut next = 1;
    let mut all = Catalog::new();
    while dir.join(next.to_string()).exists() {
        let line = fs::read_to_string(dir.join(next.to_string())).expect("committed record");
        process(&mut all, &line, || Ok(())).expect("replay");
        next += 1;
    }
    let (tx, rx) = channel::<(String, Sender<Reply>)>();
    std::thread::spawn(move || {
        for (line, reply) in rx {
            let result = process(&mut all, &line, || {
                commit(&dir, next, &line)?;
                next += 1;
                Ok(())
            });
            let _ = reply.send(result);
        }
    });
    wire::serve(move |line| {
        let (reply, wait) = channel();
        tx.send((line.to_owned(), reply)).ok()?;
        wait.recv().ok()?
    });
}
