//! Private executor/store simulator. It observes effects, never schedules work.
use slb_candidate::{Engine, contract::*};
use std::collections::{BTreeMap, BTreeSet};
use std::io::{self, BufRead, Write};

#[derive(Default)]
struct Executor {
    next_job: Job,
    next_artifact: Artifact,
    running: BTreeSet<Job>,
    store: BTreeSet<Artifact>,
    deliveries: BTreeMap<Job, Artifact>,
    effects: Vec<String>,
    invalid: Vec<&'static str>,
}

impl Executor {
    fn delivery(&mut self, job: Job) -> Event {
        let artifact = *self.deliveries.entry(job).or_insert_with(|| {
            self.next_artifact += 1;
            if self.running.remove(&job) {
                self.store.insert(self.next_artifact);
            }
            self.next_artifact
        });
        Event::Finished { job, artifact }
    }
}

impl World for Executor {
    fn launch(&mut self, node: Node, recipe: u64, inputs: &[(Node, Input)]) -> Job {
        self.next_job += 1;
        let job = self.next_job;
        self.running.insert(job);
        let inputs: Vec<_> = inputs
            .iter()
            .map(|(dep, input)| match input {
                Input::Source(digest) => format!("[{dep},\"source\",{digest}]"),
                Input::Artifact(id) => {
                    if !self.store.contains(id) {
                        self.invalid.push("launch read a nonresident artifact");
                    }
                    format!("[{dep},\"artifact\",{id}]")
                }
            })
            .collect();
        self.effects.push(format!(
            "[\"launch\",{job},{node},{recipe},[{}]]",
            inputs.join(",")
        ));
        job
    }

    fn abort(&mut self, job: Job) {
        self.effects.push(format!("[\"abort\",{job}]"));
        if !self.running.remove(&job) {
            self.invalid.push("abort addressed a nonrunning job");
        }
    }

    fn artifacts(&self) -> Vec<Artifact> {
        self.store.iter().copied().collect()
    }

    fn remove(&mut self, artifact: Artifact) {
        self.effects.push(format!("[\"remove\",{artifact}]"));
        if !self.store.remove(&artifact) {
            self.invalid.push("remove addressed a nonresident artifact");
        }
    }
}

// The private NDJSON request grammar is exactly {"event":"verb integers..."}.
// It uses only ASCII tokens; no general JSON parser or library is needed.
fn invalid() -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, "invalid harness command")
}

fn parse(line: &str, world: &mut Executor) -> io::Result<Event> {
    let event = line
        .strip_prefix("{\"event\":\"")
        .and_then(|s| s.strip_suffix("\"}"))
        .ok_or_else(invalid)?;
    let mut words = event.split_ascii_whitespace();
    let command = words.next().ok_or_else(invalid)?;
    let args: Vec<u64> = words
        .map(|s| s.parse().map_err(|_| invalid()))
        .collect::<io::Result<_>>()?;
    match (command, args.as_slice()) {
        ("source", &[node, digest]) => Ok(Event::Source { node, digest }),
        ("rule", &[node, recipe, ref deps @ ..]) => Ok(Event::Rule {
            node,
            recipe,
            deps: deps.to_vec(),
        }),
        ("build", &[request, target]) => Ok(Event::Build { request, target }),
        ("cancel", &[request]) => Ok(Event::Cancel { request }),
        ("finish", &[job]) if job <= world.next_job && job > 0 => Ok(world.delivery(job)),
        ("collect", &[]) => Ok(Event::Collect),
        _ => Err(invalid()),
    }
}

fn main() -> io::Result<()> {
    let mut engine = Engine::new();
    let mut world = Executor::default();
    let mut out = io::BufWriter::new(io::stdout().lock());
    for line in io::stdin().lock().lines() {
        let event = parse(&line?, &mut world)?;
        let reply = engine.step(event, &mut world);
        let rejected = match reply.rejected {
            None => "null",
            Some(EditError::Cycle) => "\"cycle\"",
            Some(EditError::KindConflict) => "\"kind_conflict\"",
        };
        let outcomes: Vec<_> = reply
            .outcomes
            .iter()
            .map(|(id, outcome)| match outcome {
                Outcome::Ready(artifact) => format!("[{id},\"ready\",{artifact}]"),
                Outcome::Unavailable => format!("[{id},\"unavailable\"]"),
                Outcome::Cancelled => format!("[{id},\"cancelled\"]"),
            })
            .collect();
        writeln!(
            out,
            "{{\"rejected\":{rejected},\"outcomes\":[{}],\"effects\":[{}],\"violations\":{:?},\"resident\":{:?},\"running\":{:?}}}",
            outcomes.join(","),
            world.effects.join(","),
            world.invalid,
            world.artifacts(),
            world.running.iter().copied().collect::<Vec<_>>(),
        )?;
        out.flush()?;
        world.effects.clear();
        world.invalid.clear();
    }
    Ok(())
}
