package main

import "errors"

type builder struct{ tools Tools }

func NewBuilder(tools Tools) Builder { return &builder{tools} }
func (b *builder) Start(request, target string, read ReadFile) {
	b.tools.Finish(request, "", errors.New("not implemented"))
}
func (*builder) Cancel(request string) bool { return false }
