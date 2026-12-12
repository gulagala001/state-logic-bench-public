// Only the public Tools ports cross into the candidate. The verifier outside
// this process chooses workspaces, releases compiler barriers and checks results.
package main

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"strings"
	"sync"
)

type slbBuildCall struct {
	Unit    string
	Recipe  string
	Inputs  []string
	State   string
	release chan struct{}
}
type slbBuildReceipt struct {
	ID       string
	Artifact string
	Failed   bool
}
type slbBuildFixture struct {
	mu       sync.Mutex
	Scans    map[string]int
	Calls    []*slbBuildCall
	Receipts []slbBuildReceipt
	next     map[string]string
}

// The first line of a module is a compile recipe. The second lists imports.
// An @import is redirected by a per-editor mapping file if it exists; an
// empty mapping suppresses that import. The mapping file itself can change.
func (f *slbBuildFixture) Scan(name string, read ReadFile) (string, []string, error) {
	f.mu.Lock()
	f.Scans[name]++
	f.mu.Unlock()
	text, ok := read("modules/" + name)
	if !ok {
		return "", nil, fmt.Errorf("missing %q", name)
	}
	recipe, tail, _ := strings.Cut(text, "\n")
	deps := []string{}
	for _, dep := range strings.Fields(tail) {
		if base, indirect := strings.CutPrefix(dep, "@"); indirect {
			dep = base
			if value, ok := read("settings/" + base); ok {
				dep = value
			}
		}
		if dep != "" {
			deps = append(deps, dep)
		}
	}
	return recipe, deps, nil
}

func (f *slbBuildFixture) Compile(ctx context.Context, name, recipe string, args []string) (string, error) {
	c := &slbBuildCall{name, recipe, append([]string{}, args...), "working", nil}
	f.mu.Lock()
	mode := f.next[name]
	delete(f.next, name)
	if mode != "" {
		c.release = make(chan struct{})
		c.State = "held"
	}
	f.Calls = append(f.Calls, c)
	f.mu.Unlock()
	if c.release != nil {
		select {
		case <-c.release:
		case <-ctx.Done():
			if mode == "late" {
				f.mu.Lock()
				c.State = "stopping"
				f.mu.Unlock()
				<-c.release // Simulate an asynchronous tool still draining its pipe.
			}
		}
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if ctx.Err() != nil {
		c.State = "cancelled"
		return "", ctx.Err()
	}
	if mode == "fail" {
		c.State = "failed"
		return "", errors.New("compiler unavailable")
	}
	// Comments affect the recipe but not the artifact. Encoding uses ordered,
	// length-framed fields so two different import sequences can't alias.
	h := sha256.New()
	code, _, _ := strings.Cut(recipe, "#")
	for _, field := range append([]string{name, code}, args...) {
		fmt.Fprintf(h, "%d:%s", len(field), field)
	}
	c.State = "done"
	return fmt.Sprintf("%x", h.Sum(nil)), nil
}

func (f *slbBuildFixture) Finish(id, artifact string, err error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.Receipts = append(f.Receipts, slbBuildReceipt{id, artifact, err != nil})
}

type slbBuildCommand struct {
	Op, ID, Name, Mode string
	Files              map[string]string
	Index              int
}

func main() {
	in, out := json.NewDecoder(os.Stdin), json.NewEncoder(os.Stdout)
	f := &slbBuildFixture{Scans: map[string]int{}, next: map[string]string{}, Calls: []*slbBuildCall{}, Receipts: []slbBuildReceipt{}}
	b := NewBuilder(f)
	for {
		var q slbBuildCommand
		if in.Decode(&q) != nil {
			return
		}
		var accepted bool
		switch q.Op {
		case "start":
			files := q.Files
			b.Start(q.ID, q.Name, func(path string) (string, bool) { text, ok := files[path]; return text, ok })
		case "cancel":
			accepted = b.Cancel(q.ID)
		case "arm":
			f.mu.Lock()
			f.next[q.Name] = q.Mode
			f.mu.Unlock()
		case "release":
			f.mu.Lock()
			close(f.Calls[q.Index].release)
			f.mu.Unlock()
		}
		f.mu.Lock()
		err := out.Encode(map[string]any{"view": f, "accepted": accepted})
		f.mu.Unlock()
		if err != nil {
			return
		}
	}
}
