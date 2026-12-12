package main

import "context"

// A read of an immutable editor snapshot returns file text and presence.
// Absent and present-but-empty are distinct. Paths and all tool values are UTF-8.
type ReadFile func(path string) (string, bool)

// The IDE provides a thread-safe toolchain. Calls do not reenter the builder.
type Tools interface {
	// Fast, deterministic for the files actually read, including failed lookups.
	// Returns the exact compiler recipe and ordered imports (possibly repeated).
	Scan(unit string, read ReadFile) (recipe string, imports []string, err error)

	// Expensive. Supply the imported artifacts in order. Successful output is
	// deterministic for these three inputs; different recipes may give equal
	// artifacts. Cancellation is cooperative: a reply may arrive late.
	Compile(ctx context.Context, unit, recipe string, artifacts []string) (string, error)

	// Nonblocking. A non-nil error reports failure instead of a product.
	Finish(request, artifact string, err error)
}

// Start and Cancel are called in order. Neither may wait for compilation.
// Upon return from Start the request is live (or already finished), including
// its interest in shared work. Request IDs are unique within the session.
type Builder interface {
	Start(request, target string, read ReadFile)
	Cancel(request string) bool // true only when withdrawing a live request
}
