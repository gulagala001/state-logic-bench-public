package main

import (
	"errors"
	"os"
	"syscall"
)

// Never unlink the lock file: a waiter might already hold an fd to it.
// The kernel releases the advisory lock even on SIGKILL.
func takeLock(meta *os.File) (*os.File, error) {
	f, err := regular(meta, "pair.lock", syscall.O_RDWR|syscall.O_CREAT, 0600)
	if err != nil {
		return nil, err
	}
	for {
		err = syscall.Flock(int(f.Fd()), syscall.LOCK_EX)
		if !errors.Is(err, syscall.EINTR) {
			break
		}
	}
	if err != nil {
		f.Close()
		return nil, err
	}
	return f, nil
}
