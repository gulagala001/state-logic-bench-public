package main

func NewDirector(cfg Config) Director {
	// Design the director here. The starter only reports the initial owner.
	return &starterDirector{primary: cfg.Primary}
}

type starterDirector struct{ primary string }

func (d *starterDirector) Step(Event) Reply {
	return Reply{Primary: d.primary}
}
