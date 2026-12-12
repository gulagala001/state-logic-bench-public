package main

import "time"

// All desk decisions run on one mailbox. The attempts themselves are processes:
// the mailbox never waits for a healthy attempt to produce or deliver output.
type actorDesk struct {
	inbox chan actorCall
	done  chan struct{}
}

type actorOp uint8

const (
	actorSubmit actorOp = iota
	actorCancel
	actorState
	actorClose
)

type actorCall struct {
	op    actorOp
	job   string
	reply chan actorResult
}
type actorResult struct {
	state    State
	canceled bool
}
type actorAttempt struct {
	epoch  uint64
	worker Worker
}
type dispatchLoop struct {
	w       World
	limit   time.Duration
	running map[string]actorAttempt
	settled map[string]State
}

func NewCoordinator(w World) Coordinator {
	d := &actorDesk{inbox: make(chan actorCall), done: make(chan struct{})}
	go d.run(w)
	return d
}

func (d *actorDesk) call(op actorOp, job string) actorResult {
	c := actorCall{op: op, job: job, reply: make(chan actorResult)}
	select {
	case d.inbox <- c:
		return <-c.reply
	case <-d.done:
		return actorResult{state: Unknown}
	}
}
func (d *actorDesk) Submit(job string)      { d.call(actorSubmit, job) }
func (d *actorDesk) Cancel(job string) bool { return d.call(actorCancel, job).canceled }
func (d *actorDesk) State(job string) State { return d.call(actorState, job).state }
func (d *actorDesk) Close()                 { d.call(actorClose, "") }

func (d *actorDesk) run(w World) {
	defer close(d.done)
	a := dispatchLoop{w: w, limit: w.SilenceLimit(), running: make(map[string]actorAttempt), settled: make(map[string]State)}
	ticks := time.NewTicker(max(time.Nanosecond, a.limit/4))
	defer ticks.Stop()
	for {
		select {
		case <-ticks.C:
			for job, attempt := range a.running {
				a.inspect(job, attempt)
			}
		case c := <-d.inbox:
			var reply actorResult
			switch c.op {
			case actorSubmit:
				if _, active := a.running[c.job]; !active && a.settled[c.job] == "" {
					a.launch(c.job, 1)
				}
			case actorCancel:
				if attempt, active := a.running[c.job]; active {
					w.SetFence(c.job, 0)
					reply.canceled = a.settle(c.job, attempt)
				}
			case actorState:
				if attempt, active := a.running[c.job]; active {
					a.inspect(c.job, attempt)
				}
				if _, active := a.running[c.job]; active {
					reply.state = Active
				} else if s, ok := a.settled[c.job]; ok {
					reply.state = s
				} else {
					reply.state = Unknown
				}
			case actorClose:
				for job, attempt := range a.running {
					w.SetFence(job, 0)
					a.settle(job, attempt)
				}
				c.reply <- reply
				return
			}
			c.reply <- reply
		}
	}
}

func (a *dispatchLoop) launch(job string, epoch uint64) {
	if epoch == 0 {
		panic("job epoch exhausted")
	}
	a.w.SetFence(job, epoch)
	a.running[job] = actorAttempt{epoch: epoch, worker: a.w.Start(job, epoch)}
}

// Caller already revoked the lease. Now the sink's answer cannot change while
// the process is reaped, even if an old frame survives the process.
func (a *dispatchLoop) settle(job string, attempt actorAttempt) bool {
	canceled := a.w.Committed(job) == 0
	attempt.worker.Stop()
	delete(a.running, job)
	if canceled {
		a.settled[job] = Canceled
	} else {
		a.settled[job] = Completed
	}
	return canceled
}

func (a *dispatchLoop) inspect(job string, attempt actorAttempt) {
	select {
	case <-attempt.worker.Done():
	default:
		if time.Since(attempt.worker.LastBeat()) < a.limit && a.w.Committed(job) == 0 {
			return
		}
	}
	a.w.SetFence(job, 0)
	landed := a.w.Committed(job) != 0
	attempt.worker.Stop()
	if landed {
		delete(a.running, job)
		a.settled[job] = Completed
	} else {
		a.launch(job, attempt.epoch+1)
	}
}
