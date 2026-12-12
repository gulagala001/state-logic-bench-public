package main

import (
	"bufio"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"syscall"
)

// A spool logs each harvest, first presentation and removal. Reader progress
// can move beyond the visible record because all queued lines survive a crash.
type change struct {
	Kind string
	File uint64  `json:",omitempty"`
	End  int64   `json:",omitempty"`
	Row  *Record `json:",omitempty"`
}

type spool struct {
	file    *os.File
	scanned map[uint64]int64
	queue   []*Record
	shown   bool
	serial  int64
}

func (s *spool) apply(c change) {
	switch c.Kind {
	case "enqueue":
		s.scanned[c.File] = c.End
		s.queue = append(s.queue, c.Row)
		s.serial++
	case "present":
		s.shown = true
	case "remove":
		s.shown = false
		s.queue[0] = nil
		s.queue = s.queue[1:]
	}
}

func openSpool(path string) (*spool, error) {
	f, err := os.OpenFile(path, os.O_RDWR|os.O_CREATE|os.O_APPEND, 0600)
	if err != nil {
		return nil, err
	}
	s := &spool{file: f, scanned: map[uint64]int64{}}
	r := bufio.NewReader(f)
	var end int64
	for {
		raw, e := r.ReadBytes('\n')
		if e == io.EOF {
			// Neither expose nor extend a torn trailing event.
			if err = f.Truncate(end); err == nil {
				return s, nil
			}
			break
		}
		if e != nil {
			err = e
			break
		}
		var c change
		if err = json.Unmarshal(raw, &c); err != nil {
			break
		}
		s.apply(c)
		end += int64(len(raw))
	}
	f.Close()
	return nil, err
}

func (s *spool) record(c change) error {
	if err := json.NewEncoder(s.file).Encode(c); err != nil {
		return err
	}
	if err := s.file.Sync(); err != nil {
		return err
	}
	s.apply(c)
	return nil
}

func (s *spool) harvest(source, path string) error {
	f, err := os.Open(path)
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		return err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return err
	}
	id := info.Sys().(*syscall.Stat_t).Ino
	off := s.scanned[id]
	r := bufio.NewReader(io.NewSectionReader(f, off, info.Size()-off))
	for {
		line, err := r.ReadString('\n')
		if err == io.EOF {
			return nil
		}
		if err != nil {
			return err
		}
		off += int64(len(line))
		row := &Record{fmt.Sprintf("%s/%d", source, s.serial), line[:len(line)-1]}
		if err = s.record(change{Kind: "enqueue", File: id, End: off, Row: row}); err != nil {
			return err
		}
	}
}
