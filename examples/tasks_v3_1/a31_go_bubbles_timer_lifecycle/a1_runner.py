"""Observe real timer callbacks, not elapsed host time, on each trusted tree."""
import json
import os
import subprocess
import tempfile
from pathlib import Path

PROBE = r"""
package main

import (
    "encoding/json"
    "os"
    "time"
    tea "charm.land/bubbletea/v2"
    "charm.land/bubbles/v2/timer"
)

func fresh(n int) timer.Model {
    return timer.New(time.Duration(n), timer.WithInterval(time.Nanosecond))
}
func command(c tea.Cmd) string {
    if c == nil { return "NO_WORK" }
    switch c().(type) {
    case timer.TickMsg: return "TICK"
    case tea.BatchMsg: return "BATCH"
    case timer.StartStopMsg: return "CONTROL"
    }
    panic("unexpected command")
}
func main() {
    out := map[string]string{}
    a := fresh(6)
    _, work := a.Update(a.Start()())
    out["redundant"] = command(work)
    paused, work := a.Update(a.Stop()())
    out["pause"] = command(work)
    paused, work = paused.Update(a.Init()())
    out["while_paused"] = command(work)
    resume := paused.Toggle()()
    resumed, next := paused.Update(resume)
    out["resume"] = command(next)
    _, work = resumed.Update(resume)
    out["repeat_resume"] = command(work)
    b := fresh(3)
    _, work = a.Update(b.Stop()())
    out["foreign_stop"] = command(work)
    b, next = b.Update(b.Init()())
    later := next()
    b, next = b.Update(later)
    replay, work := b.Update(later)
    if replay.Timedout() && command(work) == "BATCH" {
        out["alarm"] = "ALARM_EARLY"
    } else if replay.Timeout == time.Nanosecond && work == nil {
        out["alarm"] = "ONE_LEFT"
    } else { panic("unexpected replay") }
    done, work := b.Update(next())
    out["normal_expiry"] = command(work)
    out["expired_start"] = command(done.Start())
    a, next = a.Update(a.Init()())
    stale := next()
    a, next = a.Update(stale)
    a, next = a.Update(next())
    a, work = a.Update(stale)
    if a.Timeout == 2 && work != nil { out["lag"] = "TWO_LEFT" }
    if a.Timeout == 3 && work == nil { out["lag"] = "THREE_LEFT" }
    if err := json.NewEncoder(os.Stdout).Encode(out); err != nil { panic(err) }
}
"""

with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp) / "main.go"
    path.write_text(PROBE, encoding="utf-8")
    output = subprocess.check_output(
        ["go", "run", "-mod=vendor", str(path)],
        env={**os.environ, "GOENV": "off", "GOWORK": "off", "GOPROXY": "off", "GOTOOLCHAIN": "local"},
        timeout=75,
    )
print(json.dumps(json.loads(output)))
