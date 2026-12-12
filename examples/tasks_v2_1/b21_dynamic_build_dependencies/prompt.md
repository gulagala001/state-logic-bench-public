# Make a build workspace safe to reuse

A team reuses its build workspace between edits. Some target inputs are only
known after scanning the current workspace, including requirements on outputs
of other targets. Users can request several targets together. A repeat build
must be as trustworthy as a clean build without doing clean-build amounts of work.

Design the coordinator behind the supplied build-world boundary. A requested
target should use the current inputs even on a cold workspace and when a scan
changes which generated inputs it needs. Don't redo a compile merely because
some unrelated or formerly required input changed. A no-op request should not
recompile anything. Targets have deterministic outputs for the same inputs.

Source files or artifacts can disappear between requests. Recover missing
artifacts from available inputs. If a target has missing inputs or circular
requirements, report it unavailable instead of claiming that a stale artifact
is current. Still complete independent targets, and let the next build work
once the problem is corrected. The order of a request batch should not
change which outputs users receive.

Implement `BuildController` in `solution.py`. Its internal state and design
are up to you. The supplied world owns the bytes and the physical compiler;
you decide what to build and when.
