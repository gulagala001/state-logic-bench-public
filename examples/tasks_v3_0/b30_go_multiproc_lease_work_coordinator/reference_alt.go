package main

import (
	"sync"
	"time"
)

// The directory lock only publishes and locates entries. Each entry protects its
// own worker, lease and outcome; no port operation holds the directory lock.
type leaseDirectory struct {
	mu     sync.RWMutex
	jobs   map[string]*leaseJob
	closed bool
	w      World
}

type leaseJob struct {
	mu           sync.Mutex
	w            World
	id           string
	status       State
	epoch        uint64
	worker       Worker
	settled      chan struct{}
	watchdogDone chan struct{}
}

func NewCoordinator(w World) Coordinator {
	return &leaseDirectory{w: w, jobs: make(map[string]*leaseJob)}
}

func (d *leaseDirectory) Submit(id string) {
	d.mu.Lock()
	if d.closed || d.jobs[id] != nil {
		d.mu.Unlock()
		return
	}
	j := &leaseJob{w: d.w, id: id, status: Active, settled: make(chan struct{}), watchdogDone: make(chan struct{})}
	j.mu.Lock() // publish locked: nobody can observe a half-installed attempt
	d.jobs[id] = j
	d.mu.Unlock()

	j.launchLocked()
	go j.watch()
	j.mu.Unlock()
}

func (d *leaseDirectory) lookup(id string) *leaseJob {
	d.mu.RLock()
	defer d.mu.RUnlock()
	return d.jobs[id]
}
func (d *leaseDirectory) Cancel(id string) bool {
	j := d.lookup(id)
	if j == nil {
		return false
	}
	j.mu.Lock()
	defer j.mu.Unlock()
	if j.status != Active {
		return false
	}
	j.retireLocked(false)
	return j.status == Canceled
}
func (d *leaseDirectory) State(id string) State {
	j := d.lookup(id)
	if j == nil {
		return Unknown
	}
	j.mu.Lock()
	defer j.mu.Unlock()
	if j.status == Active && j.w.Committed(id) != 0 {
		j.retireLocked(false)
	}
	return j.status
}
func (d *leaseDirectory) Close() {
	d.mu.Lock()
	d.closed = true
	jobs := d.jobs // read-only after closing the directory
	d.mu.Unlock()
	for _, j := range jobs {
		j.mu.Lock()
		if j.status == Active {
			j.retireLocked(false)
		}
		j.mu.Unlock()
		<-j.watchdogDone
	}
}

func (j *leaseJob) launchLocked() {
	j.epoch++
	if j.epoch == 0 {
		panic("job epoch exhausted")
	}
	j.w.SetFence(j.id, j.epoch)
	j.worker = j.w.Start(j.id, j.epoch)
}

// Remove this writer's authority first, then find out which side of the fence
// its delivery was on. Killing the process alone can't recall a frame in flight.
func (j *leaseJob) retireLocked(retry bool) {
	j.w.SetFence(j.id, 0)
	committed := j.w.Committed(j.id) != 0
	j.worker.Stop()
	j.worker = nil
	switch {
	case committed:
		j.status = Completed
	case retry:
		j.launchLocked()
		return
	default:
		j.status = Canceled
	}
	close(j.settled)
}

func (j *leaseJob) watch() {
	defer close(j.watchdogDone)
	limit := j.w.SilenceLimit()
	for {
		j.mu.Lock()
		if j.status != Active {
			j.mu.Unlock()
			return
		}
		dead := j.worker.Done()
		remaining := limit - time.Since(j.worker.LastBeat())
		j.mu.Unlock()

		// Wait for this attempt's *heartbeat* deadline, not a fixed budget for
		// output delivery. A heartbeat may move the deadline while we sleep.
		timer := time.NewTimer(remaining)
		select {
		case <-j.settled:
			timer.Stop()
			return
		case <-dead:
		case <-timer.C:
		}
		timer.Stop()

		j.mu.Lock()
		if j.status == Active {
			select {
			case <-dead:
				j.retireLocked(true)
			default:
				if time.Since(j.worker.LastBeat()) >= limit || j.w.Committed(j.id) != 0 {
					j.retireLocked(true)
				}
			}
		}
		j.mu.Unlock()
	}
}
