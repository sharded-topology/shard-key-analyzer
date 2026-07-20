"""Value sources: sampled shard-key values from files or a live MySQL/VTGate DSN.

Everything the analyser needs is a :class:`ValueSample` -- a column name plus the
raw sampled values, nulls included.  File formats are detected from the extension
and sniffed from the content, so the same ``--input`` flag handles CSV, TSV, JSON
arrays and plain newline-delimited values.

Live sampling goes through :class:`DatabaseClient`, an abstract two-method
protocol.  :class:`PyMySQLClient` is the real implementation; :class:`FakeClient`
is used by the tests and keeps the entire test suite offline.
"""

from __future__ import annotations

import contextlib
import csv
import io
import json
import re
from abc import ABC, abstractmethod
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlparse

__all__ = [
    "ValueSample",
    "SourceError",
    "load_values",
    "load_samples",
    "DatabaseClient",
    "FakeClient",
    "PyMySQLClient",
    "DSN",
    "parse_dsn",
    "sample_from_database",
    "build_sample_query",
]

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
_NULL_TOKENS = {"", "null", "\\n", "none", "nil"}


class SourceError(ValueError):
    """Raised when input data cannot be read or interpreted."""


@dataclass
class ValueSample:
    """A sampled column: its name, its values, and where it came from."""

    column: str
    values: list[Any] = field(default_factory=list)
    origin: str = "unknown"

    def __len__(self) -> int:
        return len(self.values)

    @property
    def null_count(self) -> int:
        """Number of NULL / empty-string values in the sample."""
        return sum(1 for value in self.values if is_null(value))

    @property
    def non_null(self) -> list[Any]:
        """The sample with NULL / empty values removed."""
        return [value for value in self.values if not is_null(value)]


def is_null(value: Any) -> bool:
    """True for values Vitess would treat as NULL or as an unusable empty key."""
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() in _NULL_TOKENS
    if isinstance(value, bytes):
        return value.strip() == b""
    return False


def _coerce(text: str) -> Any:
    """Keep integers as integers so the numeric vindexes see real uint64s."""
    stripped = text.strip()
    if stripped and (stripped.isdigit() or (stripped[0] == "-" and stripped[1:].isdigit())):
        try:
            return int(stripped)
        except ValueError:  # pragma: no cover - isdigit already guarantees this
            return stripped
    return stripped


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise SourceError(f"input file not found: {path}") from exc
    except OSError as exc:
        raise SourceError(f"cannot read {path}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise SourceError(f"{path} is not valid UTF-8 text: {exc}") from exc


def _load_json(text: str, path: Path) -> dict[str, list[Any]]:
    try:
        document = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SourceError(f"invalid JSON in {path}: {exc}") from exc
    if isinstance(document, list):
        if document and isinstance(document[0], dict):
            columns: dict[str, list[Any]] = {}
            for row in document:
                if not isinstance(row, dict):
                    raise SourceError(f"{path}: mixed row types in JSON array")
                for key, value in row.items():
                    columns.setdefault(key, []).append(value)
            return columns
        return {"value": list(document)}
    if isinstance(document, dict):
        if all(isinstance(v, list) for v in document.values()) and document:
            return {str(k): list(v) for k, v in document.items()}
        raise SourceError(f"{path}: JSON object must map column names to arrays")
    raise SourceError(f"{path}: JSON must be an array or an object of arrays")


def _load_delimited(text: str, path: Path, delimiter: str | None) -> dict[str, list[Any]]:
    sample = text[:8192]
    if delimiter is None:
        delimiter = "\t" if path.suffix.lower() == ".tsv" else ","
        if path.suffix.lower() not in {".csv", ".tsv"}:
            try:
                delimiter = csv.Sniffer().sniff(sample, delimiters=",\t;|").delimiter
            except csv.Error:
                delimiter = ","
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows = [row for row in reader if row and any(cell.strip() for cell in row)]
    if not rows:
        raise SourceError(f"{path} contains no data rows")

    header = rows[0]
    has_header = all(_IDENTIFIER.match(cell.strip()) for cell in header if cell.strip())
    if has_header and len(rows) > 1:
        names = [cell.strip() for cell in header]
        body = rows[1:]
    else:
        names = [f"column_{i + 1}" if i else "value" for i in range(len(header))]
        body = rows

    columns: dict[str, list[Any]] = {name: [] for name in names}
    for row in body:
        for index, name in enumerate(names):
            columns[name].append(_coerce(row[index]) if index < len(row) else None)
    return columns


def load_samples(
    path: str | Path, delimiter: str | None = None
) -> dict[str, ValueSample]:
    """Load every column from *path* as a mapping of column name to sample.

    Supports ``.json`` (array of scalars, array of row objects, or an object of
    arrays), ``.csv``/``.tsv`` (header auto-detected), and any other extension as
    newline-delimited single-column values.
    """
    file_path = Path(path)
    text = _read_text(file_path)
    suffix = file_path.suffix.lower()

    if suffix == ".json":
        columns = _load_json(text, file_path)
    elif suffix in {".csv", ".tsv"} or ("," in text[:8192] or "\t" in text[:8192]):
        columns = _load_delimited(text, file_path, delimiter)
    else:
        columns = {
            "value": [_coerce(line) for line in text.splitlines() if line.strip() != ""]
        }

    if not columns:
        raise SourceError(f"{file_path} contains no columns")
    origin = str(file_path)
    return {
        name: ValueSample(column=name, values=values, origin=origin)
        for name, values in columns.items()
    }


def load_values(
    path: str | Path, column: str | None = None, delimiter: str | None = None
) -> ValueSample:
    """Load a single column from *path*.

    When *column* is ``None`` the file must be single-column (or the sole column is
    used).  Raises :class:`SourceError` listing the available columns otherwise.
    """
    samples = load_samples(path, delimiter=delimiter)
    if column is None:
        if len(samples) == 1:
            return next(iter(samples.values()))
        available = ", ".join(sorted(samples))
        raise SourceError(
            f"{path} has multiple columns ({available}); select one with --candidate/--column"
        )
    if column not in samples:
        available = ", ".join(sorted(samples))
        raise SourceError(f"column {column!r} not found in {path}; available: {available}")
    return samples[column]


# --------------------------------------------------------------------------- #
# Live sampling
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class DSN:
    """A parsed ``mysql://user:pass@host:port/database`` connection string."""

    host: str = "127.0.0.1"
    port: int = 3306
    user: str = "root"
    password: str = ""
    database: str = ""
    options: dict[str, str] = field(default_factory=dict)

    def redacted(self) -> str:
        """The DSN with the password removed, safe to print in a report."""
        auth = f"{self.user}@" if self.user else ""
        return f"mysql://{auth}{self.host}:{self.port}/{self.database}"


def parse_dsn(text: str) -> DSN:
    """Parse a MySQL/VTGate DSN into a :class:`DSN`.

    Accepts ``mysql://user:pass@host:3306/keyspace`` and the driver-style
    ``user:pass@tcp(host:3306)/keyspace``.
    """
    if not text:
        raise SourceError("empty DSN")
    go_style = re.match(r"^(?P<cred>[^@]*)@tcp\((?P<addr>[^)]+)\)/(?P<db>.*)$", text)
    if go_style:
        user, _, password = go_style.group("cred").partition(":")
        host, _, port = go_style.group("addr").partition(":")
        database, _, query = go_style.group("db").partition("?")
        return DSN(
            host=host or "127.0.0.1",
            port=int(port or 3306),
            user=user or "root",
            password=password,
            database=database,
            options=dict(parse_qsl(query)),
        )

    parsed = urlparse(text if "://" in text else f"mysql://{text}")
    if parsed.scheme not in {"mysql", "vitess", "vtgate"}:
        raise SourceError(
            f"unsupported DSN scheme {parsed.scheme!r}; use mysql:// (VTGate speaks the MySQL protocol)"
        )
    try:
        port = parsed.port or 3306
    except ValueError as exc:
        raise SourceError(f"invalid port in DSN: {exc}") from exc
    return DSN(
        host=parsed.hostname or "127.0.0.1",
        port=port,
        user=unquote(parsed.username or "root"),
        password=unquote(parsed.password or ""),
        database=parsed.path.lstrip("/"),
        options=dict(parse_qsl(parsed.query)),
    )


def _quote_identifier(name: str) -> str:
    """Backtick-quote a table or column identifier, rejecting unsafe input."""
    parts = name.split(".")
    for part in parts:
        if not _IDENTIFIER.match(part):
            raise SourceError(
                f"refusing to build a query with identifier {name!r}: "
                "only [A-Za-z_][A-Za-z0-9_$]* segments are allowed"
            )
    return ".".join(f"`{part}`" for part in parts)


def build_sample_query(
    table: str,
    columns: Sequence[str],
    limit: int,
    where: str | None = None,
    order_by: str | None = None,
) -> str:
    """Build the sampling ``SELECT``.

    Identifiers are validated and backtick-quoted; *where* and *order_by* are
    passed through verbatim and are the caller's responsibility (they come from
    the operator's own command line, not from data).
    """
    if limit < 1:
        raise SourceError("sample limit must be at least 1")
    select_list = ", ".join(_quote_identifier(column) for column in columns)
    query = f"SELECT {select_list} FROM {_quote_identifier(table)}"
    if where:
        query += f" WHERE {where}"
    if order_by:
        query += f" ORDER BY {order_by}"
    return f"{query} LIMIT {int(limit)}"


class DatabaseClient(ABC):
    """Minimal read-only database client used for live sampling."""

    @abstractmethod
    def query(self, sql: str) -> list[tuple[Any, ...]]:
        """Execute *sql* and return the result rows as tuples."""

    @abstractmethod
    def close(self) -> None:
        """Release the underlying connection."""

    def __enter__(self) -> DatabaseClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


class FakeClient(DatabaseClient):
    """In-memory client that replays canned results. Used by the tests and demos."""

    def __init__(self, rows: Iterable[Sequence[Any]] | None = None) -> None:
        self._rows = [tuple(row) for row in (rows or [])]
        self.queries: list[str] = []
        self.closed = False

    def query(self, sql: str) -> list[tuple[Any, ...]]:
        """Record *sql* and return the canned rows."""
        if self.closed:
            raise SourceError("client is closed")
        self.queries.append(sql)
        return list(self._rows)

    def close(self) -> None:
        """Mark the fake client closed."""
        self.closed = True


class PyMySQLClient(DatabaseClient):
    """Real client backed by PyMySQL. Speaks to MySQL or directly to VTGate."""

    def __init__(self, dsn: DSN, connect_timeout: int = 10) -> None:
        try:
            import pymysql
        except ImportError as exc:  # pragma: no cover - dependency is in requirements.txt
            raise SourceError(
                "PyMySQL is required for --dsn sampling; install requirements.txt"
            ) from exc
        try:
            self._connection = pymysql.connect(
                host=dsn.host,
                port=dsn.port,
                user=dsn.user,
                password=dsn.password,
                database=dsn.database or None,
                connect_timeout=connect_timeout,
                read_timeout=connect_timeout * 6,
                charset=dsn.options.get("charset", "utf8mb4"),
            )
        except Exception as exc:  # noqa: BLE001 - driver raises a wide family of errors
            raise SourceError(f"cannot connect to {dsn.redacted()}: {exc}") from exc

    def query(self, sql: str) -> list[tuple[Any, ...]]:
        """Execute *sql* through PyMySQL and return the rows."""
        try:
            with self._connection.cursor() as cursor:
                cursor.execute(sql)
                return list(cursor.fetchall())
        except Exception as exc:  # noqa: BLE001 - driver raises a wide family of errors
            raise SourceError(f"query failed: {exc}") from exc

    def close(self) -> None:
        """Close the PyMySQL connection."""
        # Closing must never mask the real error the caller is handling.
        with contextlib.suppress(Exception):
            self._connection.close()


def sample_from_database(
    client: DatabaseClient,
    table: str,
    columns: Sequence[str],
    limit: int,
    where: str | None = None,
    order_by: str | None = None,
) -> dict[str, ValueSample]:
    """Sample *columns* from *table* through *client* and return one sample each."""
    if not columns:
        raise SourceError("at least one column must be sampled")
    sql = build_sample_query(table, columns, limit, where=where, order_by=order_by)
    rows = client.query(sql)
    origin = f"{table} via live sample (LIMIT {limit})"
    samples = {
        name: ValueSample(column=name, values=[], origin=origin) for name in columns
    }
    for row in rows:
        for index, name in enumerate(columns):
            samples[name].values.append(row[index] if index < len(row) else None)
    return samples
