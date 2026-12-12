package main

import (
	"encoding/json"
	"io"
	"os"
	"os/exec"
	"sync"
	"syscall"
	"time"
)

const benchWorkerMode = "B30_LEASE_WORKER"

type benchEntry struct {
	Job   string `json:"job"`
	N     int    `json:"n"`
	Epoch uint64 `json:"epoch"`
	PID   int    `json:"pid"`
}
type benchLaunch struct {
	benchEntry
	MS int
}
type benchFrame struct {
	Beat   bool        `json:"beat,omitempty"`
	Output *benchEntry `json:"output,omitempty"`
}

func benchMust(err error) {
	if err != nil {
		panic(err)
	}
}

// Each stream has exactly one writer. An ACK or parent pipe EOF ends the worker.
func benchChild() {
	var launch benchLaunch
	benchMust(json.Unmarshal([]byte(os.Args[1]), &launch))
	launch.PID = os.Getpid()
	ack := make(chan struct{})
	go func() { var b [1]byte; os.Stdin.Read(b[:]); close(ack) }()
	out := json.NewEncoder(os.Stdout)
	beat := benchFrame{Beat: true}
	if out.Encode(beat) != nil {
		return
	}
	ticker := time.NewTicker(20 * time.Millisecond)
	defer ticker.Stop()
	work := time.NewTimer(time.Duration(launch.MS) * time.Millisecond)
	defer work.Stop()
	for {
		select {
		case <-ack:
			return
		case <-ticker.C:
			if out.Encode(beat) != nil {
				return
			}
		case <-work.C:
			if out.Encode(benchFrame{Output: &launch.benchEntry}) != nil {
				return
			}
		}
	}
}

type benchObservation struct {
	benchEntry
	Ready     bool `json:"ready"`
	Pending   bool `json:"pending"`
	Delivered bool `json:"delivered"`
	Accepted  bool `json:"accepted"`
	Reaped    bool `json:"reaped"`
	Collision bool `json:"collision"`
}

type benchAttempt struct {
	benchObservation
	world              *benchWorld
	cmd                *exec.Cmd
	ack                io.WriteCloser
	done               chan struct{}
	beat               time.Time
	held, killed, hung bool
	output             *benchEntry
}

func (a *benchAttempt) LastBeat() time.Time {
	a.world.mu.Lock()
	defer a.world.mu.Unlock()
	return a.beat
}
func (a *benchAttempt) Done() <-chan struct{} { return a.done }
func (a *benchAttempt) Stop()                 { a.cmd.Process.Signal(syscall.SIGKILL); <-a.done }

type benchWorld struct {
	mu                sync.Mutex   // protects observations, fence checks and sink operations together
	launches          sync.RWMutex // EOF cleanup excludes further launches
	exe               string
	ledger            *os.File
	hold              map[string]bool
	ms                map[string]int
	fences, committed map[string]uint64
	attempts          []*benchAttempt
	byJob             map[string][]*benchAttempt
}

func benchNewWorld(hold []string, ms map[string]int) *benchWorld {
	exe, err := os.Executable()
	benchMust(err)
	f, err := os.CreateTemp(os.TempDir(), "b30-lease-ledger-*")
	benchMust(err)
	// Only append through the file's write cursor; snapshots use independent ReadAt.
	// Unlink on open so even an interrupted run leaves no named ledger behind.
	benchMust(os.Remove(f.Name()))
	w := &benchWorld{exe: exe, ledger: f, hold: map[string]bool{}, ms: ms,
		fences: map[string]uint64{}, committed: map[string]uint64{}, byJob: map[string][]*benchAttempt{}}
	for _, job := range hold {
		w.hold[job] = true
	}
	return w
}
func (w *benchWorld) SetFence(job string, epoch uint64) {
	w.mu.Lock()
	defer w.mu.Unlock()
	w.fences[job] = epoch
}
func (w *benchWorld) Committed(job string) uint64 {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.committed[job]
}
func (*benchWorld) SilenceLimit() time.Duration { return 180 * time.Millisecond }

func (w *benchWorld) Start(job string, epoch uint64) Worker {
	w.launches.RLock()
	defer w.launches.RUnlock()
	w.mu.Lock()
	defer w.mu.Unlock()
	row := benchEntry{Job: job, N: len(w.byJob[job]) + 1, Epoch: epoch}
	ms, ok := w.ms[job]
	if !ok {
		ms = 12
	}
	data, err := json.Marshal(benchLaunch{row, ms})
	benchMust(err)
	cmd := exec.Command(w.exe, string(data))
	cmd.Env = append(os.Environ(), benchWorkerMode+"=1", "GOMAXPROCS=2")
	frames, err := cmd.StdoutPipe()
	benchMust(err)
	ack, err := cmd.StdinPipe()
	benchMust(err)
	benchMust(cmd.Start())
	row.PID = cmd.Process.Pid
	a := &benchAttempt{benchObservation: benchObservation{benchEntry: row}, world: w, cmd: cmd,
		ack: ack, done: make(chan struct{}), beat: time.Now(), held: w.hold[job]}
	for _, prev := range w.byJob[job] {
		if prev.Epoch == epoch && !prev.Reaped && prev.cmd.Process.Signal(syscall.Signal(0)) == nil {
			prev.Collision, a.Collision = true, true
		}
	}
	w.byJob[job] = append(w.byJob[job], a)
	w.attempts = append(w.attempts, a)
	go a.drain(frames)
	return a
}

func (a *benchAttempt) drain(r io.Reader) {
	w, dec := a.world, json.NewDecoder(r)
	for {
		var frame benchFrame
		if err := dec.Decode(&frame); err != nil {
			break
		} // includes truncated frames on kill
		w.mu.Lock()
		if frame.Beat {
			a.Ready = true
			a.beat = time.Now()
		}
		if frame.Output != nil {
			a.output, a.Pending = frame.Output, true
			if !a.held {
				a.deliver()
			}
		}
		w.mu.Unlock()
	}
	a.cmd.Wait() // signal termination is normal; always drain stdout before Wait
	w.mu.Lock()
	defer w.mu.Unlock()
	a.Reaped = true
	close(a.done)
}

// Called with world.mu held. The frame belongs to the transport even after exit.
func (a *benchAttempt) deliver() {
	w, row := a.world, a.output
	if row.Epoch != 0 && w.fences[row.Job] == row.Epoch {
		benchMust(json.NewEncoder(w.ledger).Encode(row))
		w.committed[row.Job], a.Accepted = row.Epoch, true
	}
	a.output, a.Pending, a.Delivered = nil, false, true
	a.ack.Write([]byte{1}) // only byte ever written; a dead worker needs no ACK
}

type benchAction struct {
	Kind, Job string
	N         int
}

func (w *benchWorld) act(x benchAction) bool {
	w.mu.Lock()
	defer w.mu.Unlock()
	group := w.byJob[x.Job]
	if x.N < 1 || x.N > len(group) {
		return false
	}
	a := group[x.N-1]
	switch x.Kind {
	case "release":
		if !a.held {
			return false
		}
		a.held = false
		if a.Pending {
			a.deliver()
		}
	case "kill":
		if a.killed || a.cmd.Process.Signal(syscall.SIGKILL) != nil {
			return false
		}
		a.killed = true
	case "hang":
		if a.hung || a.killed || a.cmd.Process.Signal(syscall.SIGSTOP) != nil {
			return false
		}
		a.hung = true
	default:
		return false
	}
	return true
}

func (w *benchWorld) cleanup() {
	// Hold the launch gate through program exit: even a faulty desk retrying
	// during EOF teardown cannot create an untracked child after enumeration.
	w.launches.Lock()
	for _, a := range w.attempts {
		a.Stop()
	}
	w.mu.Lock()
	defer w.mu.Unlock()
	benchMust(w.ledger.Close())
}

func (w *benchWorld) snapshot(jobs []string, states map[string]State) any {
	w.mu.Lock()
	defer w.mu.Unlock()
	attempts := make([]benchObservation, 0, len(w.attempts))
	for _, a := range w.attempts {
		attempts = append(attempts, a.benchObservation)
	}
	fences := map[string]uint64{}
	for _, job := range jobs {
		fences[job] = w.fences[job]
	}
	for k, v := range w.fences {
		fences[k] = v
	}
	ledger := []benchEntry{}
	stat, err := w.ledger.Stat()
	benchMust(err)
	dec := json.NewDecoder(io.NewSectionReader(w.ledger, 0, stat.Size()))
	for {
		var row benchEntry
		err := dec.Decode(&row)
		if err == io.EOF {
			break
		}
		benchMust(err)
		ledger = append(ledger, row)
	}
	return map[string]any{"states": states, "attempts": attempts, "fences": fences, "ledger": ledger}
}

func benchBatch(c Coordinator, w *benchWorld, actions []benchAction) any {
	results := make([]bool, len(actions))
	var ready, done sync.WaitGroup
	ready.Add(len(actions))
	done.Add(len(actions))
	start := make(chan struct{})
	for i, x := range actions {
		go func(i int, x benchAction) {
			defer done.Done()
			ready.Done()
			<-start
			switch x.Kind {
			case "submit":
				c.Submit(x.Job)
				results[i] = true
			case "cancel":
				results[i] = c.Cancel(x.Job)
			default:
				results[i] = w.act(x)
			}
		}(i, x)
	}
	ready.Wait()
	close(start)
	done.Wait()
	return map[string]any{"results": results}
}

func main() {
	if os.Getenv(benchWorkerMode) == "1" {
		benchChild()
		return
	}
	in, out := json.NewDecoder(os.Stdin), json.NewEncoder(os.Stdout)
	var w *benchWorld
	var c Coordinator
	closed := false
	for {
		var q struct {
			Op         string
			Hold, Jobs []string
			MS         map[string]int
			Actions    []benchAction
		}
		err := in.Decode(&q)
		if err == io.EOF {
			return
		}
		benchMust(err)
		var reply any
		switch q.Op {
		case "init":
			if w != nil {
				panic("duplicate init")
			}
			w = benchNewWorld(q.Hold, q.MS)
			defer w.cleanup()
			c = NewCoordinator(w)
			reply = map[string]any{"ok": true, "silence_ms": w.SilenceLimit().Milliseconds()}
		case "batch":
			reply = benchBatch(c, w, q.Actions)
		case "view", "close":
			if q.Op == "close" && !closed {
				c.Close()
				closed = true
			}
			states := map[string]State{}
			if !closed {
				for _, job := range q.Jobs {
					states[job] = c.State(job)
				}
			}
			reply = w.snapshot(q.Jobs, states)
		default:
			panic("unknown harness operation")
		}
		benchMust(out.Encode(reply))
	}
}
