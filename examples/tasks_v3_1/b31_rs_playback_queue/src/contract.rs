//! Ordered delivery on one event loop. The device has no other controls.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Item {
    pub id: u64, // stable queue occurrence, unique in an edit, can disappear and return
    pub song: u64, // immutable for this occurrence; may repeat across occurrences
}

pub type Deck = u64; // opaque, unique for a preparation

pub enum Event {
    Edit(Vec<Item>), // complete new order, initially empty
    Jump(u64), // an id in the queue; starts a new selection interval
    Pause(bool), // user setting, including while loading
    Stop,
    Tick(u64), // monotonic time from zero; only these advance the clock
    Ready(Deck),
    Failed(Deck),
    Ended(Deck),
}

// Loads resolve ready or failed, or go silent. A started deck can end or fail
// even with a pause in flight. Any notification can be redelivered out of order,
// including after release. A silent foreground load times out on the first tick
// at or past its deadline, even if paused. Failure memory survives Stop and edits.
pub trait Device {
    // The pool includes loading, playing and paused decks. Capacity is at least two.
    fn capacity(&self) -> usize;
    // Each preparation belongs to one occurrence and starts at its beginning.
    fn prepare(&mut self, item: Item) -> Deck;
    fn start(&mut self, deck: Deck); // once, on a ready deck
    fn pause(&mut self, deck: Deck, paused: bool); // started decks only
    // Stops audio immediately; every deck, even failed or ended, needs one release.
    fn release(&mut self, deck: Deck);
}
