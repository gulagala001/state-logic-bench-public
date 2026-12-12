//! Pull scheduler: immutable per-request plans, with mark/sweep of work and pins.
pub mod contract;
use contract::*;
use std::collections::{BTreeMap, BTreeSet, VecDeque};

type Stamp = (Node, u64);

enum Spec {
    Source(u64),
    Rule(u64, BTreeSet<Node>),
}

struct Entry {
    edit: u64,
    spec: Spec,
}

#[derive(Clone, Copy)]
enum Ingredient {
    Digest(u64),
    Product(Stamp),
}

struct Action {
    recipe: u64,
    inputs: Vec<(Node, Ingredient)>,
}

struct BuildPlan {
    target: Stamp,
    actions: BTreeMap<Stamp, Action>,
}

#[derive(Default)]
pub struct Engine {
    edits: u64,
    catalog: BTreeMap<Node, Entry>,
    visible: BTreeMap<Node, u64>,
    clients: BTreeMap<Request, BuildPlan>,
    work: BTreeMap<Stamp, Job>,
    results: BTreeMap<Stamp, Artifact>,
}

impl Engine {
    pub fn new() -> Self {
        Self::default()
    }

    // Compute a closure's newest edit by topological folding. A newer edit
    // anywhere in the closure exceeds every earlier stamp. Undefined nodes
    // are vertices too for cycle checking, but contribute no edit yet.
    fn fold(&self) -> Option<BTreeMap<Node, u64>> {
        let mut indegrees = BTreeMap::new();
        let mut readers = BTreeMap::<_, Vec<_>>::new();
        let mut stamps = BTreeMap::new();
        for (&node, entry) in &self.catalog {
            let count = match &entry.spec {
                Spec::Source(_) => 0,
                Spec::Rule(_, deps) => {
                    for &dep in deps {
                        indegrees.entry(dep).or_insert(0);
                        readers.entry(dep).or_default().push(node);
                    }
                    deps.len()
                }
            };
            indegrees.insert(node, count);
            stamps.insert(node, entry.edit);
        }
        let mut queue: VecDeque<_> = indegrees
            .iter()
            .filter(|(_, degree)| **degree == 0)
            .map(|(&node, _)| node)
            .collect();
        let mut visited = 0;
        while let Some(node) = queue.pop_front() {
            visited += 1;
            let stamp = stamps.get(&node).copied().unwrap_or(0);
            if let Some(parents) = readers.get(&node) {
                for parent in parents {
                    let generation = stamps.get_mut(parent).unwrap();
                    *generation = (*generation).max(stamp);
                    let degree = indegrees.get_mut(parent).unwrap();
                    *degree -= 1;
                    if *degree == 0 {
                        queue.push_back(*parent);
                    }
                }
            }
        }
        (visited == indegrees.len()).then_some(stamps)
    }

    fn revise(&mut self, node: Node, spec: Spec) -> Option<EditError> {
        if let Some(entry) = self.catalog.get(&node) {
            let same = match (&entry.spec, &spec) {
                (Spec::Source(a), Spec::Source(b)) => a == b,
                (Spec::Rule(a, old), Spec::Rule(b, new)) => a == b && old == new,
                _ => return Some(EditError::KindConflict),
            };
            if same {
                return None;
            }
        }
        let old = self.catalog.insert(
            node,
            Entry {
                edit: self.edits + 1,
                spec,
            },
        );
        if let Some(stamps) = self.fold() {
            self.visible = stamps;
            self.edits += 1;
            None
        } else {
            self.catalog.remove(&node);
            if let Some(old) = old {
                self.catalog.insert(node, old);
            }
            Some(EditError::Cycle)
        }
    }

    fn snapshot(&self, target: Node) -> Option<BuildPlan> {
        let mut todo = vec![target];
        let mut actions = BTreeMap::new();
        while let Some(node) = todo.pop() {
            let stamp = (node, *self.visible.get(&node)?);
            if actions.contains_key(&stamp) {
                continue;
            }
            let Spec::Rule(recipe, deps) = &self.catalog.get(&node)?.spec else {
                return None;
            };
            let mut inputs = Vec::new();
            for &dep in deps {
                let ingredient = match &self.catalog.get(&dep)?.spec {
                    Spec::Source(digest) => Ingredient::Digest(*digest),
                    Spec::Rule(..) => {
                        todo.push(dep);
                        Ingredient::Product((dep, self.visible[&dep]))
                    }
                };
                inputs.push((dep, ingredient));
            }
            actions.insert(
                stamp,
                Action {
                    recipe: *recipe,
                    inputs,
                },
            );
        }
        Some(BuildPlan {
            target: (target, self.visible[&target]),
            actions,
        })
    }

    fn reconcile(&mut self, world: &mut dyn World, reply: &mut Reply) {
        self.clients.retain(|&request, plan| {
            if let Some(&artifact) = self.results.get(&plan.target) {
                reply.outcomes.push((request, Outcome::Ready(artifact)));
                false
            } else {
                true
            }
        });

        let mut pins = BTreeSet::new();
        let mut pending = BTreeMap::new();
        for plan in self.clients.values() {
            let mut stack = vec![plan.target];
            while let Some(stamp) = stack.pop() {
                if self.results.contains_key(&stamp) {
                    pins.insert(stamp);
                } else if let std::collections::btree_map::Entry::Vacant(slot) =
                    pending.entry(stamp)
                {
                    let action = slot.insert(&plan.actions[&stamp]);
                    stack.extend(action.inputs.iter().filter_map(|(_, input)| match input {
                        Ingredient::Product(dep) => Some(*dep),
                        Ingredient::Digest(_) => None,
                    }));
                }
            }
        }
        self.work.retain(|stamp, job| {
            if !pending.contains_key(stamp) {
                world.abort(*job);
                false
            } else {
                true
            }
        });
        // A different dispatch order from the push scheduler is equally valid.
        for (stamp, action) in pending.into_iter().rev() {
            if self.work.contains_key(&stamp) {
                continue;
            }
            let inputs: Option<Vec<_>> = action
                .inputs
                .iter()
                .map(|&(node, input)| {
                    let value = match input {
                        Ingredient::Digest(digest) => Input::Source(digest),
                        Ingredient::Product(dep) => Input::Artifact(*self.results.get(&dep)?),
                    };
                    Some((node, value))
                })
                .collect();
            if let Some(inputs) = inputs {
                self.work
                    .insert(stamp, world.launch(stamp.0, action.recipe, &inputs));
            }
        }
        self.results.retain(|&(node, stamp), _| {
            self.visible.get(&node) == Some(&stamp) || pins.contains(&(node, stamp))
        });
    }

    pub fn step(&mut self, event: Event, world: &mut dyn World) -> Reply {
        let mut reply = Reply::default();
        match event {
            Event::Source { node, digest } => {
                reply.rejected = self.revise(node, Spec::Source(digest))
            }
            Event::Rule { node, recipe, deps } => {
                reply.rejected = self.revise(node, Spec::Rule(recipe, deps.into_iter().collect()));
            }
            Event::Build { request, target } => {
                if let Some(plan) = self.snapshot(target) {
                    self.clients.insert(request, plan);
                } else {
                    reply.outcomes.push((request, Outcome::Unavailable));
                }
            }
            Event::Cancel { request } => {
                if self.clients.remove(&request).is_some() {
                    reply.outcomes.push((request, Outcome::Cancelled));
                }
            }
            Event::Finished { job, artifact } => {
                if let Some(stamp) = self
                    .work
                    .iter()
                    .find_map(|(&key, &id)| (id == job).then_some(key))
                {
                    self.work.remove(&stamp);
                    self.results.insert(stamp, artifact);
                }
            }
            Event::Collect => {
                let retained: BTreeSet<_> = self.results.values().copied().collect();
                for artifact in world.artifacts() {
                    if !retained.contains(&artifact) {
                        world.remove(artifact);
                    }
                }
                return reply;
            }
        }
        self.reconcile(world, &mut reply);
        reply
    }
}
