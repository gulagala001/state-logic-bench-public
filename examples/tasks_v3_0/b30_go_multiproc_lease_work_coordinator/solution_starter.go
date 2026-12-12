package main

type desk struct{}

func NewCoordinator(w World) Coordinator { return &desk{} }
func (*desk) Submit(job string)          {}
func (*desk) Cancel(job string) bool     { return false }
func (*desk) State(job string) State     { return Unknown }
func (*desk) Close()                     {}
