"""
DBAPI 2.0 (PEP 249) compliant interface for Opteryx (opteryx.app).

This module implements a minimal DBAPI 2.0 interface that communicates
with the Opteryx data service via HTTP. It provides Connection and Cursor
classes that translate SQL queries into HTTP requests.
"""

from __future__ import annotations

import datetime
import decimal
import json
import logging
import math
import re
import time
from importlib.metadata import version
from typing import Any
from typing import Dict
from typing import List
from typing import Optional
from typing import Sequence
from typing import Tuple
from typing import Union
from urllib.parse import quote
from urllib.parse import urljoin
from concurrent.futures import ThreadPoolExecutor

import requests

logger = logging.getLogger("sqlalchemy.dialects.opteryx")

try:
    __version__ = version("opteryx-sqlalchemy")
except Exception:
    __version__ = "unknown"

# Module globals required by PEP 249
apilevel = "2.0"
threadsafety = 1  # Threads may share the module, but not connections
paramstyle = "named"  # Named style: WHERE name=:name

# Refresh the client-credentials token this many seconds before its reported
# expiry, so an in-flight request doesn't race against the token expiring.
_TOKEN_EXPIRY_SKEW_SECONDS = 30.0

# Rows requested per results page. OData serves up to 25,000 rows a page
# (its $top limit). Fewer, larger pages read a large result faster: 531k rows
# took 2.0s in 25,000-row pages against 3.2s in 10,000-row ones.
_DEFAULT_PAGE_ROWS = 25_000
_MIN_RESULTS_PAGE = 100
_MAX_RESULTS_PAGE = 25_000

# A page that fails with one of these, or with a dropped connection or timeout,
# is asked for once more after a short pause before the read gives up. Reading
# a page changes nothing, so asking twice is safe.
_RETRYABLE_STATUS = frozenset({500, 502, 503, 504})
_PAGE_RETRY_DELAY_SECONDS = 0.5

# Long-polling. The poll asks /results with `wait`, and the jobs service holds
# the request until the statement's state changes: a finished statement is
# noticed within ~100ms instead of up to one 2.5s backoff step later, and its
# first page arrives in that same response rather than after a separate
# /status call. The wait stays this far inside the request timeout so a held
# request is never cut off by it.
_LONG_POLL_MAX_WAIT_SECONDS = 20.0
_LONG_POLL_TIMEOUT_MARGIN_SECONDS = 5.0
# An answer that comes back sooner than this, with no state change, was not
# held (an older server, or its waiter cap was reached): back off as before.
_LONG_POLL_HELD_SECONDS = 0.5

# Pages of a fully-read result fetched at once. Each page is an independent
# request, so a large result reads in roughly 1/N of the time.
_PARALLEL_PAGE_READS = 4

# Rows are read from OData's /api/v4/job/{id}; the jobs service's /download is
# deprecated. OData reads a job's rows in the job's own order, and a $skip page
# from the files and row groups that hold it.
# result_format -> OData $format. JSON is OData's default and needs none.
_ODATA_FORMATS = {"json": None, "ndjson": "jsonl", "parquet": "parquet"}


class Error(Exception):
    """Base exception for DBAPI errors."""


class Warning(Exception):  # noqa: A001
    """Warning exception."""


class InterfaceError(Error):
    """Exception for interface errors."""


class DatabaseError(Error):
    """Exception for database errors."""


class DataError(DatabaseError):
    """Exception for data errors."""


class OperationalError(DatabaseError):
    """Exception for operational errors."""


class IntegrityError(DatabaseError):
    """Exception for integrity constraint errors."""


class InternalError(DatabaseError):
    """Exception for internal errors."""


class ProgrammingError(DatabaseError):
    """Exception for programming errors."""


class NotSupportedError(DatabaseError):
    """Exception for not supported operations."""


# Type constructors (required by PEP 249)
def Date(year: int, month: int, day: int) -> datetime.date:
    """Construct a date value."""
    return datetime.date(year, month, day)


def Time(hour: int, minute: int, second: int) -> datetime.time:
    """Construct a time value."""
    return datetime.time(hour, minute, second)


def Timestamp(
    year: int, month: int, day: int, hour: int, minute: int, second: int
) -> datetime.datetime:
    """Construct a timestamp value."""
    return datetime.datetime(year, month, day, hour, minute, second)


def Binary(string: bytes) -> bytes:
    """Construct a binary value."""
    return string


def _base_type_name(type_name: Any) -> str:
    """The type name without its detail: "TIMESTAMP[us]" -> "TIMESTAMP", "DECIMAL(15, 2)" -> "DECIMAL"."""
    if not isinstance(type_name, str):
        return ""
    return re.split(r"[\[(]", type_name, maxsplit=1)[0].strip().upper()


class DBAPITypeObject:
    """PEP 249 type object: compares equal to any type code in its group.

    Type codes in `Cursor.description` are the engine's SQL type names as the
    results API reports them (e.g. "TIMESTAMP[us]", "DECIMAL(15, 2)", "INT64").
    """

    def __init__(self, *names: str) -> None:
        self.names = frozenset(names)

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, DBAPITypeObject):
            return self.names == other.names
        return _base_type_name(other) in self.names

    def __ne__(self, other: Any) -> bool:
        return not self.__eq__(other)

    def __hash__(self) -> int:
        return hash(self.names)


STRING = DBAPITypeObject("VARCHAR", "NVARCHAR", "STRING", "IPV4")
BINARY = DBAPITypeObject("VARBINARY", "BLOB", "BINARY")
NUMBER = DBAPITypeObject(
    "INT8", "INT16", "INT32", "INT64", "UINT8", "UINT16", "UINT32", "UINT64",
    "FLOAT32", "FLOAT64", "DECIMAL", "BOOL",
)  # fmt: skip
DATETIME = DBAPITypeObject("TIMESTAMP", "DATE", "TIME")
ROWID = DBAPITypeObject()


# fromisoformat() before Python 3.11 accepts exactly 3 or 6 fractional digits
# and no "Z"; the engine can emit up to 9 (nanosecond timestamps).
_FRACTION = re.compile(r"\.(\d+)")


def _normalise_iso(text: str) -> str:
    text = text.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    match = _FRACTION.search(text)
    if match:
        digits = (match.group(1) + "000000")[:6]
        text = f"{text[: match.start()]}.{digits}{text[match.end() :]}"
    return text


def _to_timestamp(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return datetime.datetime.fromisoformat(_normalise_iso(value))
    except ValueError:
        return value


def _to_date(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return datetime.date.fromisoformat(value.strip()[:10])
    except ValueError:
        return value


def _to_time(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return datetime.time.fromisoformat(_normalise_iso(value))
    except ValueError:
        return value


def _to_decimal(value: Any) -> Any:
    # JSON carries decimals as numbers; repr() of the parsed float is the
    # shortest string that round-trips, so values with up to 15 significant
    # digits come back exactly as the server wrote them.
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, float):
        return decimal.Decimal(repr(value))
    if isinstance(value, (int, str)):
        try:
            return decimal.Decimal(value)
        except decimal.InvalidOperation:
            return value
    return value


_VALUE_CONVERTERS = {
    "TIMESTAMP": _to_timestamp,
    "DATE": _to_date,
    "TIME": _to_time,
    "DECIMAL": _to_decimal,
}


def _typed_parameter(value: Any) -> Dict[str, Any]:
    """A Python value as the typed parameter the jobs API requires: {"type", "value"}.

    The engine binds it as CAST(value AS type). None has no type, so it is sent as
    NULL, which binds as a bare NULL exactly as one written in the SQL would.
    """
    if value is None:
        return {"type": "NULL", "value": None}
    if isinstance(value, bool):  # before int: a bool IS an int
        return {"type": "BOOL", "value": value}
    if isinstance(value, int):
        return {"type": "INT64", "value": value}
    if isinstance(value, float):
        # JSON has no inf/nan; CAST reads them from text.
        return {"type": "FLOAT64", "value": value if math.isfinite(value) else repr(value)}
    if isinstance(value, decimal.Decimal):
        if not value.is_finite():
            raise NotSupportedError(f"DECIMAL has no {value}.")
        # DECIMAL has no default precision; take it from the value itself.
        sign, digits, exponent = value.as_tuple()
        scale = max(0, -exponent)
        precision = max(len(digits) + max(0, exponent), scale, 1)
        return {"type": f"DECIMAL({precision},{scale})", "value": format(value, "f")}
    if isinstance(value, datetime.datetime):  # before date: a datetime IS a date
        return {"type": "TIMESTAMP", "value": value.isoformat()}
    if isinstance(value, datetime.date):
        return {"type": "DATE", "value": value.isoformat()}
    if isinstance(value, datetime.time):
        return {"type": "TIME", "value": value.isoformat()}
    if isinstance(value, str):
        return {"type": "VARCHAR", "value": value}
    raise NotSupportedError(f"Cannot send a {type(value).__name__} parameter.")


# A ? is a placeholder only outside quotes and comments. Each alternative before
# the last matches a whole quoted string or comment, so a ? inside one is skipped.
_PLACEHOLDER_SCAN = re.compile(
    r"'(?:[^']|'')*'"  # string literal, '' escapes a quote
    r'|"(?:[^"]|"")*"'  # quoted identifier
    r"|`[^`]*`"  # backtick identifier
    r"|--[^\n]*"  # line comment
    r"|/\*.*?\*/"  # block comment
    r"|\?",
    re.DOTALL,
)


def _number_placeholders(operation: str) -> str:
    """Rewrite each ? placeholder as :p0, :p1, ... leaving ? in quotes and comments alone."""
    count = 0

    def replace(match: re.Match) -> str:
        nonlocal count
        if match.group() != "?":
            return match.group()
        count += 1
        return f":p{count - 1}"

    return _PLACEHOLDER_SCAN.sub(replace, operation)


def _converter_for(type_name: Any):
    """Python-value converter for a results-API type name, or None if JSON already fits."""
    return _VALUE_CONVERTERS.get(_base_type_name(type_name))


def _typed_page(payload: Dict[str, Any]) -> Dict[str, Any]:
    """A /results 200 body as the cursor's page dict: typed columns, columnar data, total_rows."""
    columns = [col for col in (payload.get("data") or []) if isinstance(col, dict)]
    result: Dict[str, Any] = {
        "columns": [{"name": col.get("name"), "type": col.get("type")} for col in columns],
        # A page past the end (or an empty result) declares its columns
        # without a values array; keep the columns, report no rows.
        "data": columns if any("values" in col for col in columns) else [],
    }
    if "total_rows" in payload:
        result["total_rows"] = payload["total_rows"]
    return result


def _redact_secret(value: Optional[str], visible: int = 4) -> str:
    """Redact a secret for logging, keeping only the last few characters visible.

    Enough is kept to distinguish one token from another across log lines
    (e.g. to confirm a refresh actually rotated the token) without letting a
    usable credential fragment end up in debug logs.
    """
    if not value:
        return "<empty>"
    if len(value) <= visible:
        return "*" * len(value)
    return f"{'*' * (len(value) - visible)}{value[-visible:]}"


class Cursor:
    """DBAPI 2.0 Cursor implementation for Opteryx."""

    def __init__(self, connection: "Connection") -> None:
        self._connection = connection
        self._jwt_token: Optional[str] = None
        self._description: Optional[
            List[Tuple[str, Any, None, None, None, None, Optional[bool]]]
        ] = None
        self._rowcount = -1
        self._rows: List[Tuple[Any, ...]] = []
        self._row_index = 0
        self._arraysize = 1
        self._closed = False
        self._statement_handle: Optional[str] = None
        # Set by execute_async: the job is submitted but not yet waited on.
        self._pending = False
        self._submitted_at = 0.0
        # Paging state for the current result set (see _fetch_results).
        self._total_rows: Optional[int] = None
        self._next_offset = 0
        self._more_pages = False
        self._page_size = _DEFAULT_PAGE_ROWS

        # Execution option placeholders (may be set by dialect.do_execute)
        self._opteryx_execution_options: dict = {}
        self._opteryx_stream_results_requested: bool = False
        self._opteryx_max_row_buffer: Optional[int] = None
        self._opteryx_result_format: str = "json"

        # Try to authenticate using client credentials (client credentials flow)
        # client_id is connection._username and client_secret is connection._token
        try:
            username = getattr(self._connection, "_username", None)
            secret = getattr(self._connection, "_token", None)
            token_expiry = getattr(self._connection, "_jwt_token_expiry", None)
            token_still_valid = token_expiry is None or time.time() < token_expiry
            if username and secret and self._connection._jwt_authenticated and token_still_valid:
                logger.debug("Reusing cached authentication token for user: %s", username)
                self._jwt_token = self._connection._jwt_token
            elif username and secret:
                logger.debug("Attempting client credentials authentication for user: %s", username)
                host = getattr(self._connection, "_host", "localhost")
                # Normalize domain and build auth host (auth.domain)
                try:
                    domain = self._connection._normalize_domain(host)
                except Exception as e:
                    logger.debug("Failed to normalize domain '%s': %s", host, e)
                    domain = host
                # Only add auth. prefix when domain looks like a DNS name (not 'localhost')
                if "." in domain and not domain.startswith("localhost"):
                    auth_host = f"authenticate.{domain}"
                else:
                    auth_host = domain
                scheme = "https" if getattr(self._connection, "_ssl", False) else "http"
                auth_url = f"{scheme}://{auth_host}/token"
                logger.debug("Authentication URL: %s", auth_url)

                # Build form-encoded payload
                payload = {
                    "grant_type": "client_credentials",
                    "client_id": username,
                    "client_secret": secret,
                }
                # Use the connection session for auth so auth header set for all subsequent calls
                sess = getattr(self._connection, "_session", requests.Session())
                headers = {
                    "accept": "application/json",
                    "Content-Type": "application/x-www-form-urlencoded",
                }
                resp = sess.post(
                    auth_url,
                    data=payload,
                    headers=headers,
                    timeout=getattr(self._connection, "_timeout", 30),
                )
                resp.raise_for_status()
                body = resp.json() if resp.text else {}
                token = body.get("access_token") or body.get("token") or body.get("jwt")
                if token:
                    self._jwt_token = token
                    self._connection._jwt_token = token
                    token_type = body.get("token_type", "bearer")
                    # Capitalize token_type properly: "bearer" -> "Bearer"
                    if token_type:
                        token_type = (
                            token_type[0].upper() + token_type[1:].lower()
                            if len(token_type) > 0
                            else "Bearer"
                        )
                    else:
                        token_type = "Bearer"
                    expires_in = body.get("expires_in")
                    refresh_token = body.get("refresh_token")
                    logger.info(
                        "Authentication successful for user: %s (token_type=%s, expires_in=%s)",
                        username,
                        token_type,
                        expires_in,
                    )
                    if refresh_token:
                        logger.debug("Refresh token received for user: %s", username)
                    # Track when this token needs replacing so subsequent cursors can
                    # reuse it instead of re-authenticating on every query.
                    try:
                        self._connection._jwt_token_expiry = (
                            time.time() + float(expires_in) - _TOKEN_EXPIRY_SKEW_SECONDS
                            if expires_in is not None
                            else None
                        )
                    except (TypeError, ValueError):
                        logger.debug("Non-numeric expires_in %r; treating token as long-lived", expires_in)
                        self._connection._jwt_token_expiry = None
                    # Set Authorization header for subsequent requests via the connection session
                    try:
                        auth_header = f"{token_type} {token}"
                        self._connection._session.headers["Authorization"] = auth_header
                        self._connection._jwt_authenticated = True
                        logger.debug(
                            "Set Authorization header (token_type=%s, token=%s)",
                            token_type,
                            _redact_secret(token),
                        )
                    except Exception as e:
                        logger.warning("Failed to set Authorization header: %s", e)
                else:
                    logger.warning("Authentication response missing token for user: %s", username)
        except requests.exceptions.RequestException as e:
            # Authentication failed — don't raise here; we will attempt queries without the JWT
            logger.warning("Authentication failed for user %s: %s", username, e)
            self._jwt_token = None
        except Exception as e:
            # Any unexpected failure in auth should not crash cursor creation
            logger.error("Unexpected error during authentication: %s", e, exc_info=True)
            self._jwt_token = None

    @property
    def description(
        self,
    ) -> Optional[List[Tuple[str, Any, None, None, None, None, Optional[bool]]]]:
        """Column description as required by PEP 249."""
        self._wait_if_pending()
        return self._description

    @property
    def rowcount(self) -> int:
        """Number of rows in the result, or -1 when streaming and the server didn't say."""
        self._wait_if_pending()
        return self._rowcount

    @property
    def statement_handle(self) -> Optional[str]:
        """The job ID of the last statement submitted, or None before one is.

        It is set as soon as the job is created, so a statement started with
        `execute_async` can be cancelled (see `cancel`) while it runs.
        """
        return self._statement_handle

    @property
    def arraysize(self) -> int:
        """Number of rows to fetch at a time."""
        return self._arraysize

    @arraysize.setter
    def arraysize(self, value: int) -> None:
        self._arraysize = value

    def close(self) -> None:
        """Close the cursor."""
        self._closed = True
        self._rows = []
        self._more_pages = False
        self._description = None

    def _check_closed(self) -> None:
        """Raise exception if cursor is closed."""
        if self._closed:
            raise ProgrammingError("Cursor is closed")

    def execute(
        self,
        operation: str,
        parameters: Optional[Union[Dict[str, Any], Sequence[Any]]] = None,
    ) -> "Cursor":
        """Execute a SQL statement.

        Args:
            operation: SQL statement to execute
            parameters: Optional parameters for the statement

        Returns:
            Self for method chaining
        """
        self._submit(operation, parameters)
        self._wait()
        return self

    def execute_async(
        self,
        operation: str,
        parameters: Optional[Union[Dict[str, Any], Sequence[Any]]] = None,
    ) -> "Cursor":
        """Submit a SQL statement and return once the job exists.

        `statement_handle` is set when this returns. Reading `description`,
        `rowcount` or any fetch method waits for the job to finish, exactly as
        `execute` would have.
        """
        self._submit(operation, parameters)
        self._pending = True
        return self

    def cancel(self, statement_handle: Optional[str] = None) -> bool:
        """Ask the service to stop a running job.

        Args:
            statement_handle: The job to cancel; defaults to this cursor's
                last statement. Cancelling from another cursor or connection
                works as long as it authenticates as the client that
                submitted the job.

        Returns:
            True if the service marked the job cancelled. A cursor waiting on
            that job then raises OperationalError.
        """
        self._check_closed()
        handle = statement_handle or self._statement_handle
        if not handle:
            return False
        return self._connection._cancel_statement(handle)

    def _wait_if_pending(self) -> None:
        if self._pending:
            self._pending = False
            self._wait()

    def _submit(
        self,
        operation: str,
        parameters: Optional[Union[Dict[str, Any], Sequence[Any]]] = None,
    ) -> None:
        self._check_closed()
        self._rows = []
        self._row_index = 0
        self._description = None
        self._rowcount = -1
        self._statement_handle = None
        self._pending = False
        self._total_rows = None
        self._next_offset = 0
        self._more_pages = False

        # Log query (truncate if too long)
        query_preview = operation[:200] + "..." if len(operation) > 200 else operation
        logger.debug("Executing query: %s", query_preview)
        if parameters:
            logger.debug("Query parameters: %s", parameters)

        # Convert sequence parameters to dict if needed
        params_dict: Optional[Dict[str, Any]] = None
        if parameters is not None:
            if isinstance(parameters, dict):
                params_dict = parameters
            else:
                # Convert positional to named parameters
                params_dict = {f"p{i}": v for i, v in enumerate(parameters)}
                operation = _number_placeholders(operation)

        if params_dict is not None:
            params_dict = {name: _typed_parameter(value) for name, value in params_dict.items()}

        # Submit the statement
        start_time = time.time()
        response = self._connection._submit_statement(operation, params_dict)
        self._statement_handle = response.get("execution_id")

        if not self._statement_handle:
            logger.error("No execution ID in response: %s", response)
            raise DatabaseError("No statement handle returned from server")

        logger.debug("Statement submitted with execution_id: %s", self._statement_handle)
        self._submitted_at = start_time

    def _wait(self) -> None:
        """Poll the submitted statement to completion and load its results."""
        self._poll_for_results()

        elapsed = time.time() - self._submitted_at
        logger.info("Query completed in %.2fs, returned %d rows", elapsed, self._rowcount)

        # Ensure description is not None so SQLAlchemy treats this as a rows-capable result.
        # Some Opteryx responses may delay column metadata; setting an empty description here
        # prevents SQLAlchemy from closing the result object immediately.
        if self._description is None:
            self._description = []

    def _poll_for_results(self) -> None:
        """Poll the server until statement execution completes."""
        if not self._statement_handle:
            return

        max_wait = 300  # Maximum wait time in seconds
        poll_interval = 0.05  # Initial poll interval in seconds
        start_time = time.monotonic()
        elapsed = 0.0
        last_log_time = 0.0  # Track when we last logged progress
        log_interval = 5.0  # Log progress every 5 seconds

        logger.debug("Polling for execution_id: %s", self._statement_handle)

        last_state = None

        while elapsed < max_wait:
            asked_at = time.monotonic()
            status, first_page = self._connection._poll_statement(  # pylint: disable=protected-access
                self._statement_handle
            )
            held = time.monotonic() - asked_at >= _LONG_POLL_HELD_SECONDS
            elapsed = time.monotonic() - start_time
            raw_state = status.get("status")

            if isinstance(raw_state, dict):
                state_value = raw_state.get("state")
                status_details = raw_state
            else:
                state_value = raw_state
                status_details = {}

            if not state_value:
                state_value = status.get("state")

            normalized_state = (state_value or "UNKNOWN").upper()

            # Log progress periodically for long-running queries
            if elapsed - last_log_time >= log_interval:
                logger.info(
                    "Query still executing (state=%s, elapsed=%.1fs)", normalized_state, elapsed
                )
                last_log_time = elapsed

            if normalized_state in ("COMPLETED", "SUCCEEDED", "INCHOATE"):
                logger.debug("Query execution completed with state: %s", normalized_state)
                # The completing poll carries the columns, their types and
                # total_rows, but no rows: those are read from OData.
                self._fetch_results(first_page if first_page is not None else status)
                return
            if normalized_state == "CANCELLED":
                logger.info("Statement %s was cancelled", self._statement_handle)
                raise OperationalError(f"Statement {self._statement_handle} was cancelled")
            if normalized_state == "FAILED":
                error_message = (
                    status.get("error_message")
                    or status_details.get("description")
                    or status.get("description")
                    or status.get("detail")
                    or "Unknown error"
                )
                logger.error("Query failed with state %s: %s", normalized_state, error_message)
                raise ProgrammingError(error_message)
            if normalized_state in ("UNKNOWN", "SUBMITTED", "EXECUTING", "RUNNING"):
                logger.debug("Query state: %s (elapsed: %.1fs)", normalized_state, elapsed)
                changed = normalized_state != last_state
                last_state = normalized_state
                if held or changed:
                    # The server already waited for us, or there is news: ask again now.
                    poll_interval = 0.05
                else:
                    time.sleep(poll_interval)
                    poll_interval = min(poll_interval * 1.5, 2.5)
                elapsed = time.monotonic() - start_time
                continue

            logger.error("Unexpected statement state: %s", state_value)
            raise DatabaseError(f"Unknown statement state: {state_value}")

        logger.error("Query execution timed out after %.1fs", elapsed)
        raise OperationalError("Statement execution timed out")

    @staticmethod
    def _rows_from_columnar_data(column_data: Sequence[Dict[str, Any]]) -> List[Tuple[Any, ...]]:
        """Convert column-oriented payloads into row tuples."""
        column_values: List[List[Any]] = []
        for column in column_data:
            if not isinstance(column, dict):
                continue
            values = column.get("values") or []
            column_values.append(list(values))
        if not column_values:
            return []
        max_rows = max((len(values) for values in column_values), default=0)
        return [
            tuple(
                column_values[col_index][row_index]
                if row_index < len(column_values[col_index])
                else None
                for col_index in range(len(column_values))
            )
            for row_index in range(max_rows)
        ]

    def _describe(self, columns: Sequence[Dict[str, Any]]) -> None:
        # type_code is the engine's SQL type name ("TIMESTAMP[us]", "INT64",
        # ...) when the payload carries one, None otherwise (NDJSON, parquet).
        self._description = [
            (col.get("name", f"col{i}"), col.get("type"), None, None, None, None, None)
            for i, col in enumerate(columns)
        ]

    def _rows_from_page(self, result: Dict[str, Any]) -> List[Tuple[Any, ...]]:
        """Rows in one results payload, recording total_rows and the description on the way."""
        if self._total_rows is None and "total_rows" in result:
            try:
                self._total_rows = int(result.get("total_rows", 0))
            except (TypeError, ValueError):
                self._total_rows = None

        columns_meta = result.get("columns", [])
        if columns_meta and self._description is None:
            self._describe(columns_meta)

        if "rows" in result:
            return self._rows_from_objects(result["rows"] or [])

        data = result.get("data", [])
        if not data:
            return []
        if isinstance(data[0], dict) and "values" in data[0]:
            # Columnar format: each dict has {name, type, values: [...]}
            if self._description is None:
                self._describe(data)
            data = [
                dict(col, values=[convert(v) for v in col.get("values") or []])
                if (convert := _converter_for(col.get("type")))
                else col
                for col in data
                if isinstance(col, dict)
            ]
            return self._rows_from_columnar_data(data)
        # List/tuple format
        return [tuple(row) for row in data]

    def _rows_from_objects(self, rows: Sequence[Dict[str, Any]]) -> List[Tuple[Any, ...]]:
        """Row tuples from OData's row objects, in the description's column order.

        The description comes from the completing poll, with each column's SQL
        type. For result_format="json" those types turn the strings JSON carries
        timestamps, dates and decimals as into Python values; "ndjson" keeps the values as JSON delivers them.
        """
        if not rows:
            return []
        if not self._description:
            self._describe([{"name": name} for name in rows[0]])
        description = self._description or []
        columns = [col[0] for col in description]
        if self._opteryx_result_format == "json":
            converters = [_converter_for(col[1]) for col in description]
        else:
            converters = [None] * len(columns)
        pairs = list(zip(columns, converters))
        return [
            tuple(
                convert(row.get(name)) if convert else row.get(name) for name, convert in pairs
            )
            for row in rows
        ]

    def _fetch_results(self, status_result: Optional[Dict[str, Any]] = None) -> None:
        """Start reading the results of a completed statement.

        Normally every page is read now. When streaming was requested (SQLAlchemy's
        `stream_results` / `yield_per`), only the first page is read, for the
        description; the fetch methods read the rest one page at a time.

        Args:
            status_result: The final status payload from the poll loop, if
                available; reusing it avoids a redundant status request.
        """
        if not self._statement_handle:
            return

        self._page_size = self._results_page_size()
        if status_result is None:
            status_result = self._connection._get_statement_status(self._statement_handle)  # pylint: disable=protected-access
        self._rows = self._rows_from_page(status_result)
        self._next_offset = len(self._rows)
        self._more_pages = True

        if self._opteryx_stream_results_requested:
            if not self._rows:
                self._read_page()  # for the description
            self._rowcount = -1 if self._total_rows is None else self._total_rows
        else:
            self._read_remaining_pages()
            self._rowcount = len(self._rows)

    def _results_page_size(self) -> int:
        # Pages are kept to 100..25000 rows (the README documents this range). A
        # short page ends the read, so the size asked for is the size expected.
        return min(
            max(self._opteryx_max_row_buffer or _DEFAULT_PAGE_ROWS, self._arraysize, _MIN_RESULTS_PAGE),
            _MAX_RESULTS_PAGE,
        )

    def _read_remaining_pages(self) -> None:
        """Read every remaining page: in parallel when total_rows says how many there are."""
        if (
            not self._more_pages
            or self._total_rows is None
            or self._total_rows - self._next_offset <= self._page_size
        ):
            while self._read_page():
                pass
            return

        offsets = list(range(self._next_offset, self._total_rows, self._page_size))

        def fetch(offset: int) -> Dict[str, Any]:
            return self._connection._get_statement_results(  # pylint: disable=protected-access
                self._statement_handle,
                num_rows=self._page_size,
                offset=offset,
                file_format=self._opteryx_result_format,
            )

        with ThreadPoolExecutor(max_workers=min(_PARALLEL_PAGE_READS, len(offsets))) as pool:
            pages = list(pool.map(fetch, offsets))
        # Assembled in offset order, on this thread: _rows_from_page records
        # the description and total_rows as it goes.
        for page in pages:
            new_rows = self._rows_from_page(page)
            if not new_rows:
                break
            self._rows.extend(new_rows)
            self._next_offset += len(new_rows)
        self._more_pages = False

    def _read_page(self) -> bool:
        """Read the next page of results into the row buffer. False once there are no more."""
        if not self._more_pages:
            return False
        if self._total_rows is not None and self._next_offset >= self._total_rows:
            self._more_pages = False
            return False

        result = self._connection._get_statement_results(  # pylint: disable=protected-access
            self._statement_handle,
            num_rows=self._page_size,
            offset=self._next_offset,
            file_format=self._opteryx_result_format,
        )
        new_rows = self._rows_from_page(result)
        if not new_rows:
            self._more_pages = False
            return False

        self._next_offset += len(new_rows)
        if len(new_rows) < self._page_size:
            self._more_pages = False
        if self._opteryx_stream_results_requested:
            # Drop rows already handed out, so memory holds about one page.
            self._rows = self._rows[self._row_index :]
            self._row_index = 0
        self._rows.extend(new_rows)
        return True

    def _buffer_rows(self, wanted: Optional[int]) -> None:
        """Read pages until `wanted` unread rows are buffered (all of them for None)."""
        while (wanted is None or len(self._rows) - self._row_index < wanted) and self._read_page():
            pass

    def executemany(
        self,
        operation: str,
        seq_of_parameters: Sequence[Union[Dict[str, Any], Sequence[Any]]],
    ) -> "Cursor":
        """Execute a SQL statement multiple times with different parameters."""
        self._check_closed()
        for parameters in seq_of_parameters:
            self.execute(operation, parameters)
        return self

    def fetchone(self) -> Optional[Tuple[Any, ...]]:
        """Fetch the next row of a query result set."""
        self._check_closed()
        self._wait_if_pending()
        self._buffer_rows(1)
        if self._row_index >= len(self._rows):
            return None
        row = self._rows[self._row_index]
        self._row_index += 1
        return row

    def fetchmany(self, size: Optional[int] = None) -> List[Tuple[Any, ...]]:
        """Fetch the next set of rows."""
        self._check_closed()
        self._wait_if_pending()
        if size is None:
            size = self._arraysize
        self._buffer_rows(size)
        rows = self._rows[self._row_index : self._row_index + size]
        self._row_index += len(rows)
        return rows

    def fetchall(self) -> List[Tuple[Any, ...]]:
        """Fetch all remaining rows."""
        self._check_closed()
        self._wait_if_pending()
        self._buffer_rows(None)
        rows = self._rows[self._row_index :]
        self._row_index = len(self._rows)
        return rows

    def setinputsizes(self, sizes: Sequence[Any]) -> None:
        """Set input sizes (no-op, but required by PEP 249)."""
        _ = sizes
        return None

    def setoutputsize(self, size: int, column: Optional[int] = None) -> None:
        """Set output size (no-op, but required by PEP 249)."""
        _ = size
        _ = column
        return None

    def __iter__(self) -> "Cursor":
        """Make cursor iterable."""
        return self

    def __next__(self) -> Tuple[Any, ...]:
        """Get next row."""
        row = self.fetchone()
        if row is None:
            raise StopIteration
        return row


class Connection:
    """DBAPI 2.0 Connection implementation for Opteryx.

    Manages HTTP connections to the Opteryx data service.
    """

    def __init__(
        self,
        host: str = "jobs.opteryx.app",
        port: int = 8000,
        username: Optional[str] = None,
        token: Optional[str] = None,
        database: Optional[str] = None,
        ssl: bool = False,
        timeout: float = 30.0,
    ) -> None:
        """Initialize connection to Opteryx data service.

        Args:
            host: Hostname of the Opteryx data service
            port: Port number
            username: Username for authentication (optional)
            token: Bearer token for authentication
            database: Database/schema name (optional)
            ssl: Whether to use HTTPS
            timeout: Request timeout in seconds
        """
        self._host = host
        self._port = port
        self._username = username
        self._token = token
        self._database = database
        self._ssl = ssl
        self._timeout = timeout
        self._closed = False
        self._jwt_authenticated = False
        self._jwt_token: Optional[str] = None
        self._jwt_token_expiry: Optional[float] = None
        self._odata_service_document_cache: Optional[List[Dict[str, Any]]] = None
        self._odata_metadata_cache: Optional[Dict[str, List[Tuple[str, str, bool]]]] = None
        self._odata_foreign_keys_cache: Optional[Dict[str, List[Dict[str, Any]]]] = None

        # Build base URL
        scheme = "https" if ssl else "http"
        if (ssl and port == 443) or (not ssl and port == 80):
            self._base_url = f"{scheme}://{host}"
        else:
            self._base_url = f"{scheme}://{host}:{port}"

        logger.debug(
            "Creating connection to %s (ssl=%s, timeout=%.1fs)", self._base_url, ssl, timeout
        )

        # Create session for connection pooling
        self._session = requests.Session()
        if token:
            self._session.headers["Authorization"] = f"Bearer {token}"
            logger.debug("Using pre-configured token for authentication")
        self._session.headers["Content-Type"] = "application/json"

    def _normalize_domain(self, host: str) -> str:
        """Return the base domain for the given host by stripping known subdomain prefixes.

        Examples:
            'jobs.opteryx.app' -> 'opteryx.app'
            'authenticate.opteryx.app' -> 'opteryx.app'
            'opteryx.app' -> 'opteryx.app'
            'localhost' -> 'localhost'
        """
        domain = host
        for p in ("jobs.", "authenticate."):
            if domain.startswith(p):
                domain = domain[len(p) :]
        return domain

    def _data_base_url(self) -> str:
        """Construct a base URL that targets the 'data' subdomain for API requests."""
        scheme = "https" if self._ssl else "http"
        domain = self._normalize_domain(self._host)
        # Only add subdomain prefix for DNS-style hosts (e.g. example.com), not for localhost or IPs
        if "." in domain and not domain.startswith("localhost"):
            data_host = f"jobs.{domain}"
        else:
            data_host = domain
        if (self._ssl and self._port == 443) or (not self._ssl and self._port == 80):
            return f"{scheme}://{data_host}"
        return f"{scheme}://{data_host}:{self._port}"

    def _odata_base_url(self) -> str:
        """Construct a base URL that targets the 'odata' subdomain for metadata requests."""
        scheme = "https" if self._ssl else "http"
        domain = self._normalize_domain(self._host)
        if "." in domain and not domain.startswith("localhost"):
            odata_host = f"odata.{domain}"
        else:
            odata_host = domain
        if (self._ssl and self._port == 443) or (not self._ssl and self._port == 80):
            return f"{scheme}://{odata_host}"
        return f"{scheme}://{odata_host}:{self._port}"

    def _ensure_authenticated(self) -> None:
        """Trigger the client-credentials auth flow if it hasn't run yet.

        Authentication normally happens as a side effect of creating a Cursor
        (see Cursor.__init__). Introspection calls can run before any query
        cursor exists, so they need to force it explicitly.
        """
        if not self._jwt_authenticated:
            self.cursor()

    # $metadata generation is observed to take ~30s server-side regardless of
    # payload size (~50KB) — give it more headroom than a typical query timeout.
    _ODATA_METADATA_TIMEOUT = 90.0

    def get_odata_service_document(self) -> List[Dict[str, Any]]:
        """Fetch the OData service document listing all EntitySets visible to this token.

        Cached for the lifetime of this connection: SQLAlchemy reflection
        calls this once per has_table/get_table_names/get_columns/etc, and
        the underlying request is not cheap.

        Returns:
            List of entity descriptors, each with at least "name" (dotted, e.g.
            "public.examples.planets"), "kind" ("EntitySet"), and "source"
            ("Table" or "View"). Returns an empty list on failure.
        """
        if self._odata_service_document_cache is not None:
            return self._odata_service_document_cache

        self._check_closed()
        self._ensure_authenticated()
        url = urljoin(self._odata_base_url() + "/", "api/v4/")
        try:
            response = self._session.get(url, timeout=self._ODATA_METADATA_TIMEOUT)
            response.raise_for_status()
            entities = response.json().get("value", [])
            self._odata_service_document_cache = entities
            return entities
        except requests.exceptions.RequestException as e:
            logger.warning("Failed to fetch OData service document: %s", e)
            return []
        except ValueError as e:
            logger.warning("Failed to parse OData service document: %s", e)
            return []

    def get_odata_metadata(self) -> Dict[str, List[Tuple[str, str, bool]]]:
        """Fetch and parse the OData $metadata document.

        Cached for the lifetime of this connection (see get_odata_service_document).

        Returns:
            Mapping of EntityType name (dots replaced with underscores, e.g.
            "public_examples_planets") to a list of
            (property_name, edm_type, nullable) tuples. Returns an empty dict
            on failure.
        """
        if self._odata_metadata_cache is not None:
            return self._odata_metadata_cache

        self._check_closed()
        self._ensure_authenticated()
        url = urljoin(self._odata_base_url() + "/", "api/v4/$metadata")
        try:
            response = self._session.get(url, timeout=self._ODATA_METADATA_TIMEOUT)
            response.raise_for_status()
        except requests.exceptions.RequestException as e:
            logger.warning("Failed to fetch OData metadata: %s", e)
            return {}

        import xml.etree.ElementTree as ET

        edm_ns = "{http://docs.oasis-open.org/odata/ns/edm}"
        entity_types: Dict[str, List[Tuple[str, str, bool]]] = {}
        try:
            root = ET.fromstring(response.content)
        except ET.ParseError as e:
            logger.warning("Failed to parse OData $metadata XML: %s", e)
            return {}

        # The dotted resource each EntityType stands for. The underscored name
        # can't be split back apart, so the server annotates every type with it.
        resources: Dict[str, str] = {}
        for entity_type in root.iter(f"{edm_ns}EntityType"):
            for annotation in entity_type.findall(f"{edm_ns}Annotation"):
                if annotation.get("Term") == "Custom.Resource" and annotation.get("String"):
                    resources[entity_type.get("Name", "")] = annotation.get("String", "")

        foreign_keys: Dict[str, List[Dict[str, Any]]] = {}
        for entity_type in root.iter(f"{edm_ns}EntityType"):
            name = entity_type.get("Name")
            if not name:
                continue
            near = resources.get(name)
            for navigation in entity_type.findall(f"{edm_ns}NavigationProperty"):
                # Declared (not enforced) foreign keys. The server only emits
                # them when both ends are visible to this caller.
                far = resources.get(navigation.get("Type", "").removeprefix("OData."))
                constraints = navigation.findall(f"{edm_ns}ReferentialConstraint")
                if not near or not far or not constraints:
                    continue
                referred_schema, _, referred_table = far.rpartition(".")
                foreign_keys.setdefault(near, []).append(
                    {
                        "name": navigation.get("Name"),
                        "constrained_columns": [c.get("Property") for c in constraints],
                        "referred_schema": referred_schema or None,
                        "referred_table": referred_table,
                        "referred_columns": [c.get("ReferencedProperty") for c in constraints],
                        "options": {},
                    }
                )

            properties = []
            for prop in entity_type.findall(f"{edm_ns}Property"):
                prop_name = prop.get("Name")
                if not prop_name:
                    continue
                prop_type = prop.get("Type", "Edm.String")
                nullable = prop.get("Nullable", "true").lower() == "true"
                properties.append((prop_name, prop_type, nullable))
            entity_types[name] = properties
        self._odata_metadata_cache = entity_types
        self._odata_foreign_keys_cache = foreign_keys
        return entity_types

    def get_odata_foreign_keys(self) -> Dict[str, List[Dict[str, Any]]]:
        """Declared foreign keys from the $metadata document, keyed by dotted resource name.

        Each value is a list of SQLAlchemy ReflectedForeignKeyConstraint dicts.
        Opteryx doesn't enforce these; they record relationships people declared.
        Shares the $metadata fetch and cache with get_odata_metadata.
        """
        self.get_odata_metadata()
        return self._odata_foreign_keys_cache or {}

    def _check_closed(self) -> None:
        """Raise exception if connection is closed."""
        if self._closed:
            raise ProgrammingError("Connection is closed")

    def _force_reauthenticate(self) -> bool:
        """Force a fresh client-credentials token fetch, bypassing the cache.

        Used to recover from a 401 that means the cached token was revoked or
        expired earlier than its reported lifetime. Returns False (no-op) when
        this connection isn't using client-credentials auth, since there's no
        token to refresh in that case.
        """
        if not (self._username and self._token):
            return False
        self._jwt_authenticated = False
        self._jwt_token_expiry = None
        self.cursor()  # Cursor.__init__ performs the auth handshake as a side effect
        return True

    def _do_request_with_retry(self, request_callable):
        """Issue an HTTP request, retrying once after a forced re-auth on HTTP 401.

        Args:
            request_callable: Zero-arg callable that issues the request and
                returns the `requests.Response`. Called again on retry, so it
                must re-read `self._session.headers` (i.e. use `self._session`
                directly) rather than capturing a stale Authorization header.

        Returns:
            The successful `requests.Response` (after `raise_for_status()`).

        Raises:
            requests.exceptions.HTTPError: if the request still fails after a
                retry, or if retry isn't applicable (not a 401, or this
                connection has no client-credentials to refresh).
        """
        try:
            response = request_callable()
            response.raise_for_status()
            return response
        except requests.exceptions.HTTPError as e:
            if (
                e.response is not None
                and e.response.status_code == 401
                and self._force_reauthenticate()
            ):
                logger.info("Retrying request once after forced re-authentication (HTTP 401)")
                response = request_callable()
                response.raise_for_status()
                return response
            raise

    def _submit_statement(
        self, sql: str, parameters: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Submit a SQL statement to the data service."""
        self._check_closed()

        url = urljoin(self._data_base_url() + "/", "api/v1/jobs")
        payload: Dict[str, Any] = {
            "sql_text": sql,
            "client_info": {
                "application_name": "opteryx-sqlalchemy",
                "application_version": __version__,
                # Where jobs.opteryx files the job: /jobs/recent?channel=
                # lists one channel, so these stay out of Studio's history.
                "channel": "api-sqlalchemy",
            },
        }
        if parameters:
            payload["parameters"] = parameters

        logger.debug("Submitting statement to %s", url)

        try:
            response = self._do_request_with_retry(
                lambda: self._session.post(url, json=payload, timeout=self._timeout)
            )
            result = response.json()
            logger.debug(
                "Statement submitted successfully, execution_id: %s", result.get("execution_id")
            )
            return result
        except requests.exceptions.HTTPError as e:
            if e.response is not None:
                status_code = e.response.status_code
                # Authentication/authorization errors should raise OperationalError
                if status_code in (401, 403):
                    try:
                        detail = e.response.json().get("detail", str(e))
                    except (ValueError, json.JSONDecodeError):
                        detail = e.response.text or str(e)
                    logger.error("Authentication error (HTTP %d): %s", status_code, detail)
                    raise OperationalError(f"Authentication error: {detail}") from e
                try:
                    detail = e.response.json().get("detail", str(e))
                except (ValueError, json.JSONDecodeError):
                    detail = e.response.text or str(e)
                logger.error("HTTP error %d submitting statement: %s", status_code, detail)
                raise DatabaseError(f"HTTP error: {detail}") from e
            logger.error("HTTP error submitting statement: %s", e)
            raise DatabaseError(f"HTTP error: {e}") from e
        except requests.exceptions.RequestException as e:
            logger.error("Connection error submitting statement: %s", e)
            raise OperationalError(f"Connection error: {e}") from e

    def _cancel_statement(self, statement_handle: str) -> bool:
        """Cancel a job; True if the service marked it CANCELLED."""
        self._check_closed()

        url = urljoin(self._data_base_url() + "/", f"api/v1/jobs/{statement_handle}/cancel")
        logger.debug("Cancelling execution_id: %s", statement_handle)

        try:
            response = self._do_request_with_retry(
                lambda: self._session.post(url, timeout=self._timeout)
            )
            return bool(response.json().get("cancelled"))
        except requests.exceptions.HTTPError as e:
            if e.response is not None:
                status_code = e.response.status_code
                if status_code == 404:
                    logger.info("Statement not found to cancel: %s", statement_handle)
                    return False
                try:
                    detail = e.response.json().get("detail", str(e))
                except (ValueError, json.JSONDecodeError):
                    detail = e.response.text or str(e)
                if status_code in (401, 403):
                    raise OperationalError(f"Authentication error: {detail}") from e
                raise DatabaseError(f"HTTP error: {detail}") from e
            raise DatabaseError(f"HTTP error: {e}") from e
        except requests.exceptions.RequestException as e:
            raise OperationalError(f"Connection error: {e}") from e

    def _get_statement_status(self, statement_handle: str) -> Dict[str, Any]:
        """Get the status of a submitted statement."""
        self._check_closed()

        url = urljoin(self._data_base_url() + "/", f"api/v1/jobs/{statement_handle}/status")

        logger.debug("Checking status for execution_id: %s", statement_handle)

        try:
            response = self._do_request_with_retry(
                lambda: self._session.get(url, timeout=self._timeout)
            )
            result = response.json()
            logger.debug("Status check response: %s", result.get("status") or result.get("state"))
            return result
        except requests.exceptions.HTTPError as e:
            if e.response is not None:
                status_code = e.response.status_code
                # Authentication/authorization errors should raise OperationalError
                if status_code in (401, 403):
                    try:
                        detail = e.response.json().get("detail", str(e))
                    except (ValueError, json.JSONDecodeError):
                        detail = e.response.text or str(e)
                    logger.error(
                        "Authentication error (HTTP %d) checking status: %s", status_code, detail
                    )
                    raise OperationalError(f"Authentication error: {detail}") from e
                if status_code == 404:
                    logger.error("Statement not found: %s", statement_handle)
                    raise ProgrammingError("Statement not found") from e
                try:
                    detail = e.response.json().get("detail", str(e))
                except (ValueError, json.JSONDecodeError):
                    detail = e.response.text or str(e)
                logger.error("HTTP error %d checking status: %s", status_code, detail)
                raise DatabaseError(f"HTTP error: {detail}") from e
            logger.error("HTTP error checking status: %s", e)
            raise DatabaseError(f"HTTP error: {e}") from e
        except requests.exceptions.RequestException as e:
            logger.error("Connection error checking status: %s", e)
            raise OperationalError(f"Connection error: {e}") from e

    def _long_poll_wait(self) -> float:
        return max(
            0.0,
            min(_LONG_POLL_MAX_WAIT_SECONDS, self._timeout - _LONG_POLL_TIMEOUT_MARGIN_SECONDS),
        )

    def _poll_statement(
        self, statement_handle: str
    ) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        """Long-poll /results once, asking for no rows (num_rows=0).

        Returns (status, None) while the statement runs - the 202 body, which
        always carries `status` - or ({"status": "COMPLETED"}, first_page) once
        it has completed: a page dict (see `_typed_page`) with the result's
        columns, their types and total_rows but no rows. The rows are read
        from OData (`_get_statement_results`).
        """
        self._check_closed()
        url = urljoin(self._data_base_url() + "/", f"api/v1/jobs/{statement_handle}/results")
        params = {
            "num_rows": 0,
            "offset": 0,
            "wait": self._long_poll_wait(),
        }
        try:
            response = self._do_request_with_retry(
                lambda: self._session.get(url, params=params, timeout=self._timeout)
            )
            payload = response.json()
        except requests.exceptions.HTTPError as e:
            if e.response is not None:
                status_code = e.response.status_code
                try:
                    detail = e.response.json().get("detail", str(e))
                except (ValueError, json.JSONDecodeError, AttributeError):
                    detail = e.response.text or str(e)
                if status_code in (401, 403):
                    raise OperationalError(f"Authentication error: {detail}") from e
                if status_code == 404:
                    raise ProgrammingError("Statement not found") from e
                raise DatabaseError(f"HTTP error: {detail}") from e
            raise DatabaseError(f"HTTP error: {e}") from e
        except requests.exceptions.RequestException as e:
            raise OperationalError(f"Connection error: {e}") from e
        except ValueError as e:
            raise DatabaseError(f"Malformed response polling statement: {e}") from e

        if not isinstance(payload, dict):
            raise DatabaseError("Malformed response polling statement")
        if response.status_code == 202 or "status" in payload:
            return payload, None
        return {"status": "COMPLETED"}, _typed_page(payload)

    def _get_statement_results(
        self,
        statement_handle: str,
        num_rows: Optional[int] = None,
        offset: Optional[int] = None,
        file_format: str = "json",
    ) -> Dict[str, Any]:
        """One page of a completed statement's rows, from OData's /api/v4/job/{id}.

        OData is the only place rows are read from; the jobs service is asked
        only whether the job has finished and what its columns are. OData returns
        a job's rows in the job's own order; the page starting at `offset` is
        asked for with $skip.

        Args:
            statement_handle: The execution ID returned by submit
            num_rows: Maximum number of rows to return
            offset: Row offset for pagination
            file_format: "json" (default), "ndjson" (JSON lines) or "parquet"
                (needs the optional rugo dependency)

        Returns:
            {"rows": [<row object>, ...]}

        Raises:
            OperationalError: authentication failed, the results have expired,
                or OData couldn't be reached.
            ProgrammingError: OData has no results for this job.
            DatabaseError: any other failure reading them.
        """
        if file_format not in _ODATA_FORMATS:
            raise NotSupportedError(f"Unknown result_format {file_format!r}")
        self._check_closed()

        url = urljoin(
            self._odata_base_url() + "/", f"api/v4/job/{quote(statement_handle, safe='')}"
        )
        start = int(offset or 0)
        params: Dict[str, Any] = {"$top": int(num_rows or _DEFAULT_PAGE_ROWS)}
        if start:
            params["$skip"] = start
        if _ODATA_FORMATS[file_format]:
            params["$format"] = _ODATA_FORMATS[file_format]

        logger.debug(
            "Fetching results from OData for execution_id: %s (top=%s, offset=%s, format=%s)",
            statement_handle,
            params["$top"],
            start,
            file_format,
        )

        def fetch() -> requests.Response:
            """GET the page, asking once more if the first try fails with a server error."""
            try:
                return self._do_request_with_retry(
                    lambda: self._session.get(url, params=params, timeout=self._timeout)
                )
            except requests.exceptions.HTTPError as e:
                if e.response is None or e.response.status_code not in _RETRYABLE_STATUS:
                    raise
                reason: Any = f"HTTP {e.response.status_code}"
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                reason = e
            logger.warning(
                "Reading results for %s at row %s failed (%s); retrying once",
                statement_handle,
                start,
                reason,
            )
            time.sleep(_PAGE_RETRY_DELAY_SECONDS)
            return self._do_request_with_retry(
                lambda: self._session.get(url, params=params, timeout=self._timeout)
            )

        try:
            response = fetch()
        except requests.exceptions.HTTPError as e:
            if e.response is None:
                raise DatabaseError(f"HTTP error reading results: {e}") from e
            status_code = e.response.status_code
            try:
                detail = e.response.json().get("detail", str(e))
            except (ValueError, json.JSONDecodeError, AttributeError):
                detail = e.response.text or str(e)
            logger.error("HTTP error %d reading results from OData: %s", status_code, detail)
            if status_code in (401, 403):
                raise OperationalError(f"Authentication error: {detail}") from e
            if status_code == 410:
                raise OperationalError(f"Results have expired: {detail}") from e
            if status_code == 404:
                raise ProgrammingError(f"Results not found: {detail}") from e
            raise DatabaseError(f"HTTP error reading results: {detail}") from e
        except requests.exceptions.RequestException as e:
            logger.error("Connection error reading results from OData: %s", e)
            raise OperationalError(f"Connection error: {e}") from e

        try:
            if file_format == "parquet":
                rows = self._rows_from_parquet(response.content)
            elif file_format == "ndjson":
                rows = [json.loads(line) for line in response.text.splitlines() if line.strip()]
            else:
                rows = response.json().get("value") or []
        except (ValueError, AttributeError) as e:
            raise DatabaseError(f"Malformed results from OData: {e}") from e

        logger.debug("Fetched %d rows from OData", len(rows))
        return {"rows": rows}

    @staticmethod
    def _rows_from_parquet(content: bytes) -> List[Dict[str, Any]]:
        try:
            from rugo import parquet as rugo_parquet
        except ImportError as e:
            raise NotSupportedError(
                'result_format="parquet" needs the optional rugo dependency: '
                "pip install 'opteryx-sqlalchemy[parquet]'"
            ) from e

        rows: List[Dict[str, Any]] = []
        columns: Optional[List[str]] = None
        with rugo_parquet.read_parquet(bytes(content)) as reader:
            for morsel in reader:
                if columns is None:
                    columns = [
                        name.decode("utf-8") if isinstance(name, bytes) else name
                        for name in morsel.column_names
                    ]
                for row in morsel:
                    rows.append(dict(zip(columns, row)))
        return rows

    def close(self) -> None:
        """Close the connection."""
        if not self._closed:
            logger.debug("Closing connection to %s", self._base_url)
            self._session.close()
            self._closed = True

    def commit(self) -> None:
        """Commit transaction (no-op for Opteryx as it's read-only)."""
        self._check_closed()

    def rollback(self) -> None:
        """Rollback transaction (no-op for Opteryx as it's read-only)."""
        self._check_closed()

    def cursor(self) -> Cursor:
        """Create a new cursor object."""
        self._check_closed()
        return Cursor(self)

    def __enter__(self) -> "Connection":
        """Context manager entry."""
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Context manager exit."""
        self.close()


def connect(
    host: str = "localhost",
    port: int = 8000,
    username: Optional[str] = None,
    token: Optional[str] = None,
    database: Optional[str] = None,
    ssl: bool = False,
    timeout: float = 30.0,
) -> Connection:
    """Create a new connection to the Opteryx data service.

    Args:
        host: Hostname of the Opteryx data service
        port: Port number
        username: Username for authentication (optional)
        token: Bearer token for authentication
        database: Database/schema name (optional)
        ssl: Whether to use HTTPS
        timeout: Request timeout in seconds

    Returns:
        A new Connection object
    """
    return Connection(
        host=host,
        port=port,
        username=username,
        token=token,
        database=database,
        ssl=ssl,
        timeout=timeout,
    )
