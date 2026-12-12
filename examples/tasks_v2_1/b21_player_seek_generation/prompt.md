# Keep video playback coherent during rapid seeking

A viewer can drag the playback position again before the decoder finishes the
previous jump. The decoder and display live on different threads, so a frame
or an end notification from an abandoned jump can already be in flight.

Design the playback boundary between user seek requests, decoder callbacks and
the viewer's display. Start a decode at each requested position. From the
moment the viewer chooses a new position, abandoned decodes must not replace
the picture or end playback. While the current decode is active, display its
frames as they arrive. Its real end must reach the viewer once, even if it
ends without a frame. Do not display new frames from a finished decode.
Seeking after the end must work again, even to the same position.

The adapter gives each decode an opaque handle, shared by its frame and end
callbacks. Events are delivered serially to your controller; callbacks may
already be queued when a new seek is delivered. The decoder handles media
format, timing and the requested seek position. Implement the controller, not
the decoder or a user interface.
