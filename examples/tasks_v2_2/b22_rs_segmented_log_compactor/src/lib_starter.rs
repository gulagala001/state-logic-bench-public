pub mod contract;

use contract::{Event, Reply, World};

pub struct Compactor;

impl Compactor {
    pub fn new(_lease_ticks: u64) -> Self {
        Self
    }

    pub fn step(&mut self, _id: u64, _event: Event, _world: &mut dyn World) -> Reply {
        Reply::Idle
    }
}
