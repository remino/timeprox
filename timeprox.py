#!/usr/bin/env python3
"""HTTP proxy that serves pages through the Internet Archive Wayback Machine."""

import argparse
import codecs
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import re
from types import SimpleNamespace
from urllib.parse import urlsplit

from cache import ResponseCache, resolve_cache_dir
from wayback import WaybackClient, WaybackSession
from wayback.exceptions import NoMementoError, MementoPlaybackError, RateLimitError


DEFAULT_PORT = 3000
DEFAULT_TIMEFRAME = ""
PROXY_NAME = "timeprox"
VERSION = "0.6.0"
TIMEFRAME_FALLBACK = "19980614065737"
DEFAULT_USER_AGENT = (
    f"{PROXY_NAME}/{VERSION} (Python; https://github.com/remino/timeprox)"
)
TEXT_TYPES = ("text/html", "text/plain")
HOP_BY_HOP_HEADERS = {
    "connection",
    "content-encoding",
    "content-length",
    "keep-alive",
    "link",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}


def archive_url(request_url, timeframe=DEFAULT_TIMEFRAME):
    """Map an absolute browser URL to the corresponding Wayback URL."""
    parsed = urlsplit(request_url)
    if re.match(r"^/web/\d+(?:[a-z]{2}_)?/", parsed.path, flags=re.I):
        query = f"?{parsed.query}" if parsed.query else ""
        return f"https://web.archive.org{parsed.path}{query}"
    capture_time = timeframe + TIMEFRAME_FALLBACK[len(timeframe) :]
    return f"https://web.archive.org/web/{capture_time}id_/{request_url}"


def prepare_memento_url(url):
    """Expand abbreviated capture dates for the Wayback client parser."""
    match = re.match(r"^(https://web\.archive\.org/web/)(\d{1,14})([a-z]{2}_)?/(.+)$", url, re.I)
    if not match or len(match.group(2)) == 14:
        return url
    prefix, timestamp, mode, original_url = match.groups()
    normalized = f"{prefix}{timestamp.ljust(14, '0')}{mode or ''}/{original_url}"
    return normalized


def filter_text(body):
    """Remove Wayback UI and route navigation and static assets appropriately."""
    body = re.sub(r"^[\s\t\r\n]+<", "<", body, count=1, flags=re.I)
    body = re.sub(
        r"(<(?:head|html)[^>]*>).*?<!-- End Wayback Rewrite JS Include -->",
        r"\1",
        body,
        count=1,
        flags=re.I | re.S,
    )

    kept_urls = []

    def keep_replay_url(match):
        value = match.group(0)
        value = re.sub(r"^https://web\.archive\.org/", "http://web.archive.org/", value, flags=re.I)
        value = re.sub(r"^//web\.archive\.org/", "http://web.archive.org/", value, flags=re.I)
        if value.startswith("/web/"):
            value = "http://web.archive.org" + value
        token = f"\x00TIMEPROX_REPLAY_{len(kept_urls)}\x00"
        kept_urls.append(value)
        return token

    replay_url = re.compile(
        r"(?:(?:https?:)?//web\.archive\.org/web/\d{1,14}(?:(?:[a-z]{2}|fw)_)?/[^\"'\s<>),]+|"
        r"/web/\d{1,14}(?:(?:[a-z]{2}|fw)_)?/[^\"'\s<>),]+)",
        re.I,
    )

    def preserve_attribute(match, attribute):
        tag = match.group(0)
        attr_pattern = re.compile(
            rf"(\b{attribute}\s*=\s*)([\"']?)([^\"'\s>]+)", re.I
        )
        return attr_pattern.sub(
            lambda attr: attr.group(1) + attr.group(2) + replay_url.sub(keep_replay_url, attr.group(3)),
            tag,
            count=1,
        )

    def preserve_asset_tag(match):
        tag_name = match.group(1).lower()
        tag = match.group(0)
        if tag_name == "link" and not re.search(r"\brel\s*=\s*([\"']?)[^\"'\s>]*stylesheet", tag, re.I):
            return tag
        attribute = "data" if tag_name == "object" else "href" if tag_name == "link" else "src"
        return preserve_attribute(match, attribute)

    body = re.sub(r"<(img|script|link|iframe|object)\b[^>]*>", preserve_asset_tag, body, flags=re.I)
    body = re.sub(r"url\(\s*([\"']?)(.*?)\1\s*\)", lambda match: "url(" + match.group(1) + replay_url.sub(keep_replay_url, match.group(2)) + match.group(1) + ")", body, flags=re.I)

    # Other replay links, including ordinary navigation and form actions, point
    # back to the archived site's URL and are fetched through Timeprox as needed.
    body = re.sub(
        r"(?:https?:)?//web\.archive\.org/web/\d{1,14}(?:(?:[a-z]{2}|fw)_)?/|/web/\d{1,14}(?:(?:[a-z]{2}|fw)_)?/",
        "",
        body,
        flags=re.I,
    )
    for index, value in enumerate(kept_urls):
        body = body.replace(f"\x00TIMEPROX_REPLAY_{index}\x00", value)
    return re.sub(r"https://web\.archive\.org/", "http://web.archive.org/", body, flags=re.I)


def response_headers(headers):
    """Return archived headers after removing proxy and connection metadata."""
    connection_headers = {
        name.strip().lower()
        for name in headers.get("Connection", "").split(",")
    }
    forwarded = {}
    for name, value in headers.items():
        lower_name = name.lower()
        response_name = re.sub(r"^x-archive-orig-", "", name, flags=re.I)
        if lower_name in HOP_BY_HOP_HEADERS or response_name.lower() in HOP_BY_HOP_HEADERS:
            continue
        if lower_name in connection_headers or response_name.lower() in connection_headers:
            continue
        if re.match(r"^x-archive-(?!orig)", name, flags=re.I):
            continue
        forwarded[response_name] = value
    return forwarded


def format_date():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def capture_timestamp(archive_url):
    """Extract the capture timestamp from a Wayback replay URL."""
    match = re.search(r"/web/(\d{1,14})(?:[a-z]{2}_)?/", urlsplit(archive_url).path, re.I)
    return match.group(1) if match else None


def _raw_memento_headers(memento):
    raw_headers = getattr(memento, "_raw_headers", {})
    return raw_headers if hasattr(raw_headers, "get") else {}


def archived_content_type(memento):
    """Return the archived Content-Type when Wayback exposes it."""
    raw_headers = _raw_memento_headers(memento)
    return (
        raw_headers.get("X-Archive-Orig-Content-Type")
        or memento.headers.get("Content-Type", "")
    )


def _content_type_charset(content_type):
    match = re.search(
        r'(?:^|;)\s*charset\s*=\s*(?:"([^"]+)"|\'([^\']+)\'|([^;\s]+))',
        content_type,
        re.I,
    )
    if not match:
        return None
    label = next(group for group in match.groups() if group is not None).strip()
    try:
        return codecs.lookup(label).name
    except LookupError:
        return None


def memento_encoding_info(memento):
    """Return the source encoding and whether a charset can be announced."""
    raw_headers = _raw_memento_headers(memento)
    archived_type = raw_headers.get("X-Archive-Orig-Content-Type", "")
    encoding = _content_type_charset(archived_type)
    if encoding:
        return encoding, True

    replay_types = (
        memento.headers.get("Content-Type", ""),
        raw_headers.get("Content-Type", ""),
    )
    for content_type in replay_types:
        encoding = _content_type_charset(content_type)
        if encoding:
            return encoding, True

    inferred = raw_headers.get("X-Archive-Guessed-Charset")
    if inferred:
        inferred = inferred.strip()
        try:
            return codecs.lookup(inferred).name, True
        except LookupError:
            pass
    if memento.encoding:
        try:
            return codecs.lookup(memento.encoding).name, False
        except LookupError:
            pass
    # Latin-1 is a reversible byte mapping when Wayback provides no charset.
    return "latin-1", False


def memento_encoding(memento):
    """Select the archived charset, inferred charset, or package encoding."""
    return memento_encoding_info(memento)[0]


def add_content_type_charset(content_type, encoding):
    """Add a known charset when the archived Content-Type lacks one."""
    if not content_type or _content_type_charset(content_type):
        return content_type
    content_type = re.sub(
        r';\s*charset\s*=\s*(?:"[^"]+"|\'[^\']+\'|[^;\s]+)',
        "",
        content_type,
        flags=re.I,
    ).rstrip(" ;")
    return f"{content_type}; charset={encoding}"


def rewrite_text_body(body, memento, encoding=None):
    """Rewrite Wayback URLs without changing the source text encoding."""
    encoding = memento_encoding(memento) if encoding is None else encoding
    if encoding is None:
        return body
    try:
        text = body.decode(encoding, errors="surrogateescape")
        rewritten = filter_text(text)
        if rewritten == text:
            return body
        return rewritten.encode(encoding, errors="surrogateescape")
    except (LookupError, UnicodeError):
        return body


def source_header_metadata(memento):
    """Keep the source headers needed to regenerate the processed response."""
    return {
        "headers": dict(memento.headers),
        "raw_headers": dict(_raw_memento_headers(memento)),
        "encoding": memento.encoding,
    }


def memento_from_source_metadata(metadata):
    """Reconstruct the small memento interface used by response processing."""
    return SimpleNamespace(
        headers=metadata["headers"],
        _raw_headers=metadata.get("raw_headers", {}),
        encoding=metadata.get("encoding"),
    )


def prepare_memento_response(body, memento):
    """Apply Timeprox's text rewriting and derive headers for a replay response."""
    content_type = archived_content_type(memento)
    encoding, charset_known = memento_encoding_info(memento)
    if content_type.lower().startswith(TEXT_TYPES):
        body = rewrite_text_body(body, memento, encoding)

    headers = response_headers(memento.headers)
    original_content_type = _raw_memento_headers(memento).get(
        "X-Archive-Orig-Content-Type"
    )
    if original_content_type:
        headers["Content-Type"] = original_content_type
    if content_type.lower().startswith(TEXT_TYPES) and charset_known:
        headers["Content-Type"] = add_content_type_charset(
            headers.get("Content-Type") or content_type,
            encoding,
        )
    return body, headers


def request_timeframe(headers, fallback=DEFAULT_TIMEFRAME):
    """Select a per-request timeframe from custom or Memento headers."""
    timeframe = headers.get("X-Timeprox-Timeframe")
    if timeframe is not None:
        timeframe = timeframe.strip()
        if not re.fullmatch(r"[0-9]{1,14}", timeframe):
            raise ValueError("X-Timeprox-Timeframe must contain 1 to 14 digits")
        return timeframe

    accept_datetime = headers.get("Accept-Datetime")
    if accept_datetime is not None:
        try:
            requested_date = parsedate_to_datetime(accept_datetime)
        except (TypeError, ValueError, OverflowError) as error:
            raise ValueError("Accept-Datetime must be a valid HTTP date") from error
        if requested_date is None:
            raise ValueError("Accept-Datetime must be a valid HTTP date")
        if requested_date.tzinfo is None:
            requested_date = requested_date.replace(tzinfo=timezone.utc)
        return requested_date.astimezone(timezone.utc).strftime("%Y%m%d%H%M%S")

    return fallback


def parse_args(argv=None, environ=None):
    parser = argparse.ArgumentParser(description="HTTP proxy to the Wayback Machine")
    parser.add_argument("-p", "--port", type=int, help="port to listen on (default: 3000)")
    parser.add_argument(
        "-c",
        "--cache-dir",
        help="cache directory (default: XDG cache directory)",
    )
    parser.add_argument(
        "-t",
        "--timeframe",
        dest="timeframe",
        help="Wayback timeframe or prefix (default: 19980614065737)",
    )
    args = parser.parse_args(argv)
    environ = os.environ if environ is None else environ

    raw_port = args.port if args.port is not None else environ.get("PORT", DEFAULT_PORT)
    try:
        args.port = int(raw_port)
    except (TypeError, ValueError):
        parser.error("PORT and --port must be integers")
    if not 0 <= args.port <= 65535:
        parser.error("PORT and --port must be between 0 and 65535")

    if args.timeframe is None:
        args.timeframe = environ.get("TIMEPROX_TIMEFRAME", DEFAULT_TIMEFRAME)
    args.cache_dir = resolve_cache_dir(args.cache_dir, environ)
    return args


def send_text_response(handler, status, text, retry_after=None):
    body = text.encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "text/plain; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    if retry_after:
        handler.send_header("Retry-After", str(retry_after))
    handler.end_headers()
    handler.wfile.write(body)


class ProxyHandler(BaseHTTPRequestHandler):
    """Fetch and relay archived responses to browser clients."""

    protocol_version = "HTTP/1.0"
    timeframe = DEFAULT_TIMEFRAME
    cache = None

    def send_memento_response(self, status, headers, body, memento_url, request_url):
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("X-timeprox-archive-url", memento_url)
        self.send_header("X-timeprox-request-time", format_date())
        self.send_header("X-timeprox-request-url", request_url)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        request_url = self.path
        try:
            requested_timeframe = request_timeframe(self.headers, self.timeframe)
        except ValueError as error:
            send_text_response(self, 400, f"{PROXY_NAME}: {error}")
            return

        if self.cache is not None:
            try:
                cached = self.cache.get(request_url, requested_timeframe)
            except Exception as error:
                print(f"{PROXY_NAME}: cache read failed: {error}")
                cached = None
            if cached is not None:
                cached_body = cached.body
                cached_headers = cached.headers
                if cached.needs_processing:
                    try:
                        source_memento = memento_from_source_metadata(
                            cached.source_headers or {}
                        )
                        cached_body, cached_headers = prepare_memento_response(
                            cached.body, source_memento
                        )
                        self.cache.update_processed(
                            request_url,
                            requested_timeframe,
                            cached_headers,
                            cached_body,
                        )
                    except Exception as error:
                        print(f"{PROXY_NAME}: cache refresh failed: {error}")
                        cached = None
                if cached is not None:
                    print(f"[{format_date()}] {request_url} => {cached.archive_url} [cache]")
                    self.send_memento_response(
                        cached.status,
                        cached_headers,
                        cached_body,
                        cached.archive_url,
                        request_url,
                    )
                    return

        user_agent = self.headers.get("User-Agent", DEFAULT_USER_AGENT)
        target = prepare_memento_url(
            archive_url(request_url, requested_timeframe)
        )
        response_started = False
        try:
            session = WaybackSession(user_agent=user_agent)
            with WaybackClient(session=session) as client:
                with client.get_memento(
                    target, exact=False, target_window=timedelta.max
                ) as memento:
                    print(f"[{format_date()}] {request_url} => {memento.memento_url}")
                    raw_body = memento.content
                    body, headers = prepare_memento_response(raw_body, memento)
                    memento_url = memento.memento_url
                    if self.cache is not None:
                        capture_time = capture_timestamp(memento_url)
                        if capture_time:
                            try:
                                self.cache.put(
                                    request_url,
                                    requested_timeframe,
                                    capture_time,
                                    memento.status_code,
                                    headers,
                                    body,
                                    memento_url,
                                    raw_body=raw_body,
                                    source_headers=source_header_metadata(memento),
                                )
                            except Exception as error:
                                print(f"{PROXY_NAME}: cache write failed: {error}")

                    response_started = True
                    self.send_memento_response(
                        memento.status_code, headers, body, memento_url, request_url
                    )
        except (NoMementoError, MementoPlaybackError):
            if response_started:
                self.close_connection = True
                return
            send_text_response(self, 404, f"{PROXY_NAME}: Not Found")
        except RateLimitError as error:
            if response_started:
                self.close_connection = True
                return
            send_text_response(
                self,
                429,
                f"{PROXY_NAME}: Wayback rate limit exceeded",
                error.retry_after,
            )
        except Exception as error:  # upstream and transport errors become a proxy gateway error
            print(error)
            if response_started:
                self.close_connection = True
                return
            send_text_response(self, 502, f"{PROXY_NAME}: Bad Gateway")

    def log_message(self, _format, *_args):
        return


def main(argv=None):
    args = parse_args(argv)
    ProxyHandler.timeframe = args.timeframe
    ProxyHandler.cache = ResponseCache(args.cache_dir)
    server = ThreadingHTTPServer(("", args.port), ProxyHandler)
    print(f"HTTP Proxy: http://localhost:{args.port}")
    print(f"Cache: {args.cache_dir}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
