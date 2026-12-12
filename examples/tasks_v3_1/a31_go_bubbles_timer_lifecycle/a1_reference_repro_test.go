package timer_test

import (
	"charm.land/bubbles/v2/timer"
	"testing"
	"time"
)

func TestSLBTimerReplay(t *testing.T) {
	m := timer.New(7*time.Nanosecond, timer.WithInterval(time.Nanosecond))
	m, next := m.Update(m.Init()())
	event := next()
	m, _ = m.Update(event)
	m, _ = m.Update(event)
	if m.Timeout != 5*time.Nanosecond {
		t.Fatalf("expected two time steps, remaining %v", m.Timeout)
	}
}
