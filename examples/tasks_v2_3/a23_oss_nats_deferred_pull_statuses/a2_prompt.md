# JetStream: missing pull statuses on a shared reply subject

Our client keeps several pulls outstanding against the same JetStream cluster
consumer and reuses one reply subject for them. When delivery replication
lags, we still receive the messages once the cluster catches up, but some of
the pull status replies never arrive. We've seen only the last status come
through. The client then thinks an earlier pull is still outstanding and stops
refilling until it recovers.

Please make sure the client receives each status reply it is owed, in order,
without changing normal message delivery or pull behavior. Clients also rely
on the usual no-messages, timeout, and batch or byte-limit responses (404,
408, and 409).
