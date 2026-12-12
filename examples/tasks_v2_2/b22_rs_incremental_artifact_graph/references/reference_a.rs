//! Push scheduler: reverse-edge invalidation and intrusive demand edges.
pub mod contract;
use contract::*;
use std::collections::{BTreeMap, BTreeSet};

type Key = (Node, u64);

#[derive(PartialEq, Eq)]
enum Definition {
    Source(u64),
    Rule(u64, Vec<Node>),
}

#[derive(Clone, Copy)]
enum Binding {
    Source(u64),
    Rule(Key),
}

type Plan = (u64, Vec<(Node, Binding)>);

enum State {
    Waiting,
    Running(Job),
    Ready(Artifact),
}

struct Cell {
    state: State,
    plan: Plan,
    consumers: BTreeSet<Key>,
    waiters: BTreeSet<Request>,
}

#[derive(Clone, Copy)]
enum Demand {
    Request(Request),
    Consumer(Key),
}

#[derive(Default)]
pub struct Engine {
    graph: BTreeMap<Node, Definition>,
    reverse: BTreeMap<Node, BTreeSet<Node>>,
    current: BTreeMap<Node, u64>,
    clock: u64,
    cells: BTreeMap<Key, Cell>,
    jobs: BTreeMap<Job, Key>,
    requests: BTreeMap<Request, Key>,
}

impl Engine {
    pub fn new() -> Self {
        Self::default()
    }

    fn edit(&mut self, node: Node, new: Definition, world: &mut dyn World) -> Option<EditError> {
        if let Some(old) = self.graph.get(&node) {
            if std::mem::discriminant(old) != std::mem::discriminant(&new) {
                return Some(EditError::KindConflict);
            }
            if old == &new {
                return None;
            }
        }
        if let Definition::Rule(_, deps) = &new {
            let mut stack = deps.clone();
            let mut seen = BTreeSet::new();
            while let Some(dep) = stack.pop() {
                if dep == node {
                    return Some(EditError::Cycle);
                }
                if seen.insert(dep)
                    && let Some(Definition::Rule(_, edges)) = self.graph.get(&dep)
                {
                    stack.extend(edges);
                }
            }
        }

        if let Some(Definition::Rule(_, old_deps)) = self.graph.remove(&node) {
            for dep in old_deps {
                let parents = self.reverse.get_mut(&dep).unwrap();
                parents.remove(&node);
                if parents.is_empty() {
                    self.reverse.remove(&dep);
                }
            }
        }
        if let Definition::Rule(_, deps) = &new {
            for &dep in deps {
                self.reverse.entry(dep).or_default().insert(node);
            }
        }
        self.graph.insert(node, new);
        self.clock += 1;
        let mut affected = vec![node];
        while let Some(id) = affected.pop() {
            if let Some(old) = self.current.insert(id, self.clock) {
                if old == self.clock {
                    continue;
                }
                self.prune((id, old), world);
            }
            if let Some(parents) = self.reverse.get(&id) {
                affected.extend(parents);
            }
        }
        None
    }

    // Resolve the whole closure before attaching any demand, so missing inputs
    // cannot leave work from a partly admitted request running.
    fn plan(&self, target: Key) -> Option<BTreeMap<Key, Plan>> {
        let mut stack = vec![target];
        let mut plan = BTreeMap::new();
        while let Some(key) = stack.pop() {
            if plan.contains_key(&key) {
                continue;
            }
            let Definition::Rule(recipe, deps) = self.graph.get(&key.0)? else {
                return None;
            };
            let mut bindings = Vec::new();
            for &dep in deps {
                let binding = match self.graph.get(&dep)? {
                    Definition::Source(digest) => Binding::Source(*digest),
                    Definition::Rule(..) => {
                        let child = (dep, self.current[&dep]);
                        stack.push(child);
                        Binding::Rule(child)
                    }
                };
                bindings.push((dep, binding));
            }
            plan.insert(key, (*recipe, bindings));
        }
        Some(plan)
    }

    fn attach(
        &mut self,
        key: Key,
        request: Request,
        plan: &BTreeMap<Key, Plan>,
        world: &mut dyn World,
    ) {
        let mut stack = vec![(key, Demand::Request(request))];
        let mut added = Vec::new();
        while let Some((key, demand)) = stack.pop() {
            let cell = self.cells.entry(key).or_insert_with(|| {
                let plan = plan[&key].clone();
                for (_, input) in &plan.1 {
                    if let Binding::Rule(dep) = input {
                        stack.push((*dep, Demand::Consumer(key)));
                    }
                }
                added.push(key);
                Cell {
                    state: State::Waiting,
                    plan,
                    consumers: BTreeSet::new(),
                    waiters: BTreeSet::new(),
                }
            });
            match demand {
                Demand::Request(request) => {
                    cell.waiters.insert(request);
                }
                Demand::Consumer(parent) => {
                    cell.consumers.insert(parent);
                }
            }
        }
        for key in added {
            self.launch_if_ready(key, world);
        }
    }

    fn launch_if_ready(&mut self, key: Key, world: &mut dyn World) {
        let cell = &self.cells[&key];
        if !matches!(cell.state, State::Waiting) {
            return;
        }
        let mut inputs = Vec::new();
        for &(node, binding) in &cell.plan.1 {
            let input = match binding {
                Binding::Source(digest) => Input::Source(digest),
                Binding::Rule(dep) => match self.cells[&dep].state {
                    State::Ready(artifact) => Input::Artifact(artifact),
                    _ => return,
                },
            };
            inputs.push((node, input));
        }
        let job = world.launch(key.0, cell.plan.0, &inputs);
        self.cells.get_mut(&key).unwrap().state = State::Running(job);
        self.jobs.insert(job, key);
    }

    // Edges to an unfinished consumer are both demand and artifact pins.
    // Dropping a consumer can transitively remove the final demand on its inputs.
    fn prune(&mut self, key: Key, world: &mut dyn World) {
        let mut stack = vec![key];
        while let Some(key) = stack.pop() {
            let Some(cell) = self.cells.get(&key) else {
                continue;
            };
            if !cell.waiters.is_empty() || !cell.consumers.is_empty() {
                continue;
            }
            if matches!(cell.state, State::Ready(_)) && self.current.get(&key.0) == Some(&key.1) {
                continue;
            }
            let cell = self.cells.remove(&key).unwrap();
            if let State::Running(job) = cell.state {
                self.jobs.remove(&job);
                world.abort(job);
            }
            for (_, binding) in cell.plan.1 {
                if let Binding::Rule(dep) = binding {
                    self.cells.get_mut(&dep).unwrap().consumers.remove(&key);
                    stack.push(dep);
                }
            }
        }
    }

    fn finish(&mut self, job: Job, artifact: Artifact, world: &mut dyn World, reply: &mut Reply) {
        let Some(key) = self.jobs.remove(&job) else {
            return;
        };
        let cell = self.cells.get_mut(&key).unwrap();
        cell.state = State::Ready(artifact);
        let consumers = cell.consumers.clone();
        let bindings = std::mem::take(&mut cell.plan.1);
        for request in std::mem::take(&mut cell.waiters) {
            self.requests.remove(&request);
            reply.outcomes.push((request, Outcome::Ready(artifact)));
        }
        for (_, binding) in bindings {
            if let Binding::Rule(dep) = binding {
                self.cells.get_mut(&dep).unwrap().consumers.remove(&key);
                self.prune(dep, world);
            }
        }
        self.prune(key, world);
        for parent in consumers {
            self.launch_if_ready(parent, world);
        }
    }

    pub fn step(&mut self, event: Event, world: &mut dyn World) -> Reply {
        let mut reply = Reply::default();
        match event {
            Event::Source { node, digest } => {
                reply.rejected = self.edit(node, Definition::Source(digest), world)
            }
            Event::Rule {
                node,
                recipe,
                mut deps,
            } => {
                deps.sort_unstable();
                deps.dedup();
                reply.rejected = self.edit(node, Definition::Rule(recipe, deps), world);
            }
            Event::Build { request, target } => {
                let admission = self.current.get(&target).and_then(|&rev| {
                    let key = (target, rev);
                    self.plan(key).map(|plan| (key, plan))
                });
                if let Some((key, plan)) = admission {
                    if let Some(Cell {
                        state: State::Ready(artifact),
                        ..
                    }) = self.cells.get(&key)
                    {
                        reply.outcomes.push((request, Outcome::Ready(*artifact)));
                    } else {
                        self.requests.insert(request, key);
                        self.attach(key, request, &plan, world);
                    }
                } else {
                    reply.outcomes.push((request, Outcome::Unavailable));
                }
            }
            Event::Cancel { request } => {
                if let Some(key) = self.requests.remove(&request) {
                    self.cells.get_mut(&key).unwrap().waiters.remove(&request);
                    self.prune(key, world);
                    reply.outcomes.push((request, Outcome::Cancelled));
                }
            }
            Event::Finished { job, artifact } => self.finish(job, artifact, world, &mut reply),
            Event::Collect => {
                let protected: BTreeSet<_> = self
                    .cells
                    .values()
                    .filter_map(|cell| match cell.state {
                        State::Ready(artifact) => Some(artifact),
                        _ => None,
                    })
                    .collect();
                for artifact in world.artifacts() {
                    if !protected.contains(&artifact) {
                        world.remove(artifact);
                    }
                }
            }
        }
        reply
    }
}
