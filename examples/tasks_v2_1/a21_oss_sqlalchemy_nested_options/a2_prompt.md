# A savepoint breaks the session’s first connection request

We use SQLAlchemy ORM sessions with savepoints so one operation can fail
without discarding the rest of a transaction. If we open a savepoint before
running any SQL and request a connection from the session with an isolation
level the database supports, the request fails as though it were already too
late to set isolation. The same first request works without the savepoint.

There’s another surprise when the surrounding transaction has already used a
connection with a logging token. If we ask the session for a different token
inside a savepoint, it warns that the new options were ignored, but later
statements can show the new token anyway.

A first connection request should honor the requested options just as it does
without a savepoint. When the session warns that options were ignored, those
options should have no effect. Fix the regression without breaking ordinary
transactions or the ability to roll back only the work inside a savepoint.
Submit only the repair.
