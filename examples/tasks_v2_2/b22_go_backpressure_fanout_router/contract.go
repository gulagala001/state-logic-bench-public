package main

type Config struct {
	Retention int `json:"retention"`
}

type Command struct {
	Op       string `json:"op"`
	Topic    string `json:"topic"`
	ID       string `json:"id"`
	Payload  string `json:"payload"`
	Capacity int    `json:"capacity"`
	Policy   string `json:"policy"`
	AfterSeq uint64 `json:"after_seq"`
}

type Message struct {
	Seq     uint64 `json:"seq"`
	Payload string `json:"payload"`
}

type Status struct {
	Cursor  uint64 `json:"cursor"`
	Pending int    `json:"pending"`
	Dropped uint64 `json:"dropped"`
	Gap     bool   `json:"gap"`
}

type Result struct {
	Code        string   `json:"code"`
	Message     *Message `json:"message,omitempty"`
	Status      *Status  `json:"status,omitempty"`
	Subscribers int      `json:"subscribers,omitempty"`
}

type Router interface {
	Apply(Command) Result
}
