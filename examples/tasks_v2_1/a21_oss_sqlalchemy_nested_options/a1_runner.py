"""Replay A1 against the SQLAlchemy source tree in the current workspace.

Stdout is the native grader's scenario-id -> outcome-token map. A probe that
cannot establish one of the documented observations exits with evidence instead
of guessing a token. No install, external database, or upstream monkeypatch.
"""
from __future__ import annotations

from dataclasses import dataclass
from importlib.machinery import EXTENSION_SUFFIXES
from importlib.util import find_spec
import json
from pathlib import Path
import sqlite3
import sys
import warnings


def workspace_package() -> Path:
    if any(name == "sqlalchemy" or name.startswith("sqlalchemy.") for name in sys.modules):
        raise RuntimeError("A1 runner must start before any SQLAlchemy imports")
    root = Path.cwd() / "lib" / "sqlalchemy"
    for file in (root / "__init__.py", root / "orm" / "session.py"):
        if not file.is_file() or file.resolve() != file:
            raise RuntimeError(f"Expected workspace SQLAlchemy source file: {file}")
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(root.parent))
    spec = find_spec("sqlalchemy")
    if spec is None or spec.origin is None or Path(spec.origin).resolve() != root / "__init__.py":
        raise RuntimeError(f"Expected SQLAlchemy from {root}, not {spec!r}")
    return root


PACKAGE = workspace_package()

from sqlalchemy import create_engine, event, exc, text
from sqlalchemy.orm import Session
import sqlalchemy.orm.session as session_source


def check_provenance() -> None:
    if Path(session_source.__file__).resolve() != PACKAGE / "orm" / "session.py":
        raise RuntimeError(f"Unexpected Session source: {session_source.__file__}")
    for name, module in tuple(sys.modules.items()):
        if name != "sqlalchemy" and not name.startswith("sqlalchemy."):
            continue
        origin = getattr(module, "__file__", None)
        if origin is None:
            # Namespace packages have paths rather than files.
            paths = tuple(getattr(module, "__path__", ()))
            if paths and all(Path(path).resolve().is_relative_to(PACKAGE) for path in paths):
                continue
            raise RuntimeError(f"Cannot verify provenance of {name}: {paths!r}")
        if not Path(origin).resolve().is_relative_to(PACKAGE) or origin.endswith(tuple(EXTENSION_SUFFIXES)):
            raise RuntimeError(f"Expected pure Python workspace module for {name}, got {origin}")


ISOLATION = "READ UNCOMMITTED"
DEFAULT = "SERIALIZABLE"
IGNORED = "Connection is already established for the given bind; execution_options ignored"
ISOLATION_ERROR = (
    "This connection has already initialized a SQLAlchemy Transaction() object via "
    "begin() or autobegin; isolation_level may not be altered unless rollback() or "
    "commit() is called first."
)


def sqlite_engine():
    return create_engine("sqlite+pysqlite://", module=sqlite3)


@dataclass
class Observation:
    # Split setup from the final request; a counted callback can precede failure.
    setup_events: list[dict[str, str]]
    request_events: list[dict[str, str]]
    ignored_warning_count: int = 0
    token: str | None = None
    query_result: int | None = None
    actual_isolation: str | None = None
    error: str | None = None


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def connection_case(*, depth: int, options: dict[str, str], enclosing: bool = False,
                    repeat: bool = False, direct: bool = False) -> Observation:
    engine = sqlite_engine()
    setup_events: list[dict[str, str]] = []
    request_events: list[dict[str, str]] = []
    current_events = setup_events
    begun = []
    option_connections = []

    @event.listens_for(engine, "set_connection_execution_options")
    def record_options(connection, applied):
        current_events.append(dict(applied))
        option_connections.append(connection)

    prior = received = None
    observed = Observation(setup_events, request_events)
    try:
        with warnings.catch_warnings(record=True) as caught, Session(engine) as session:
            warnings.simplefilter("always")

            @event.listens_for(session, "after_begin")
            def record_begin(_session, transaction, connection):
                begun.append((transaction, connection))

            if enclosing:
                prior = session.connection(execution_options={"logging_token": "original"})
            stack = [session.begin_nested() for _ in range(depth)]
            require(
                len(begun) == int(enclosing),
                f"Opening logical savepoints unexpectedly provisioned a bind: depth={depth}, "
                f"enclosing={enclosing}, begin events={len(begun)}",
            )
            if repeat:
                prior = session.connection(execution_options={"logging_token": "original"})
            require(not caught, f"Unexpected warnings during setup: {[str(w.message) for w in caught]!r}")
            current_events = request_events
            if direct:
                # This acquisition itself makes no option request.
                connection = session.connection()
                require(not request_events and not caught, f"Optionless request had side effects: {observed!r}")
                received = connection.execution_options(**options)
                require(received is connection, "Direct execution_options did not return the same connection")
            else:
                try:
                    received = session.connection(execution_options=options)
                except exc.InvalidRequestError as error:
                    if (
                        depth != 1 or enclosing or repeat or options != {"isolation_level": ISOLATION}
                        or type(error) is not exc.InvalidRequestError or str(error) != ISOLATION_ERROR
                    ):
                        raise
                    observed.error = type(error).__name__
            if received is not None:
                observed.query_result = received.scalar(text("SELECT 42"))
                observed.actual_isolation = received.get_isolation_level()
                observed.token = received.get_execution_options().get("logging_token")
                require(type(observed.query_result) is int, f"Unexpected SQLite scalar type: {observed!r}")

            # Public AfterBegin reports enrollment in each transaction scope.
            # On the known error only the root has enrolled; the logical child
            # is still current and active, but has no physical SAVEPOINT.
            root = session.get_transaction()
            nested = session.get_nested_transaction()
            expected_transactions = [root] + (stack if received is not None else [])
            transactions = [transaction for transaction, _ in begun]
            evidence = (
                f"options={options!r}, observation={observed!r}, depth={depth}, "
                f"after_begin_nested={[tx.nested for tx in transactions]!r}"
            )
            require(transactions == expected_transactions and bool(begun), f"Wrong bind enrollment: {evidence}")
            shared = begun[0][1]
            require(
                all(conn is shared for _, conn in begun)
                and all(conn is shared for conn in option_connections)
                and (prior is None or prior is shared)
                and (received is None or received is shared),
                f"Transaction scopes or option events used different connections: {evidence}",
            )
            require(
                root is not None and root.is_active and shared.in_transaction()
                and nested is (stack[-1] if stack else None) and all(tx.is_active for tx in stack)
                and shared.in_nested_transaction() == (bool(depth) and received is not None),
                f"Unexpected live transaction/savepoint after the request: {evidence}",
            )
            if observed.error is not None:
                root_isolation = shared.get_isolation_level()
                require(
                    root_isolation == ISOLATION,
                    f"First application did not take effect before the rejection: {root_isolation!r}; {evidence}",
                )
            request_warnings = len(caught)
        require(len(caught) == request_warnings, f"Unexpected warnings during Session close: {caught[request_warnings:]!r}")
        unexpected = [
            (warning.category.__name__, str(warning.message)) for warning in caught
            if warning.category is not exc.SAWarning or str(warning.message) != IGNORED
        ]
        require(not unexpected, f"Unexpected warnings: {unexpected!r}; {observed!r}")
        observed.ignored_warning_count = len(caught)
        return observed
    finally:
        engine.dispose()


def savepoint_rollback() -> str:
    engine = sqlite_engine()
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE work_log (label VARCHAR(80))"))
        with Session(engine) as session:
            with session.begin() as root:
                session.execute(text("INSERT INTO work_log VALUES ('outer-before')"))
                connection = session.connection()
                nested = session.begin_nested()
                session.execute(text("INSERT INTO work_log VALUES ('discarded')"))
                require(connection.in_nested_transaction(), "Nested write did not enroll a SAVEPOINT")
                nested.rollback()
                require(
                    not nested.is_active and root.is_active and session.get_transaction() is root
                    and not session.in_nested_transaction() and session.connection() is connection
                    and connection.in_transaction() and not connection.in_nested_transaction(),
                    "SAVEPOINT rollback failed to restore the same bound root",
                )
                session.execute(text("INSERT INTO work_log VALUES ('outer-after')"))
            require(
                session.get_transaction() is None and connection.closed,
                "Root commit did not clear the active scope and close its Connection",
            )
        with engine.connect() as connection:
            rows = list(connection.scalars(text("SELECT label FROM work_log ORDER BY rowid")))
        require(rows == ["outer-before", "outer-after"], f"Unexpected committed rows: {rows!r}")
        return "OUTER_WORK_ONLY"
    finally:
        engine.dispose()


def classify(observed: Observation, **profiles: Observation) -> str:
    for token, profile in profiles.items():
        if observed == profile:
            return token
    raise RuntimeError(f"Unknown observation {observed!r}; recognized profiles: {profiles!r}")


def success(setup: list[dict[str, str]], request: list[dict[str, str]], *,
            warnings: int = 0, token: str | None = None, isolation: str = DEFAULT) -> Observation:
    return Observation(setup, request, warnings, token, query_result=42, actual_isolation=isolation)


def observe() -> dict[str, str]:
    fresh = {"logging_token": "fresh"}
    original = {"logging_token": "original"}
    different = {"logging_token": "different"}
    isolation = {"isolation_level": ISOLATION}
    fresh_once = success([], [fresh], token="fresh")
    isolation_once = success([], [isolation], isolation=ISOLATION)
    reuse_original = success([original], [], warnings=1, token="original")
    return {
        "root_first": classify(
            connection_case(depth=0, options=fresh), FRESH_TOKEN_ONE_EVENT=fresh_once,
        ),
        "nested_first": classify(
            connection_case(depth=1, options=fresh), FRESH_TOKEN_ONE_EVENT=fresh_once,
            FRESH_TOKEN_TWO_EVENTS=success([], [fresh, fresh], token="fresh"),
        ),
        "double_nested_first": classify(
            connection_case(depth=2, options=fresh), FRESH_TOKEN_ONE_EVENT=fresh_once,
            FRESH_TOKEN_THREE_EVENTS=success([], [fresh, fresh, fresh], token="fresh"),
        ),
        "nested_first_isolation": classify(
            connection_case(depth=1, options=isolation), NONDEFAULT_ISOLATION_ONE_EVENT=isolation_once,
            ISOLATION_REJECTED_TWO_EVENTS=Observation(
                [], [isolation, isolation], error="InvalidRequestError",
            ),
        ),
        "root_first_isolation": classify(
            connection_case(depth=0, options=isolation), NONDEFAULT_ISOLATION_ONE_EVENT=isolation_once,
        ),
        "existing_enclosing": classify(
            connection_case(depth=1, options=different, enclosing=True),
            WARN_ORIGINAL_TOKEN_ONE_EVENT=reuse_original,
            WARN_CHANGED_TOKEN_TWO_EVENTS=success([original], [different], warnings=1, token="different"),
        ),
        "same_savepoint_repeat": classify(
            connection_case(depth=1, options=different, repeat=True),
            WARN_ORIGINAL_TOKEN_ONE_EVENT=reuse_original,
            WARN_ORIGINAL_TOKEN_TWO_EVENTS=success([original, original], [], warnings=1, token="original"),
        ),
        "root_repeat": classify(
            connection_case(depth=0, options=different, repeat=True),
            WARN_ORIGINAL_TOKEN_ONE_EVENT=reuse_original,
        ),
        "direct_connection": classify(
            connection_case(depth=1, options=different, enclosing=True, direct=True),
            CHANGED_TOKEN_TWO_EVENTS=success([original], [different], token="different"),
        ),
        "savepoint_rollback": savepoint_rollback(),
    }


if __name__ == "__main__":
    check_provenance()
    outcomes = observe()
    check_provenance()  # Include any lazily imported dialect modules.
    print(json.dumps(outcomes, sort_keys=True))
