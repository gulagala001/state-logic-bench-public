// One TCP exchange per connection. Each line is UTF-8, LF-terminated;
// columns below are TAB separated. IDs are 1..100 ASCII letters/digits/-/_, titles
// are nonempty and have no tabs or line breaks. Dates: YYYY-MM-DD (years 0001..9999).
// PING                                 -> OK 0
// CREATE id first cadence count title  -> OK revision   (1..1024 slots)
// ONE    id revision original date title
// FUTURE id revision original date title
// CANCEL id revision original
// RESET  id revision original
// VIEW   id from until                 -> OK revision then, in any order,
//                                         original date title (one row per instance)
// All mutations reply OK revision on success. Rejections reply ERR with
// an optional explanation. End EVERY response with a line containing only ".".
use super::date::Day;
use std::io::{BufRead, BufReader, Write};
use std::net::TcpListener;
use std::path::PathBuf;
use std::sync::Arc;

pub type Row = (Day, Day, String);
pub type Reply = Option<(usize, Vec<Row>)>;

pub enum Command {
    Create(Vec<Day>, String),
    View(Day, Day),
    Edit(usize, Day, Change),
}

#[derive(Clone)]
pub enum Change {
    One(Day, String),
    Future(Day, String),
    Cancel,
    Reset,
}

pub fn parse(line: &str) -> Option<(&str, Command)> {
    let fields: Vec<_> = line.split('\t').collect();
    let id = *fields.get(1)?;
    if id.is_empty()
        || id.len() > 100
        || !id
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"-_".contains(&c))
    {
        return None;
    }
    let cmd = match fields.as_slice() {
        ["CREATE", _, first, cadence, count, title] if !title.is_empty() => Command::Create(
            Day::parse(first)?.series(cadence, count.parse().ok()?)?,
            title.to_string(),
        ),
        ["VIEW", _, from, until] => Command::View(Day::parse(from)?, Day::parse(until)?),
        [op, _, rev, original, rest @ ..] => {
            let change = match (*op, rest) {
                ("ONE", [date, title]) if !title.is_empty() => {
                    Change::One(Day::parse(date)?, title.to_string())
                }
                ("FUTURE", [date, title]) if !title.is_empty() => {
                    Change::Future(Day::parse(date)?, title.to_string())
                }
                ("CANCEL", []) => Change::Cancel,
                ("RESET", []) => Change::Reset,
                _ => return None,
            };
            Command::Edit(rev.parse().ok()?, Day::parse(original)?, change)
        }
        _ => return None,
    };
    Some((id, cmd))
}

fn arg(key: &str) -> String {
    std::env::args().skip_while(|s| s != key).nth(1).expect(key)
}

pub fn directory() -> PathBuf {
    arg("--data-dir").into()
}

pub fn serve(handle: impl Fn(&str) -> Reply + Send + Sync + 'static) {
    let handle = Arc::new(handle);
    let listener = TcpListener::bind(("127.0.0.1", arg("--port").parse::<u16>().unwrap())).unwrap();
    for mut client in listener.incoming().flatten() {
        let handle = handle.clone();
        std::thread::spawn(move || {
            let mut line = String::new();
            if BufReader::new(&client).read_line(&mut line).is_err() {
                return;
            }
            let Some(request) = line.strip_suffix('\n') else {
                return;
            };
            let reply = if request == "PING" {
                Some((0, vec![]))
            } else {
                handle(request)
            };
            let mut body = String::new();
            if let Some((revision, rows)) = reply {
                body.push_str(&format!("OK\t{revision}\n"));
                for (slot, day, title) in rows {
                    body.push_str(&format!("{slot}\t{day}\t{title}\n"));
                }
            } else {
                body.push_str("ERR\n");
            }
            body.push_str(".\n");
            let _ = client.write_all(body.as_bytes());
        });
    }
}
