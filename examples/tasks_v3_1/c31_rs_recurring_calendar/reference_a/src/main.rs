// A: materialize each original slot. Persist each series as one replaceable image.
mod date;
mod wire;
use date::Day;
use std::fs::{self, File};
use std::io::{self, Write};
use std::path::Path;
use std::sync::Mutex;
use wire::{Change, Command, Reply, Row};

struct Slot {
    original: Day,
    plan: (Day, String),
    exception: Option<Exception>,
    last_edit: usize,
}
enum Exception {
    Hidden,
    Moved(Day, String),
}

struct Calendar {
    revision: usize,
    slots: Vec<Slot>,
}

impl Calendar {
    fn load(path: &Path) -> Option<Self> {
        let image = fs::read_to_string(path).ok()?;
        let mut lines = image.lines();
        let revision = lines.next()?.parse().ok()?;
        let mut slots = vec![];
        for line in lines {
            let mut cols = line.split('\t');
            let original = Day::parse(cols.next()?)?;
            let plan = (Day::parse(cols.next()?)?, cols.next()?.to_owned());
            let last_edit = cols.next()?.parse().ok()?;
            let exception = match cols.next() {
                Some("hidden") => Some(Exception::Hidden),
                Some(day) => Some(Exception::Moved(Day::parse(day)?, cols.next()?.to_owned())),
                None => None,
            };
            slots.push(Slot {
                original,
                plan,
                last_edit,
                exception,
            });
        }
        Some(Self { revision, slots })
    }

    fn save(&self, path: &Path) -> io::Result<()> {
        let tmp = path.with_extension("stage");
        let mut data = format!("{}\n", self.revision);
        for s in &self.slots {
            data.push_str(&format!(
                "{}\t{}\t{}\t{}",
                s.original, s.plan.0, s.plan.1, s.last_edit
            ));
            match &s.exception {
                Some(Exception::Hidden) => data.push_str("\thidden"),
                Some(Exception::Moved(day, title)) => data.push_str(&format!("\t{day}\t{title}")),
                None => (),
            }
            data.push('\n');
        }
        let mut file = File::create(&tmp)?;
        file.write_all(data.as_bytes())?;
        file.sync_all()?;
        fs::rename(tmp, path)?;
        File::open(path.parent().unwrap())?.sync_all()
    }

    fn visible(&self, from: Day, until: Day) -> Vec<Row> {
        self.slots
            .iter()
            .filter_map(|s| {
                let (day, title) = match &s.exception {
                    Some(Exception::Hidden) => return None,
                    Some(Exception::Moved(day, title)) => (*day, title),
                    None => (s.plan.0, &s.plan.1),
                };
                (from..until)
                    .contains(&day)
                    .then(|| (s.original, day, title.clone()))
            })
            .collect()
    }

    fn edit(&mut self, base: usize, key: Day, change: Change) -> Option<()> {
        if base == 0 || base > self.revision {
            return None;
        }
        let first = self.slots.binary_search_by_key(&key, |s| s.original).ok()?;
        let end = if matches!(change, Change::Future(..)) {
            self.slots.len()
        } else {
            first + 1
        };
        let affected = &mut self.slots[first..end];
        if affected.iter().any(|s| s.last_edit > base) {
            return None;
        }
        self.revision += 1;
        for s in affected {
            s.last_edit = self.revision;
            match &change {
                Change::Cancel => s.exception = Some(Exception::Hidden),
                Change::Reset => s.exception = None,
                Change::One(day, title) => {
                    s.exception = Some(Exception::Moved(*day, title.clone()))
                }
                Change::Future(day, title) => {
                    s.plan = (s.original.shifted(day.0 - key.0)?, title.clone());
                }
            }
        }
        Some(())
    }
}

fn run(path: &Path, cmd: Command) -> Reply {
    let cal = match cmd {
        Command::Create(days, title) => {
            if path.exists() {
                return None;
            }
            let slots = days
                .into_iter()
                .map(|original| Slot {
                    original,
                    plan: (original, title.clone()),
                    exception: None,
                    last_edit: 1,
                })
                .collect();
            Calendar { revision: 1, slots }
        }
        Command::Edit(base, slot, change) => {
            let mut cal = Calendar::load(path)?;
            cal.edit(base, slot, change)?;
            cal
        }
        Command::View(from, until) => {
            let cal = Calendar::load(path)?;
            return Some((cal.revision, cal.visible(from, until)));
        }
    };
    cal.save(path).ok()?;
    Some((cal.revision, vec![]))
}

fn main() {
    let dir = wire::directory();
    let commit = Mutex::new(());
    wire::serve(move |line| {
        let (id, cmd) = wire::parse(line)?;
        let file: String = id.bytes().map(|c| format!("{c:02x}")).collect();
        let _guard = commit.lock().ok()?;
        run(&dir.join(file), cmd)
    });
}
