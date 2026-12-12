# Keep the incident timeline intact

Finish the Go log relay. Operators notice gaps and repeated lines when applications rotate logs
while a downstream consumer falls behind. We cannot change the writers or pause them for restarts.

Build with `go build .`. Run with `--port PORT --input-dir IN --data-dir STATE` on loopback;
`GET /health` signals readiness. Only STATE is yours to write. No network dependencies.
A source (letters, digits, hyphens) writes IN/name.log. Rotation renames it to name.log.1,
shifting older numbered copies up, and starts a fresh name.log. These regular files stay
available on one filesystem. Writers may keep appending through old handles. Ignore unrelated files.
Read from the beginning, including existing archives. Preserve order within each file;
different generations may interleave. A complete record is UTF-8 text ending in LF.
Deliver the text without that LF, even blank, repeated or long lines (up to 256 KiB).
An unfinished line may span writes, a rotation and a restart.

`GET /streams/{name}/next?wait_ms=N` returns the next record as JSON `{token,line}`
(two strings), or 204 when still empty after waiting up to N milliseconds (0 for a snapshot).
Wake waiting readers on new data. Until acknowledged, all readers of a source see the
same record with the same globally unique nonempty token. Never skip ahead for a slow reader.
`POST /streams/{name}/ack` with JSON `{token}` advances that source exactly once if it
matches the delivered head (2xx); reject stale, repeated and foreign tokens (4xx).
Long polls and stalled consumers must not hold up unrelated sources or acknowledgements.
A forced stop must not forget acknowledgements or change outstanding deliveries. On restart,
pick up unread records including those appended or rotated while the relay was down.
