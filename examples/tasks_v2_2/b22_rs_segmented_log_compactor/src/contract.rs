//! External port for a segmented log; all time is virtual.
pub type Segment = u64;
pub type Reader = u64;

#[derive(Clone, Debug)]
pub enum Event {
    Put { key: String, value: String },
    Delete { key: String },
    OpenReader { reader: Reader },
    ReadKey { reader: Reader, key: String },
    CloseReader { reader: Reader },
    Rotate,
    CompactTick,
    Clock { now: u64 },
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Reply {
    Idle,
    Opened(Vec<Segment>),
    Value(Option<String>),
    Gone,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Record {
    pub version: u64,
    pub key: String,
    pub value: Option<String>,
}

pub trait World {
    fn head(&self) -> Segment;
    fn segments(&self) -> Vec<Segment>;
    fn records(&self, segment: Segment) -> Vec<Record>;
    fn append(&mut self, key: &str, value: Option<&str>);
    fn rotate(&mut self);
    fn create(&mut self, records: &[Record]) -> Segment;
    fn remove(&mut self, segment: Segment);
}
