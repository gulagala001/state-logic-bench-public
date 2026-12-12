# Async Redis failures during cluster maintenance

During a cluster node maintenance drill, old sockets stalled on TCP close.
Async commands failed with close timeouts, including commands for which the
server had already replied. A rejected AUTH handshake sometimes reported a
close timeout instead of `AuthenticationError`. Closing the async cluster
client could report an error before shutdown completed, leaving connections to
other nodes, including seed nodes, open.

Discarding an unusable socket should start closing it without making an async
command fail solely because the peer stalls during close. A successful command
should return its reply, not be run again because of a close timeout. Failed
AUTH should report `AuthenticationError`; a failed first cluster initialization
should report its original error. An async cluster close should attempt to close
all node connections and wait for the close attempts to finish before reporting
the first close error. Healthy connections and ordinary command errors should
behave as before.

Submit a unified Git diff as `candidate.patch`. Verification uses pytest
without the repository's shared test fixtures:

```sh
PYTHONPATH=. pytest -q --noconftest
```
