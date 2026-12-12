package main

// Replace this shell with an independent replica. Do not share state between
// nodes; all interaction takes place through the port in contract.go.
type nodeStarter struct {
	initial []string
}

func NewNode(config Config, disk []byte) Node {
	return &nodeStarter{initial: config.Initial}
}

func (n *nodeStarter) Step(event Event) Effects {
	return Effects{View: View{Members: n.initial, Values: map[string]string{}}}
}
