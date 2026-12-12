package main

import "syscall"

var openAt = syscall.Openat
var mkdirAt = syscall.Mkdirat
var renameAt = syscall.Renameat
var unlinkAt = syscall.Unlinkat
