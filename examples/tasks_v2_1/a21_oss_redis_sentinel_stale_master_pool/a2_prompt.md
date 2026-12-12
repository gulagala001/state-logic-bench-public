# Async Redis traffic still reaches the previous master after failover

Our application uses an async Redis client with a shared Sentinel master
connection pool. During a failover, one request is still running against the
previous master. A concurrent request reaches the newly promoted master, but
after the first request finishes, later requests through the same pool can
reach the previous master again. A fresh client reaches the new master. If the
old master is still reachable and accepts writes, those writes can succeed
without appearing on the new master.

Please fix the misrouting so that once the pool has seen the new master, later
requests use it instead of reverting to the previous one.
