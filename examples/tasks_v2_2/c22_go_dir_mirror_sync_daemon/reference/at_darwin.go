package main

import (
	"syscall"
	"unsafe"
)

// Darwin's stdlib syscall package does not wrap the descriptor-relative
// calls. These are the openat family numbers from XNU's syscalls.master.
const (
	sysOpenAt   = 463
	sysRenameAt = 465
	sysUnlinkAt = 472
	sysMkdirAt  = 475
)

func openAt(fd int, name string, flags int, mode uint32) (int, error) {
	p, err := syscall.BytePtrFromString(name)
	if err != nil {
		return -1, err
	}
	n, _, errno := syscall.Syscall6(sysOpenAt, uintptr(fd), uintptr(unsafe.Pointer(p)), uintptr(flags), uintptr(mode), 0, 0)
	if errno != 0 {
		return -1, errno
	}
	return int(n), nil
}

func mkdirAt(fd int, name string, mode uint32) error {
	p, err := syscall.BytePtrFromString(name)
	if err != nil {
		return err
	}
	_, _, errno := syscall.Syscall(sysMkdirAt, uintptr(fd), uintptr(unsafe.Pointer(p)), uintptr(mode))
	if errno != 0 {
		return errno
	}
	return nil
}

func renameAt(from int, old string, to int, name string) error {
	p, err := syscall.BytePtrFromString(old)
	if err != nil {
		return err
	}
	q, err := syscall.BytePtrFromString(name)
	if err != nil {
		return err
	}
	_, _, errno := syscall.Syscall6(sysRenameAt, uintptr(from), uintptr(unsafe.Pointer(p)), uintptr(to), uintptr(unsafe.Pointer(q)), 0, 0)
	if errno != 0 {
		return errno
	}
	return nil
}

func unlinkAt(fd int, name string) error {
	p, err := syscall.BytePtrFromString(name)
	if err != nil {
		return err
	}
	_, _, errno := syscall.Syscall(sysUnlinkAt, uintptr(fd), uintptr(unsafe.Pointer(p)), 0)
	if errno != 0 {
		return errno
	}
	return nil
}
