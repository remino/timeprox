"""Filesystem response cache with SQLite lookup metadata."""

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from urllib.parse import quote, unquote, urlsplit, urlunsplit


DATABASE_NAME = "timeprox.sqlite3"
READABLE_PATH_LIMIT = 128
DEFAULT_PORTS = {"http": 80, "https": 443}
BODY_FORMAT_VERSION = 5


@dataclass(frozen=True)
class CacheEntry:
    """A cached response and the capture URL that produced it."""

    status: int
    headers: dict
    body: bytes
    archive_url: str
    capture_timestamp: str
    needs_processing: bool = False
    source_headers: dict | None = None


def default_cache_dir(environ=None):
    """Return the XDG cache path, using the home cache directory as fallback."""
    environ = os.environ if environ is None else environ
    xdg_cache_home = environ.get("XDG_CACHE_HOME")
    if xdg_cache_home:
        return Path(xdg_cache_home).expanduser() / "timeprox"
    return Path.home() / ".cache" / "timeprox"


def resolve_cache_dir(cli_value=None, environ=None):
    """Choose CLI, environment, or XDG cache directory in priority order."""
    environ = os.environ if environ is None else environ
    value = cli_value if cli_value is not None else environ.get("TIMEPROX_CACHE_DIR")
    return Path(value).expanduser() if value else default_cache_dir(environ)


def _safe_filename(path):
    """Make a short, query-free filename suitable for the hash directory."""
    name = unquote(path.rsplit("/", 1)[-1]) if path and not path.endswith("/") else ""
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    if not name:
        return "index.html"
    return name[:120]


def _url_parts(request_url):
    parsed = urlsplit(request_url)
    scheme = parsed.scheme.lower()
    host = parsed.hostname or ""
    try:
        port = parsed.port
    except ValueError as error:
        raise ValueError("URL contains an invalid port") from error
    if ":" not in host:
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            pass
    host = host.lower()
    default_port = DEFAULT_PORTS.get(scheme)
    effective_port = "" if port is None or port == default_port else str(port)
    host_component = f"[{host}]" if ":" in host else host
    host_component += f"_{effective_port}" if effective_port else ""
    return parsed, scheme, host, effective_port, host_component


def _canonical_request_url(request_url):
    """Normalize host casing and explicit default ports for cache lookups."""
    parsed, scheme, host, effective_port, _host_component = _url_parts(request_url)
    host = f"[{host}]" if ":" in host else host
    authority = f"{host}:{effective_port}" if effective_port else host
    if "@" in parsed.netloc:
        authority = f"{parsed.netloc.rsplit('@', 1)[0]}@{authority}"
    canonical = urlunsplit((scheme, authority, parsed.path, parsed.query, ""))
    if "?" in request_url.split("#", 1)[0] and not parsed.query:
        canonical += "?"
    return canonical


def cache_location(request_url, capture_timestamp, force_hash=False):
    """Return a safe relative body path using the readable/hash layout."""
    if not re.fullmatch(r"\d{1,14}", str(capture_timestamp)):
        raise ValueError("capture timestamp must contain 1 to 14 digits")
    parsed, scheme, host, port, host_component = _url_parts(request_url)
    path = parsed.path or "/"
    has_query = "?" in request_url.split("#", 1)[0]
    segments = path.lstrip("/").split("/")
    if path.endswith("/"):
        segments = segments[:-1] + ["index.html"]
    elif not segments[-1]:
        segments[-1] = "index.html"
    encoded_segments = [
        quote(segment, safe="!$&'()*+,;=:@-._~") for segment in segments
    ]
    readable_parts = [capture_timestamp, scheme, host_component, *encoded_segments]
    readable_path = "/".join(readable_parts)
    ambiguous = (
        has_query
        or len(readable_path.encode("utf-8")) > READABLE_PATH_LIMIT
        or not path.isascii()
        or path != path.lower()
        or "//" in path
        or any(segment in (".", "..") for segment in path.split("/"))
    )
    if not ambiguous and not force_hash:
        return readable_path

    identity = json.dumps(
        [capture_timestamp, scheme, host, port, parsed.path or "/", parsed.query],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256(identity).hexdigest()
    filename = _safe_filename(path)
    return "/".join(
        [capture_timestamp, "hash", digest[0], digest[:2], digest, filename]
    )


class ResponseCache:
    """SQLite index and filesystem bodies rooted at one cache directory."""

    def __init__(self, root):
        self.root = Path(root).expanduser()
        self.database = self.root / DATABASE_NAME
        self.root.mkdir(parents=True, exist_ok=True)
        with self._database() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS responses (
                    request_url TEXT NOT NULL,
                    requested_timeframe TEXT NOT NULL,
                    capture_timestamp TEXT NOT NULL,
                    relative_path TEXT NOT NULL,
                    status INTEGER NOT NULL,
                    headers TEXT NOT NULL,
                    archive_url TEXT NOT NULL,
                    body_format_version INTEGER NOT NULL DEFAULT 1,
                    raw_relative_path TEXT,
                    source_headers TEXT,
                    PRIMARY KEY (request_url, requested_timeframe)
                )
                """
            )
            columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(responses)")
            }
            if "requested_timeframe" not in columns and "requested_timestamp" in columns:
                connection.execute(
                    "ALTER TABLE responses RENAME COLUMN requested_timestamp TO requested_timeframe"
                )
                columns.remove("requested_timestamp")
                columns.add("requested_timeframe")
            if "body_format_version" not in columns:
                connection.execute(
                    "ALTER TABLE responses ADD COLUMN body_format_version INTEGER NOT NULL DEFAULT 1"
                )
            if "raw_relative_path" not in columns:
                connection.execute(
                    "ALTER TABLE responses ADD COLUMN raw_relative_path TEXT"
                )
            if "source_headers" not in columns:
                connection.execute(
                    "ALTER TABLE responses ADD COLUMN source_headers TEXT"
                )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS cache_paths (
                       path_key TEXT PRIMARY KEY,
                       storage_key TEXT NOT NULL,
                       relative_path TEXT NOT NULL
                   )"""
            )
            self._backfill_path_reservations(connection)

    @staticmethod
    def _storage_key(request_url, capture_timestamp):
        return json.dumps(
            [_canonical_request_url(request_url), capture_timestamp],
            separators=(",", ":"),
        )

    def _backfill_path_reservations(self, connection):
        """Reserve paths already stored by older cache versions."""
        rows = connection.execute(
            "SELECT request_url, capture_timestamp, relative_path, raw_relative_path "
            "FROM responses"
        ).fetchall()
        for row in rows:
            for relative_path in (row["relative_path"], row["raw_relative_path"]):
                if not relative_path:
                    continue
                connection.execute(
                    """INSERT OR IGNORE INTO cache_paths (
                           path_key, storage_key, relative_path
                       ) VALUES (?, ?, ?)""",
                    (
                        relative_path.casefold(),
                        self._storage_key(row["request_url"], row["capture_timestamp"]),
                        relative_path,
                    ),
                )

    def _connect(self):
        connection = sqlite3.connect(self.database, timeout=30)
        connection.row_factory = sqlite3.Row
        return connection

    @contextmanager
    def _database(self):
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def get(self, request_url, requested_timeframe):
        """Return a cached response, or None when it is absent or incomplete."""
        request_url = _canonical_request_url(request_url)
        legacy_binary = None
        with self._database() as connection:
            row = connection.execute(
                """SELECT * FROM responses
                   WHERE request_url = ? AND requested_timeframe = ?""",
                (request_url, requested_timeframe),
            ).fetchone()
            if row is None:
                return None
            cached_headers = json.loads(row["headers"])
            raw_headers = json.loads(row["source_headers"] or "{}")
            if (
                row["body_format_version"] < BODY_FORMAT_VERSION
                and self._has_rewritten_text_content(cached_headers)
            ):
                if not row["raw_relative_path"] or not raw_headers:
                    # Legacy text bodies contain Timeprox's edits and cannot be
                    # promoted to raw. Keep them until a fresh pair is stored.
                    return None
                raw_path = self.root.joinpath(*row["raw_relative_path"].split("/"))
                try:
                    raw_body = raw_path.read_bytes()
                except OSError:
                    return None
                return CacheEntry(
                    status=row["status"],
                    headers=cached_headers,
                    body=raw_body,
                    archive_url=row["archive_url"],
                    capture_timestamp=row["capture_timestamp"],
                    needs_processing=True,
                    source_headers=raw_headers,
                )
            body_path = self.root.joinpath(*row["relative_path"].split("/"))
            try:
                body = body_path.read_bytes()
            except OSError:
                connection.execute(
                    """DELETE FROM responses
                       WHERE request_url = ? AND requested_timeframe = ?""",
                    (request_url, requested_timeframe),
                )
                return None
            if not row["raw_relative_path"]:
                legacy_binary = (
                    row["status"],
                    cached_headers,
                    body,
                    row["archive_url"],
                    row["capture_timestamp"],
                )
            elif row["body_format_version"] < BODY_FORMAT_VERSION:
                connection.execute(
                    """UPDATE responses SET body_format_version = ?
                       WHERE request_url = ? AND requested_timeframe = ?""",
                    (BODY_FORMAT_VERSION, request_url, requested_timeframe),
                )
        if legacy_binary is not None:
            status, cached_headers, body, archive_url, capture_time = legacy_binary
            self.put(
                request_url,
                requested_timeframe,
                capture_time,
                status,
                cached_headers,
                body,
                archive_url,
                raw_body=body,
                source_headers={},
            )
            return self.get(request_url, requested_timeframe)
        return CacheEntry(
            status=row["status"],
            headers=cached_headers,
            body=body,
            archive_url=row["archive_url"],
            capture_timestamp=row["capture_timestamp"],
        )

    @staticmethod
    def _has_rewritten_text_content(headers):
        content_type = next(
            (value for name, value in headers.items() if name.lower() == "content-type"),
            "",
        )
        return content_type.lower().startswith(("text/html", "text/plain", "text/css"))

    def put(
        self,
        request_url,
        requested_timeframe,
        capture_timestamp,
        status,
        headers,
        body,
        archive_url,
        raw_body=None,
        source_headers=None,
    ):
        """Persist raw archive bytes and the response body served to clients."""
        raw_body = body if raw_body is None else raw_body
        source_headers = {} if source_headers is None else source_headers
        canonical_url = _canonical_request_url(request_url)
        storage_key = self._storage_key(canonical_url, capture_timestamp)
        with self._database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            raw_relative_path = self._reserve_path(
                connection, request_url, capture_timestamp, "raw", storage_key
            )
            processed_relative_path = self._reserve_path(
                connection, request_url, capture_timestamp, "processed", storage_key
            )
            self._write_body(raw_relative_path, raw_body)
            self._write_body(processed_relative_path, body)
            connection.execute(
                """INSERT INTO responses (
                       request_url, requested_timeframe, capture_timestamp,
                       relative_path, status, headers, archive_url, body_format_version,
                       raw_relative_path, source_headers
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (request_url, requested_timeframe) DO UPDATE SET
                       capture_timestamp = excluded.capture_timestamp,
                       relative_path = excluded.relative_path,
                       status = excluded.status,
                       headers = excluded.headers,
                       archive_url = excluded.archive_url,
                       body_format_version = excluded.body_format_version,
                       raw_relative_path = excluded.raw_relative_path,
                       source_headers = excluded.source_headers""",
                (
                    canonical_url,
                    requested_timeframe,
                    capture_timestamp,
                    processed_relative_path,
                    status,
                    json.dumps(headers, separators=(",", ":")),
                    archive_url,
                    BODY_FORMAT_VERSION,
                    raw_relative_path,
                    json.dumps(source_headers, separators=(",", ":")),
                ),
            )

    def update_processed(self, request_url, requested_timeframe, headers, body):
        """Replace only a derived response after processing a cached raw body."""
        request_url = _canonical_request_url(request_url)
        with self._database() as connection:
            row = connection.execute(
                """SELECT relative_path FROM responses
                   WHERE request_url = ? AND requested_timeframe = ?""",
                (request_url, requested_timeframe),
            ).fetchone()
            if row is None:
                return
            self._write_body(row["relative_path"], body)
            connection.execute(
                """UPDATE responses
                   SET headers = ?, body_format_version = ?
                   WHERE request_url = ? AND requested_timeframe = ?""",
                (
                    json.dumps(headers, separators=(",", ":")),
                    BODY_FORMAT_VERSION,
                    request_url,
                    requested_timeframe,
                ),
            )

    def _reserve_path(self, connection, request_url, capture_timestamp, tree, storage_key):
        suffix = cache_location(request_url, capture_timestamp)
        candidate_path = f"{tree}/{suffix}"
        candidate_key = candidate_path.casefold()
        reservation = connection.execute(
            "SELECT storage_key, relative_path FROM cache_paths WHERE path_key = ?",
            (candidate_key,),
        ).fetchone()
        if reservation is not None and reservation["storage_key"] != storage_key:
            suffix = cache_location(request_url, capture_timestamp, force_hash=True)
            candidate_path = f"{tree}/{suffix}"
            candidate_key = candidate_path.casefold()
            reservation = connection.execute(
                "SELECT storage_key, relative_path FROM cache_paths WHERE path_key = ?",
                (candidate_key,),
            ).fetchone()
            if reservation is not None and reservation["storage_key"] != storage_key:
                raise RuntimeError("hashed cache path is already reserved")
        if reservation is not None:
            return reservation["relative_path"]
        connection.execute(
            """INSERT INTO cache_paths (path_key, storage_key, relative_path)
               VALUES (?, ?, ?)""",
            (candidate_key, storage_key, candidate_path),
        )
        return candidate_path

    def _write_body(self, relative_path, body):
        body_path = self.root.joinpath(*relative_path.split("/"))
        body_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=body_path.parent, delete=False) as stream:
            temp_path = Path(stream.name)
            stream.write(body)
        try:
            os.replace(temp_path, body_path)
        finally:
            temp_path.unlink(missing_ok=True)
