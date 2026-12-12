//! Client events and the executor/artifact-store boundary. No scheduling policy.
pub type Node = u64;
pub type Request = u64;
pub type Job = u64;
pub type Artifact = u64;

#[derive(Debug)]
pub enum Event {
    Source {
        node: Node,
        digest: u64,
    },
    Rule {
        node: Node,
        recipe: u64,
        deps: Vec<Node>,
    },
    Build {
        request: Request,
        target: Node,
    },
    Cancel {
        request: Request,
    },
    Finished {
        job: Job,
        artifact: Artifact,
    },
    Collect,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Input {
    Source(u64),
    Artifact(Artifact),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum EditError {
    Cycle,
    KindConflict,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Outcome {
    Ready(Artifact),
    Unavailable,
    Cancelled,
}

#[derive(Debug, Default)]
pub struct Reply {
    pub rejected: Option<EditError>,
    pub outcomes: Vec<(Request, Outcome)>,
}

pub trait World {
    fn launch(&mut self, node: Node, recipe: u64, inputs: &[(Node, Input)]) -> Job;
    fn abort(&mut self, job: Job);
    fn artifacts(&self) -> Vec<Artifact>;
    fn remove(&mut self, artifact: Artifact);
}
