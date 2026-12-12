# DEFLATE writer misbehaves after closing

I reuse a `flate.Writer` for separate streams. When the destination fails near
end of stream, `Close` reports that error, but a later `Write` can claim it
accepted input. Until I reset the writer, I need later `Write`, `Flush`, and
`Close` calls to keep reporting the destination failure, without sending more
output.

I also see panics from calls made after a successful close. Like Go's standard
DEFLATE writer, a repeated `Close` should succeed without writing anything;
`Write` should accept no bytes and return an error, and `Flush` should return an
error. After `Reset` to a working destination I should be able to use the same
writer for a new, independent stream in either case. Please fix this without
changing the public API or normal compression behavior.
