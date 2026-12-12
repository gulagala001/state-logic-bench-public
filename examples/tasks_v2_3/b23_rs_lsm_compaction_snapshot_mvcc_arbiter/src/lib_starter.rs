pub mod contract;

use contract::{Config, Event, Reply, World};

pub struct Arbiter;

impl Arbiter {
    pub fn new(_config: Config) -> Self {
        Self
    }

    pub fn step(&mut self, _event: Event, _world: &mut dyn World) -> Reply {
        Reply::Idle
    }
}
