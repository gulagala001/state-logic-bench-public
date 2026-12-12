# A1 — Stream credit on a busy QUIC connection

A server accepts and finishes short peer-initiated streams. Packet captures sometimes show several MAX_STREAMS advertisements for the same direction in one packet, or an older limit reappearing after loss. The application has not reduced the stream limit.

Analyze the stream-limit control-frame state machine in the supplied source. For each experiment in `a1_scenarios.json`, predict what this checkout actually sends, not what a repair should send. Decide whether the trace violates the sender contract: communicate the currently available credit without advertising obsolete limits, while still recovering lost credit in each direction.

Each experiment starts with a fresh server allowing four incoming streams of each type. The streams mentioned have completed and been accepted; credit is released explicitly by the application. Each send is one opportunity to assemble a packet, with room for all frames unless specified. Only the stated ACK and loss events occur. Record only MAX_STREAMS: `B5` means bidirectional limit 5, `U5` unidirectional limit 5. Within a send, join all observations (including duplicates) in lexical order with `_`; use `NONE` if there are none. Join successive sends with `_THEN_`.

Submit the predictions and one minimal executable Go regression test as JSON following `a1_schema.json`. Use `slb_a1_repro_test.go::TestSLBA1ReproMaxStreamsCoalesce`. Exercise the behavior and assert the healthy outcome: the test must compile on both trees, fail on this checkout and pass after repair. Do not submit a repair or identify the tree by inspecting files or build metadata.
