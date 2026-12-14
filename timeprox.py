#!/usr/bin/env python3
"""HTTP proxy that serves pages through the Internet Archive Wayback Machine."""

import argparse
import codecs
from datetime import datetime, timedelta, timezone
import errno
from email.utils import parsedate_to_datetime
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import logging
import os
import random
import re
from threading import BoundedSemaphore
from types import SimpleNamespace
from urllib.parse import urljoin, urlsplit, urlunsplit

from cache import ResponseCache, resolve_cache_dir
from wayback import WaybackClient, WaybackSession
from wayback.exceptions import NoMementoError, MementoPlaybackError, RateLimitError
from wayback_httpx import HTTPXTransportAdapter


DEFAULT_PORT = 3000
DEFAULT_TIMEFRAME = ""
PROXY_NAME = "timeprox"
LOGGER = logging.getLogger(PROXY_NAME)
VERSION = "0.6.0"
TIMEFRAME_FALLBACK = "19980614065737"
DEFAULT_USER_AGENT = (
    f"{PROXY_NAME}/{VERSION} (Python; https://github.com/remino/timeprox)"
)
TEXT_TYPES = ("text/html", "text/plain", "text/css")
ASSET_REPLAY_WINDOW = timedelta(days=730)
ASSET_REQUEST_TIMEOUT = 15
ASSET_REQUEST_RETRIES = 2
ASSET_REQUEST_BACKOFF = 1
WAYBACK_FETCH_LIMIT = 6
WAYBACK_FETCH_SEMAPHORE = BoundedSemaphore(WAYBACK_FETCH_LIMIT)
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


class ReplayAssetSession(WaybackSession):
    """Wayback session with jittered delays for retryable responses/errors."""

    def get_retry_delay(self, retries, response=None):
        delay = super().get_retry_delay(retries, response)
        if response is not None and (
            response.status_code == 429 or not self.should_retry(response)
        ):
            return delay
        return delay + random.uniform(0.25, 0.75)


def fetch_memento(client, target, exact, target_window):
    """Fetch one memento while holding a slot for the Wayback host."""
    with WAYBACK_FETCH_SEMAPHORE:
        with client.get_memento(
            target,
            exact=exact,
            target_window=target_window,
        ) as memento:
            body = memento.content
            snapshot = SimpleNamespace(
                status_code=memento.status_code,
                headers=dict(memento.headers),
                _raw_headers=dict(_raw_memento_headers(memento)),
                encoding=memento.encoding,
                url=getattr(memento, "url", None),
                memento_url=memento.memento_url,
            )
    return body, snapshot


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


def _is_archive_replay_url(value):
    parsed = urlsplit(value)
    host = (parsed.hostname or "").lower()
    archive_host = host == "web.archive.org"
    replay_path = re.match(
        r"^/web/\d{1,14}(?:(?:[a-z]{2}|fw)_)?/", parsed.path, re.I
    )
    return bool(replay_path and (archive_host or not parsed.netloc))


def _http_archive_url(value):
    parsed = urlsplit(value)
    if (parsed.hostname or "").lower() == "web.archive.org":
        return urlunsplit(("http", parsed.netloc, parsed.path, parsed.query, parsed.fragment))
    if not parsed.netloc and re.match(
        r"^/web/\d{1,14}(?:(?:[a-z]{2}|fw)_)?/", parsed.path, re.I
    ):
        return urlunsplit(("http", "web.archive.org", parsed.path, parsed.query, parsed.fragment))
    return value


def _replay_original_url(value):
    parsed = urlsplit(value)
    match = re.match(
        r"^/web/\d{1,14}(?:(?:[a-z]{2}|fw)_)?/(https?://.+)$",
        parsed.path,
        re.I,
    )
    if not match:
        return None
    target = match.group(1)
    if parsed.query:
        target += "?" + parsed.query
    if parsed.fragment:
        target += "#" + parsed.fragment
    return target


def original_page_url(request_url, memento=None, host_header=None):
    """Resolve the archived page URL used as the base for relative assets."""
    parsed = urlsplit(request_url)
    is_replay = bool(
        re.match(r"^/web/\d{1,14}(?:(?:[a-z]{2}|fw)_)?/", parsed.path, re.I)
    )
    if not is_replay:
        if not parsed.scheme and host_header:
            return urlunsplit(
                ("http", host_header, parsed.path, parsed.query, parsed.fragment)
            )
        return request_url

    memento_url = getattr(memento, "memento_url", None)
    original = _replay_original_url(memento_url) if memento_url else None
    if original:
        return original
    original = _replay_original_url(request_url)
    if original:
        return original
    return getattr(memento, "url", None)


def is_wayback_replay_request(request_url):
    """Return whether a request explicitly names a Wayback replay URL."""
    return bool(
        re.match(
            r"^/web/\d{1,14}(?:(?:[a-z]{2}|fw)_)?/",
            urlsplit(request_url).path,
            re.I,
        )
    )


def filter_text(body, page_url=None, capture_time=None, css_document=False, html_document=True):
    """Remove Wayback UI and rewrite static references to the selected replay."""
    if html_document:
        body = re.sub(r"^[\s\t\r\n]+<", "<", body, count=1, flags=re.I)
        body = re.sub(
            r"(<(?:head|html)[^>]*>).*?<!-- End Wayback Rewrite JS Include -->",
            r"\1",
            body,
            count=1,
            flags=re.I | re.S,
        )

    kept_urls = []

    def hold_url(value):
        token = f"\x00TIMEPROX_REPLAY_{len(kept_urls)}\x00"
        kept_urls.append(value)
        return token

    def rewrite_asset(value, html_encoded=False):
        decoded = (html.unescape(value) if html_encoded else value).strip()
        if not decoded or decoded.startswith("#"):
            return None
        parts = urlsplit(decoded)
        if parts.scheme and parts.scheme.lower() not in ("http", "https"):
            return None
        if _is_archive_replay_url(decoded):
            return _http_archive_url(decoded)
        if (parts.hostname or "").lower() == "web.archive.org":
            return _http_archive_url(decoded)
        if not capture_time or not re.fullmatch(r"\d{1,14}", str(capture_time)):
            return None
        if not parts.scheme and not page_url:
            return None
        resolved = urljoin(page_url, decoded) if not parts.scheme else decoded
        resolved_parts = urlsplit(resolved)
        if resolved_parts.scheme.lower() not in ("http", "https") or not resolved_parts.netloc:
            return None
        fragment = f"#{resolved_parts.fragment}" if resolved_parts.fragment else ""
        target = urlunsplit(
            (resolved_parts.scheme, resolved_parts.netloc, resolved_parts.path, resolved_parts.query, "")
        )
        return f"http://web.archive.org/web/{capture_time}id_/{target}{fragment}"

    def rewrite_html_asset(value):
        rewritten = rewrite_asset(value, html_encoded=True)
        if rewritten is None:
            return value
        return hold_url(html.escape(rewritten, quote=False))

    def rewrite_css(css, html_attribute=False):
        def replace_url(match):
            quote_char, value = match.group(1), match.group(2)
            rewritten = rewrite_asset(value, html_encoded=html_attribute)
            if rewritten is None:
                return match.group(0)
            if html_attribute:
                rewritten = html.escape(rewritten, quote=False)
            return "url(" + quote_char + hold_url(rewritten) + quote_char + ")"

        return re.sub(
            r"url\(\s*([\"']?)(.*?)\1\s*\)",
            replace_url,
            css,
            flags=re.I | re.S,
        )

    def replace_attribute(tag, attribute, transform):
        pattern = re.compile(
            rf"(\b{attribute}\s*=\s*)(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))",
            re.I,
        )

        def replace(match):
            if match.group(2) is not None:
                quote_char, value = '"', match.group(2)
            elif match.group(3) is not None:
                quote_char, value = "'", match.group(3)
            else:
                quote_char, value = "", match.group(4)
            return match.group(1) + quote_char + transform(value) + quote_char

        return pattern.sub(replace, tag, count=1)

    def rewrite_asset_tag(match):
        tag_name = match.group(1).lower()
        tag = match.group(0)
        attribute = None
        if tag_name in ("img", "script", "iframe"):
            attribute = "src"
        elif tag_name == "object":
            attribute = "data"
        elif tag_name == "link" and re.search(
            r"\brel\s*=\s*(?:\"[^\"]*\bstylesheet\b[^\"]*\"|"
            r"'[^']*\bstylesheet\b[^']*'|stylesheet\b)",
            tag,
            re.I,
        ):
            attribute = "href"
        if attribute:
            tag = replace_attribute(tag, attribute, rewrite_html_asset)
        return tag

    if css_document:
        body = rewrite_css(body)
    elif html_document:
        body = re.sub(
            r"<(img|script|link|iframe|object)\b[^>]*>",
            rewrite_asset_tag,
            body,
            flags=re.I,
        )
        body = re.sub(
            r"(<style\b[^>]*>)(.*?)(</style\s*>)",
            lambda style: style.group(1) + rewrite_css(style.group(2)) + style.group(3),
            body,
            flags=re.I | re.S,
        )
        body = re.sub(
            r"(\bstyle\s*=\s*)(\"[^\"]*\"|'[^']*')",
            lambda style: style.group(1)
            + style.group(2)[0]
            + rewrite_css(style.group(2)[1:-1], html_attribute=True)
            + style.group(2)[0],
            body,
            flags=re.I,
        )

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


def rewrite_text_body(
    body, memento, encoding=None, page_url=None, capture_time=None
):
    """Rewrite Wayback URLs without changing the source text encoding."""
    encoding = memento_encoding(memento) if encoding is None else encoding
    if encoding is None:
        return body
    try:
        text = body.decode(encoding, errors="surrogateescape")
        content_type = archived_content_type(memento).lower()
        rewritten = filter_text(
            text,
            page_url=page_url,
            capture_time=capture_time,
            css_document=content_type.startswith("text/css"),
            html_document=content_type.startswith("text/html"),
        )
        if rewritten == text:
            return body
        return rewritten.encode(encoding, errors="surrogateescape")
    except (LookupError, UnicodeError):
        return body


def source_header_metadata(memento, page_url=None):
    """Keep the source headers needed to regenerate the processed response."""
    return {
        "headers": dict(memento.headers),
        "raw_headers": dict(_raw_memento_headers(memento)),
        "encoding": memento.encoding,
        "original_url": page_url,
    }


def memento_from_source_metadata(metadata):
    """Reconstruct the small memento interface used by response processing."""
    return SimpleNamespace(
        headers=metadata["headers"],
        _raw_headers=metadata.get("raw_headers", {}),
        encoding=metadata.get("encoding"),
    )


def prepare_memento_response(body, memento, page_url=None, capture_time=None):
    """Apply Timeprox's text rewriting and derive headers for a replay response."""
    content_type = archived_content_type(memento)
    encoding, charset_known = memento_encoding_info(memento)
    capture_time = capture_time or capture_timestamp(
        getattr(memento, "memento_url", "")
    )
    if content_type.lower().startswith(TEXT_TYPES):
        body = rewrite_text_body(
            body, memento, encoding, page_url, capture_time
        )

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
    headers = {
        "Content-Type": "text/plain; charset=utf-8",
        "Content-Length": str(len(body)),
    }
    if retry_after:
        headers["Retry-After"] = str(retry_after)
    write_response(handler, status, headers, body)


def write_response(handler, status, headers, body):
    """Write an HTTP response, quietly stopping if the client disconnected."""
    try:
        handler.send_response(status)
        for name, value in headers.items():
            handler.send_header(name, value)
        handler.end_headers()
        handler.wfile.write(body)
    except OSError as error:
        if error.errno not in {
            errno.EPIPE,
            errno.ECONNRESET,
            errno.ECONNABORTED,
            errno.ENOTCONN,
        }:
            raise
        handler.close_connection = True
        LOGGER.debug("Client disconnected while receiving HTTP %s", status)


def upstream_error_message(error):
    """Return a readable upstream error, including an HTTP response body."""
    messages = []
    message = str(error).strip()
    if message:
        messages.append(message)

    response = getattr(error, "response", None)
    if response is not None:
        response_headers = getattr(response, "headers", {}) or {}
        content_type = response_headers.get("Content-Type", "")
        if content_type.lower().startswith(
            ("text/", "application/json", "application/xml")
        ):
            try:
                response_text = response.text.strip()
            except Exception:
                response_text = ""
            if response_text and response_text not in messages:
                messages.append(response_text)

    cleaned = []
    for item in messages:
        item = "".join(char for char in item if char in "\n\t" or ord(char) >= 32)
        if item:
            cleaned.append(item[:1500])
    return "\n".join(cleaned)


def proxy_error_page(title, error, request_url, target):
    """Build a plain-text error page with the failing request and upstream detail."""
    lines = [
        f"{PROXY_NAME}: {title}",
        f"Request: {request_url}",
        f"Wayback URL: {target}",
    ]
    detail = upstream_error_message(error)
    if detail:
        lines.extend(("", f"Upstream details: {detail}"))
    return "\n".join(lines)


class ProxyHandler(BaseHTTPRequestHandler):
    """Fetch and relay archived responses to browser clients."""

    protocol_version = "HTTP/1.0"
    timeframe = DEFAULT_TIMEFRAME
    cache = None
    transport_adapter = None

    def send_memento_response(self, status, headers, body, memento_url, request_url):
        response_headers = dict(headers)
        response_headers.update(
            {
                "X-timeprox-archive-url": memento_url,
                "X-timeprox-request-time": format_date(),
                "X-timeprox-request-url": request_url,
            }
        )
        write_response(self, status, response_headers, body)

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
            except Exception:
                LOGGER.exception("Cache read failed for %s", request_url)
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
                            cached.body,
                            source_memento,
                            page_url=(cached.source_headers or {}).get("original_url"),
                            capture_time=cached.capture_timestamp,
                        )
                        self.cache.update_processed(
                            request_url,
                            requested_timeframe,
                            cached_headers,
                            cached_body,
                        )
                    except Exception:
                        LOGGER.exception("Cache refresh failed for %s", request_url)
                        cached = None
                if cached is not None:
                    LOGGER.info("%s => %s [cache]", request_url, cached.archive_url)
                    self.send_memento_response(
                        cached.status,
                        cached_headers,
                        cached_body,
                        cached.archive_url,
                        request_url,
                    )
                    return

        user_agent = self.headers.get("User-Agent", DEFAULT_USER_AGENT)
        replay_request = is_wayback_replay_request(request_url)
        target = prepare_memento_url(
            archive_url(request_url, requested_timeframe)
        )
        response_started = False
        try:
            session_options = (
                {
                    "timeout": ASSET_REQUEST_TIMEOUT,
                    "retries": ASSET_REQUEST_RETRIES,
                    "backoff": ASSET_REQUEST_BACKOFF,
                }
                if replay_request
                else {}
            )
            session_class = ReplayAssetSession if replay_request else WaybackSession
            session = session_class(user_agent=user_agent, **session_options)
            if self.transport_adapter is not None:
                self.transport_adapter.mount(session)
            with WaybackClient(session=session) as client:
                raw_body, memento = fetch_memento(
                    client,
                    target,
                    exact=False,
                    target_window=(
                        ASSET_REPLAY_WINDOW if replay_request else timedelta.max
                    ),
                )
                LOGGER.info("%s => %s", request_url, memento.memento_url)
                page_url = original_page_url(
                    request_url, memento, self.headers.get("Host")
                )
                capture_time = capture_timestamp(memento.memento_url)
                body, headers = prepare_memento_response(
                    raw_body, memento, page_url, capture_time
                )
                memento_url = memento.memento_url
                if self.cache is not None:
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
                                source_headers=source_header_metadata(
                                    memento, page_url
                                ),
                            )
                        except Exception:
                            LOGGER.exception("Cache write failed for %s", request_url)

                response_started = True
                self.send_memento_response(
                    memento.status_code, headers, body, memento_url, request_url
                )
        except (NoMementoError, MementoPlaybackError) as error:
            if response_started:
                self.close_connection = True
                return
            LOGGER.warning(
                "Wayback replay failed (404) request=%s target=%s error=%s",
                request_url,
                target,
                upstream_error_message(error) or "no capture available",
            )
            send_text_response(
                self,
                404,
                proxy_error_page("Not Found", error, request_url, target),
            )
        except RateLimitError as error:
            if response_started:
                self.close_connection = True
                return
            LOGGER.warning(
                "Wayback rate limit (429) request=%s target=%s error=%s",
                request_url,
                target,
                upstream_error_message(error) or "rate limit exceeded",
            )
            send_text_response(
                self,
                429,
                proxy_error_page(
                    "Wayback rate limit exceeded", error, request_url, target
                ),
                error.retry_after,
            )
        except Exception as error:  # upstream and transport errors become a proxy gateway error
            LOGGER.exception(
                "Wayback request failed (502) request=%s target=%s timeframe=%s",
                request_url,
                target,
                requested_timeframe,
            )
            if response_started:
                self.close_connection = True
                return
            send_text_response(
                self,
                502,
                proxy_error_page("Bad Gateway", error, request_url, target),
            )

    def log_message(self, _format, *_args):
        return


def main(argv=None):
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    args = parse_args(argv)
    ProxyHandler.timeframe = args.timeframe
    ProxyHandler.cache = ResponseCache(args.cache_dir)
    ProxyHandler.transport_adapter = HTTPXTransportAdapter(
        max_connections=WAYBACK_FETCH_LIMIT
    )
    server = ThreadingHTTPServer(("", args.port), ProxyHandler)
    print(f"HTTP Proxy: http://localhost:{args.port}")
    print(f"Cache: {args.cache_dir}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        ProxyHandler.transport_adapter.shutdown()


if __name__ == "__main__":
    main()
