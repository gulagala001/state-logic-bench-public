pub mod contract;
use contract::{Device, Event};

pub struct Player;

impl Player {
    pub fn new(_patience: u64) -> Self {
        Self
    }

    pub fn handle(&mut self, _event: Event, _device: &mut dyn Device) {}
}
