package main

import (
	"errors"
	"io/fs"
	"os"
	"strings"
	"syscall"
)

func syncAncestry(root *os.File, name string) error {
	dir, err := child(root, ".", dirFlags, 0)
	if err != nil {
		return err
	}
	defer func() { dir.Close() }()
	if err := dir.Sync(); err != nil || name == "." {
		return err
	}
	for _, part := range strings.Split(name, "/") {
		next, err := child(dir, part, dirFlags, 0)
		if errors.Is(err, fs.ErrNotExist) || errors.Is(err, syscall.ENOTDIR) {
			return nil
		}
		if err != nil {
			return err
		}
		dir.Close()
		dir = next
		if err := dir.Sync(); err != nil {
			return err
		}
	}
	return nil
}
