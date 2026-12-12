package main

import (
	"context"
	"errors"
	"strconv"
)

// An actor wires a fresh dataflow network for each root. Each ready node
// subscribes to a shared promise. No rescan of active plans after completion.
type scheduler struct {
	tools    Tools
	inbox    chan func()
	active   map[string]*build
	indexes  map[string]*index
	promises map[string]*promise
}

// Branch as the scanner did, following the actual answers to its file reads.
type answer struct {
	text string
	ok   bool
}
type index struct {
	path     string
	children map[answer]*index
	recipe   string
	imports  []string
	valid    bool
}
type build struct {
	id      string
	waiting map[*vertex]*promise
}
type edge struct {
	parent   *vertex
	position int
}
type vertex struct {
	request      *build
	name, recipe string
	pending      int
	args         []string
	outputs      []edge
}
type promise struct {
	key    string
	stop   context.CancelFunc
	subs   map[*vertex]bool
	result string
}

func NewBuilder(t Tools) Builder {
	s := &scheduler{t, make(chan func()), make(map[string]*build), make(map[string]*index), make(map[string]*promise)}
	go func() {
		for event := range s.inbox {
			event()
		}
	}()
	return s
}

func (s *scheduler) scan(name string, read ReadFile) (*index, error) {
	root := s.indexes[name]
	if root == nil {
		root = &index{}
		s.indexes[name] = root
	}
	for cur := root; cur != nil; {
		if cur.valid {
			return cur, nil
		}
		if cur.children == nil {
			break
		}
		text, ok := read(cur.path)
		cur = cur.children[answer{text, ok}]
	}
	cur := root
	recipe, deps, err := s.tools.Scan(name, func(path string) (string, bool) {
		text, ok := read(path)
		item := answer{text, ok}
		if cur.children == nil {
			cur.path = path
			cur.children = map[answer]*index{}
		}
		if cur.children[item] == nil {
			cur.children[item] = &index{}
		}
		cur = cur.children[item]
		return text, ok
	})
	if err != nil {
		return nil, err
	}
	cur.valid, cur.recipe, cur.imports = true, recipe, deps
	return cur, nil
}

func (s *scheduler) Start(id, target string, read ReadFile) {
	done := make(chan struct{})
	s.inbox <- func() {
		defer close(done)
		b := &build{id, make(map[*vertex]*promise)}
		s.active[id] = b
		byName := map[string]*vertex{}
		leaves := []*vertex{}
		var link func(string) (*vertex, error)
		link = func(name string) (*vertex, error) {
			if node, seen := byName[name]; seen {
				if node == nil {
					return nil, errors.New("circular dependency")
				}
				return node, nil
			}
			byName[name] = nil
			scan, err := s.scan(name, read)
			if err != nil {
				return nil, err
			}
			n := &vertex{request: b, name: name, recipe: scan.recipe, pending: len(scan.imports), args: make([]string, len(scan.imports))}
			for pos, dep := range scan.imports {
				input, err := link(dep)
				if err != nil {
					return nil, err
				}
				input.outputs = append(input.outputs, edge{n, pos})
			}
			if n.pending == 0 {
				leaves = append(leaves, n)
			}
			byName[name] = n
			return n, nil
		}
		if _, err := link(target); err != nil {
			delete(s.active, id)
			s.tools.Finish(id, "", err)
			return
		}
		for _, n := range leaves {
			s.ready(n)
		}
	}
	<-done
}

func (s *scheduler) Cancel(id string) bool {
	result := make(chan bool)
	s.inbox <- func() {
		b := s.active[id]
		if b != nil {
			s.unlink(b)
		}
		result <- b != nil
	}
	return <-result
}

func (s *scheduler) unlink(b *build) {
	delete(s.active, b.id)
	for node, p := range b.waiting {
		delete(p.subs, node)
		if len(p.subs) == 0 {
			delete(s.promises, p.key)
			p.stop()
		}
	}
}

func (s *scheduler) ready(n *vertex) {
	key := strconv.Quote(n.name) + strconv.Quote(n.recipe)
	for _, arg := range n.args {
		key += strconv.Quote(arg)
	}
	p := s.promises[key]
	if p == nil {
		ctx, stop := context.WithCancel(context.Background())
		p = &promise{key: key, stop: stop, subs: map[*vertex]bool{}}
		s.promises[key] = p
		go func() {
			result, err := s.tools.Compile(ctx, n.name, n.recipe, n.args)
			stop()
			s.inbox <- func() {
				if s.promises[key] != p {
					return
				}
				waiting := p.subs
				p.result, p.subs = result, nil
				if err != nil {
					delete(s.promises, key)
				}
				for node := range waiting {
					delete(node.request.waiting, node)
					if err == nil {
						s.emit(node, result)
					} else {
						s.unlink(node.request)
						s.tools.Finish(node.request.id, "", err)
					}
				}
			}
		}()
	}
	if p.subs == nil {
		s.emit(n, p.result)
		return
	}
	p.subs[n] = true
	n.request.waiting[n] = p
}

func (s *scheduler) emit(node *vertex, artifact string) {
	if len(node.outputs) == 0 {
		delete(s.active, node.request.id)
		s.tools.Finish(node.request.id, artifact, nil)
		return
	}
	for _, out := range node.outputs {
		next := out.parent
		next.args[out.position] = artifact
		next.pending--
		if next.pending == 0 {
			s.ready(next)
		}
	}
}
