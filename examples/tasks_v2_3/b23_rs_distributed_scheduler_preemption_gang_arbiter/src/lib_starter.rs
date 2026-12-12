pub mod contract;

use contract::{Action, Event};

#[derive(Default)]
pub struct Scheduler;

impl Scheduler {
    pub fn step(&mut self, _event: Event) -> Vec<Action> {
        Vec::new()
    }
}
