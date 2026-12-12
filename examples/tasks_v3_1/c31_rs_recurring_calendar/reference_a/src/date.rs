// All-day dates only: no time zone or daylight-saving conversions.
use std::fmt;

#[derive(Clone, Copy, Debug, Eq, Ord, PartialEq, PartialOrd)]
pub struct Day(pub i32);

fn month_len(y: i32, m: i32) -> i32 {
    match m {
        2 if y % 4 == 0 && (y % 100 != 0 || y % 400 == 0) => 29,
        2 => 28,
        4 | 6 | 9 | 11 => 30,
        _ => 31,
    }
}

fn jan(y: i32) -> i32 {
    let n = y - 1;
    n * 365 + n / 4 - n / 100 + n / 400
}

impl Day {
    pub fn parse(s: &str) -> Option<Self> {
        if s.len() != 10
            || s.as_bytes()[4] != b'-'
            || s.as_bytes()[7] != b'-'
            || !s.bytes().all(|c| c.is_ascii_digit() || c == b'-')
        {
            return None;
        }
        let mut parts = s.split('-');
        let y: i32 = parts.next()?.parse().ok()?;
        let m: i32 = parts.next()?.parse().ok()?;
        let d: i32 = parts.next()?.parse().ok()?;
        if parts.next().is_some()
            || !(1..=9999).contains(&y)
            || !(1..=12).contains(&m)
            || !(1..=month_len(y, m)).contains(&d)
        {
            return None;
        }
        let offset: i32 = (1..m).map(|n| month_len(y, n)).sum();
        Some(Self(jan(y) + offset + d - 1))
    }

    pub fn shifted(self, delta: i32) -> Option<Self> {
        let n = self.0 + delta;
        (0..jan(10000)).contains(&n).then_some(Self(n))
    }

    fn parts(self) -> (i32, i32, i32) {
        let mut y = self.0.div_euclid(365) + 1;
        while jan(y) > self.0 {
            y -= 1;
        }
        let mut m = 1;
        let mut d = self.0 - jan(y) + 1;
        while d > month_len(y, m) {
            d -= month_len(y, m);
            m += 1;
        }
        (y, m, d)
    }

    pub fn series(self, cadence: &str, count: usize) -> Option<Vec<Day>> {
        if !(1..=1024).contains(&count) || !matches!(cadence, "DAILY" | "WEEKLY" | "MONTHLY") {
            return None;
        }
        let mut days = vec![self];
        let (mut y, mut m, d) = self.parts();
        while days.len() < count {
            let next = match cadence {
                "DAILY" => days.last()?.0 + 1,
                "WEEKLY" => days.last()?.0 + 7,
                "MONTHLY" => {
                    m += 1;
                    if m == 13 {
                        m = 1;
                        y += 1;
                    }
                    if d > month_len(y, m) {
                        continue;
                    }
                    Day::parse(&format!("{y:04}-{m:02}-{d:02}"))?.0
                }
                _ => return None,
            };
            if next >= jan(10000) {
                return None;
            }
            days.push(Day(next));
        }
        Some(days)
    }
}

impl fmt::Display for Day {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let (y, m, d) = self.parts();
        write!(f, "{y:04}-{m:02}-{d:02}")
    }
}
