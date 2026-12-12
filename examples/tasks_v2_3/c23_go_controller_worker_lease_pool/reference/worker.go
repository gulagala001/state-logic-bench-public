package main

import (
	"context"
	"net/http"
	"sync"
	"sync/atomic"
	"time"
)

type workerProcess struct {
	controller    remote
	sink          sinkClient
	worker, queue string
}

func (w workerProcess) run(ctx context.Context) {
	for delay := 40 * time.Millisecond; ctx.Err() == nil; {
		var a assignment
		code, err := w.controller.call(ctx, http.MethodPost, claimPath, claimRequest{w.worker, w.queue}, &a)
		if err == nil && code == http.StatusOK && a.ID != "" && a.Epoch > 0 &&
			a.Worker == w.worker && a.Queue == w.queue && validLease(a.lease) {
			w.execute(ctx, a)
			delay = 40 * time.Millisecond
			continue
		}
		if !pause(ctx, delay) {
			return
		}
		if err != nil {
			delay = min(delay*2, 300*time.Millisecond)
		} else {
			delay = 40 * time.Millisecond
		}
	}
}

func validLease(l lease) bool {
	return l.DurationMS > 0 && l.DurationMS <= maxMillis && l.Until > time.Now().UnixMilli()
}

type liveLease struct {
	controllerUntil atomic.Int64
	sinkUntil       atomic.Int64
}

func (l *liveLease) ready() bool {
	now := time.Now().UnixMilli()
	return l.controllerUntil.Load() > now && l.sinkUntil.Load() > now
}

func (w workerProcess) execute(parent context.Context, a assignment) {
	ctx, loseLease := context.WithCancel(parent)
	var keepalive sync.WaitGroup
	l := &liveLease{}
	l.controllerUntil.Store(a.Until)
	renewed := make(chan struct{}, 1)
	keepalive.Go(func() { defer loseLease(); w.heartbeat(ctx, a, l, renewed) })
	keepalive.Go(func() { defer loseLease(); w.keepFence(ctx, a, l, renewed) })
	defer func() { loseLease(); keepalive.Wait() }()

	worked := false
	for delay := 40 * time.Millisecond; ctx.Err() == nil; {
		if !l.ready() {
			if !pause(ctx, 10*time.Millisecond) {
				return
			}
			continue
		}
		rec, found, err := w.sink.lookup(ctx, a.ID)
		if err == nil {
			if found {
				// The record may have been written by an earlier epoch whose
				// result POST never produced a response for that worker.
				if rec.matches(a.Submission, a.Epoch) {
					w.finish(ctx, a.owner(), rec)
					return
				}
				// A nonmatching authoritative record is never overwritten.
			} else if !worked {
				if !pause(ctx, time.Duration(a.WorkMS)*time.Millisecond) {
					return
				}
				worked = true
				continue // Resolve again just before attempting a write.
			} else if l.ready() && ctx.Err() == nil {
				write := resultWrite{a.Tenant, a.Queue, digest(a.Payload), a.Worker, a.Epoch}
				rec, err = w.sink.commit(ctx, a.ID, write)
				if err == nil && rec.matches(a.Submission, a.Epoch) && rec.Epoch == a.Epoch && rec.Worker == a.Worker {
					w.finish(ctx, a.owner(), rec)
					return
				}
				// Ambiguous response, transient failure or stale authorization:
				// retry from lookup, never blindly replay the result POST.
			}
		}
		if !pause(ctx, delay) {
			return
		}
		delay = min(delay*2, 400*time.Millisecond)
	}
}

func (w workerProcess) finish(ctx context.Context, o owner, rec resultRecord) {
	retry(ctx, func() bool {
		code, err := w.controller.call(ctx, http.MethodPost, finishPath, finishRequest{o, rec}, nil)
		return err == nil || code == http.StatusConflict || code == http.StatusNotFound
	})
}

// The local heartbeat is independent of every Sink operation, including a
// slow fence PUT. Neither a held result response nor slow work blocks it.
func (w workerProcess) heartbeat(ctx context.Context, a assignment, l *liveLease, renewed chan<- struct{}) {
	current := a.lease
	delay := time.Duration(current.DurationMS) * time.Millisecond / 4
	for ctx.Err() == nil {
		remaining := time.Until(time.UnixMilli(current.Until))
		if remaining <= 0 || !pause(ctx, min(delay, remaining/3)) {
			return
		}
		// Never wait on a dead controller past our last known lease deadline.
		round, stop := context.WithDeadline(ctx, time.UnixMilli(current.Until))
		var latest lease
		code, err := w.controller.call(round, http.MethodPost, renewPath, a.owner(), &latest)
		stop()
		if code == http.StatusConflict || code == http.StatusNotFound {
			return
		}
		if err != nil || !validLease(latest) || latest.Until < current.Until {
			delay = 30 * time.Millisecond
			continue
		}
		current = latest
		l.controllerUntil.Store(latest.Until)
		select {
		case renewed <- struct{}{}:
		default:
		}
		delay = time.Duration(current.DurationMS) * time.Millisecond / 4
	}
}

func (w workerProcess) keepFence(ctx context.Context, a assignment, l *liveLease, renewed <-chan struct{}) {
	// This is the only goroutine that installs or refreshes this epoch. The
	// fence can never outlast the most recent durably acknowledged lease.
	for ctx.Err() == nil {
		until := l.controllerUntil.Load()
		if until <= time.Now().UnixMilli() {
			return
		}
		if until != l.sinkUntil.Load() {
			err := w.sink.authorize(ctx, a.ID, fence{a.Worker, a.Epoch, until})
			switch {
			case err == nil:
				l.sinkUntil.Store(until)
				continue
			case status(err) == http.StatusConflict:
				// Once this epoch is obsolete or expires at the Sink, another
				// assignment must use a fresh epoch and reconcile as usual.
				return
			default:
				if !pause(ctx, 30*time.Millisecond) {
					return
				}
				continue
			}
		}
		select {
		case <-ctx.Done():
			return
		case <-renewed:
		}
	}
}
