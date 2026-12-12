# Bytes come out of order when reading a chained buffer

I use `Buf::chain` to combine two buffers and pass the slices returned by
`chunks_vectored` to a vectored writer. When the first `Buf` is a custom buffer
that exposes only a prefix of its unread bytes on a single call, the writer
can receive bytes from the second buffer before the rest of the first. If I
then call `advance` with the number of bytes written, my output can miss some
of the original bytes and repeat others.

I expect the returned slices, read in order, to form a contiguous prefix of
the combined unread bytes. A call can return fewer bytes than `remaining()`;
repeating the write and advance should still produce the original two buffers
in order. Please fix this without changing the public API.
