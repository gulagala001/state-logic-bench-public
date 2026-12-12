package main

import (
	"context"
	"encoding/json"
	"errors"
	"sync"
)

type fileValue struct {
	text    string
	present bool
}

type step struct {
	unit, recipe string
	imports      []string
	files        map[string]fileValue
}

type action struct {
	unit, recipe string
	inputs       []string
}

type running struct{ stop context.CancelFunc }

// All requests are immutable, topologically ordered plans. Reconcile their
// union against the finished products and physical compiles after each event.
type daemon struct {
	sync.Mutex
	tools    Tools
	scans    map[string][]step
	requests map[string][]step
	products map[string]string
	jobs     map[string]*running
}

func NewBuilder(tools Tools) Builder {
	return &daemon{tools: tools, scans: make(map[string][]step), requests: make(map[string][]step),
		products: make(map[string]string), jobs: make(map[string]*running)}
}

func (d *daemon) scan(unit string, read ReadFile) (step, error) {
versions:
	for _, old := range d.scans[unit] {
		for path, before := range old.files {
			text, present := read(path)
			if present != before.present || text != before.text {
				continue versions
			}
		}
		return old, nil
	}
	files := make(map[string]fileValue)
	recipe, deps, err := d.tools.Scan(unit, func(path string) (string, bool) {
		text, present := read(path)
		files[path] = fileValue{text, present}
		return text, present
	})
	s := step{unit, recipe, deps, files}
	if err == nil {
		d.scans[unit] = append(d.scans[unit], s)
	}
	return s, err
}

func (d *daemon) Start(id, target string, read ReadFile) {
	d.Lock()
	defer d.Unlock()
	order := []step{}
	done := map[string]bool{}
	var visit func(string) error
	visit = func(unit string) error {
		if finished, seen := done[unit]; seen {
			if !finished {
				return errors.New("import cycle")
			}
			return nil
		}
		done[unit] = false
		node, err := d.scan(unit, read)
		if err != nil {
			return err
		}
		for _, dep := range node.imports {
			if err := visit(dep); err != nil {
				return err
			}
		}
		done[unit] = true
		order = append(order, node)
		return nil
	}
	if err := visit(target); err != nil {
		d.tools.Finish(id, "", err)
		return
	}
	d.requests[id] = order
	d.update("", nil)
}

func (d *daemon) Cancel(id string) bool {
	d.Lock()
	defer d.Unlock()
	if d.requests[id] == nil {
		return false
	}
	delete(d.requests, id)
	d.update("", nil)
	return true
}

func (d *daemon) update(failed string, reason error) {
	wanted := map[string]action{}
requests:
	for id, plan := range d.requests {
		products := make(map[string]string)
		pending := map[string]action{}
	nodes:
		for _, node := range plan {
			args := make([]string, len(node.imports))
			for i, dep := range node.imports {
				value, ok := products[dep]
				if !ok {
					continue nodes
				}
				args[i] = value
			}
			enc, _ := json.Marshal([]any{node.unit, node.recipe, args})
			key := string(enc)
			if key == failed {
				delete(d.requests, id)
				d.tools.Finish(id, "", reason)
				continue requests
			}
			if value, ok := d.products[key]; ok {
				products[node.unit] = value
			} else {
				pending[key] = action{node.unit, node.recipe, args}
			}
		}
		if output, ok := products[plan[len(plan)-1].unit]; ok {
			delete(d.requests, id)
			d.tools.Finish(id, output, nil)
		} else {
			for key, a := range pending {
				wanted[key] = a
			}
		}
	}
	for key, job := range d.jobs {
		if _, live := wanted[key]; !live {
			delete(d.jobs, key)
			job.stop()
		}
	}
	for key, a := range wanted {
		if d.jobs[key] != nil {
			continue
		}
		ctx, stop := context.WithCancel(context.Background())
		job := &running{stop}
		d.jobs[key] = job
		go func() {
			defer stop()
			output, err := d.tools.Compile(ctx, a.unit, a.recipe, a.inputs)
			d.Lock()
			defer d.Unlock()
			if d.jobs[key] != job {
				return
			}
			delete(d.jobs, key)
			if err != nil {
				d.update(key, err)
				return
			}
			d.products[key] = output
			d.update("", nil)
		}()
	}
}
