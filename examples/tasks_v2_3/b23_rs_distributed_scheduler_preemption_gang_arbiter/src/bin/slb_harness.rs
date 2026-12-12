//! Private std-only transport. No liveness, scheduling or filtering decisions here.
use slb_candidate::Scheduler;
use slb_candidate::contract::{Action, Event, Machine, Resources, WorkerReport};
use std::io::{self, BufRead, BufWriter, Write};
use std::str::FromStr;

fn invalid(what: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, what)
}

fn num<T: FromStr>(token: &str) -> io::Result<T> {
    token
        .parse()
        .map_err(|_| invalid("invalid numeric operand"))
}

fn machine(node: &str, incarnation: &str) -> io::Result<Machine> {
    Ok(Machine {
        node: num(node)?,
        incarnation: num(incarnation)?,
    })
}

fn resources(cpu: &str, gpu: &str) -> io::Result<Resources> {
    Ok(Resources {
        cpu: num(cpu)?,
        gpu: num(gpu)?,
    })
}

fn parse(line: &str) -> io::Result<Event> {
    // Exactly the ASCII command-string subset sent by ProcessSession.
    let command = line
        .strip_prefix("{\"cmd\":\"")
        .and_then(|line| line.strip_suffix("\"}"))
        .ok_or_else(|| invalid("expected ASCII cmd envelope"))?;
    let fields: Vec<_> = command.split_ascii_whitespace().collect();
    Ok(match fields.as_slice() {
        ["join", n, e, cpu, gpu] => Event::Join {
            machine: machine(n, e)?,
            capacity: resources(cpu, gpu)?,
        },
        ["beat", n, e, t] => Event::Heartbeat {
            machine: machine(n, e)?,
            observed_at: num(t)?,
        },
        ["submit", j, w, cpu, gpu, p] => Event::Submit {
            job: num(j)?,
            width: num(w)?,
            worker: resources(cpu, gpu)?,
            priority: num(p)?,
        },
        ["clock", t] => Event::Clock { now: num(t)? },
        [kind @ ("finished" | "released"), j, a, n, e] => Event::Report {
            job: num(j)?,
            attempt: num(a)?,
            machine: machine(n, e)?,
            report: if *kind == "finished" {
                WorkerReport::Finished
            } else {
                WorkerReport::Released
            },
        },
        _ => return Err(invalid("unknown event or wrong number of operands")),
    })
}

fn respond(out: &mut impl Write, actions: Vec<Action>) -> io::Result<()> {
    out.write_all(b"{\"actions\":[")?;
    for (i, action) in actions.into_iter().enumerate() {
        if i != 0 {
            out.write_all(b",")?;
        }
        match action {
            Action::Launch {
                job,
                attempt,
                machines,
            } => {
                write!(out, "[\"launch\",{job},{attempt},[")?;
                for (j, m) in machines.iter().enumerate() {
                    if j != 0 {
                        out.write_all(b",")?;
                    }
                    write!(out, "[{},{}]", m.node, m.incarnation)?;
                }
                out.write_all(b"]]")?;
            }
            Action::Checkpoint { job, attempt } => write!(out, "[\"checkpoint\",{job},{attempt}]")?,
            Action::Fence { job, attempt } => write!(out, "[\"fence\",{job},{attempt}]")?,
            Action::Complete { job, attempt } => write!(out, "[\"complete\",{job},{attempt}]")?,
        }
    }
    out.write_all(b"]}\n")?;
    out.flush()
}

fn main() -> io::Result<()> {
    let mut scheduler = Scheduler::default();
    let mut out = BufWriter::new(io::stdout().lock());
    for line in io::stdin().lock().lines() {
        respond(&mut out, scheduler.step(parse(&line?)?))?;
    }
    Ok(())
}
