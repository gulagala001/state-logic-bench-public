pub mod contract;
use contract::{Event, Reply, World};

pub struct Engine;

impl Engine {
    pub fn new() -> Self {
        Self
    }

    pub fn step(&mut self, _event: Event, _world: &mut dyn World) -> Reply {
        Reply::default()
    }
}
