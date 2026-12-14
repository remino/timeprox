import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import timedelta
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import patch

from wayback.exceptions import NoMementoError, RateLimitError

from cache import ResponseCache
from timeprox import (
    ProxyHandler,
    TIMEFRAME_FALLBACK,
    archive_url,
    capture_timestamp,
    filter_text,
    is_wayback_replay_request,
    original_page_url,
    parse_args,
    prepare_memento_url,
    request_timeframe,
    response_headers,
)


class ArchiveUrlTests(unittest.TestCase):
    def test_capture_timestamp_comes_from_returned_memento_url(self):
        self.assertEqual(
            capture_timestamp("https://web.archive.org/web/20000101id_/http://example.com/"),
            "20000101",
        )

    def test_default_timeframe_uses_fallback(self):
        self.assertEqual(
            archive_url("http://example.com/"),
            f"https://web.archive.org/web/{TIMEFRAME_FALLBACK}id_/http://example.com/",
        )

    def test_configured_timeframe_is_padded_from_fallback(self):
        self.assertEqual(
            archive_url("http://example.com/", "2001"),
            "https://web.archive.org/web/20010614065737id_/http://example.com/",
        )

    def test_replay_url_is_passed_through(self):
        self.assertEqual(
            archive_url("http://example.com/web/20001231000000id_/http://example.org/"),
            "https://web.archive.org/web/20001231000000id_/http://example.org/",
        )

    def test_abbreviated_replay_timestamp_is_expanded_and_uses_nearest_capture(self):
        url = "https://web.archive.org/web/20000101id_/http://www.yahoo.com/"
        self.assertEqual(
            prepare_memento_url(url),
            "https://web.archive.org/web/20000101000000id_/http://www.yahoo.com/",
        )

    def test_replay_query_string_is_preserved(self):
        request_url = (
            "http://web.archive.org/web/20000101id_/http://example.com/search"
            "?q=retro&lang=en"
        )
        target = archive_url(request_url)
        self.assertEqual(
            target,
            "https://web.archive.org/web/20000101id_/http://example.com/search?q=retro&lang=en",
        )
        self.assertEqual(
            prepare_memento_url(target),
            "https://web.archive.org/web/20000101000000id_/http://example.com/search?q=retro&lang=en",
        )

    def test_origin_form_page_uses_host_header_as_relative_asset_base(self):
        self.assertEqual(
            original_page_url("/docs/index.html", host_header="example.com"),
            "http://example.com/docs/index.html",
        )


class ArgumentTests(unittest.TestCase):
    def test_defaults(self):
        args = parse_args([], environ={})
        self.assertEqual(args.port, 3000)
        self.assertEqual(args.timeframe, "")

    def test_environment_values(self):
        args = parse_args(
            [],
            environ={
                "PORT": "8080",
                "TIMEPROX_TIMEFRAME": "2000",
                "XDG_CACHE_HOME": "/tmp/cache",
            },
        )
        self.assertEqual(args.port, 8080)
        self.assertEqual(args.timeframe, "2000")
        self.assertEqual(str(args.cache_dir), "/tmp/cache/timeprox")

    def test_cli_arguments_override_environment(self):
        args = parse_args(
            ["-p", "9000", "-t", "20000101", "-c", "/tmp/cli-cache"],
            environ={
                "PORT": "8080",
                "TIMEPROX_TIMEFRAME": "1999",
                "TIMEPROX_CACHE_DIR": "/tmp/env-cache",
            },
        )
        self.assertEqual(args.port, 9000)
        self.assertEqual(args.timeframe, "20000101")
        self.assertEqual(str(args.cache_dir), "/tmp/cli-cache")

    def test_cache_environment_variable_is_used(self):
        args = parse_args([], environ={"TIMEPROX_CACHE_DIR": "/tmp/env-cache"})
        self.assertEqual(str(args.cache_dir), "/tmp/env-cache")

    def test_old_environment_variable_names_are_ignored(self):
        args = parse_args(
            [],
            environ={
                "TIMESTAMP": "1999",
                "ARCHIVE_TIMESTAMP": "2001",
                "ARCHIVE_TIME": "2000",
            },
        )
        self.assertEqual(args.timeframe, "")

    def test_long_timeframe_option_is_supported(self):
        args = parse_args(["--timeframe", "1999"], environ={})
        self.assertEqual(args.timeframe, "1999")

    def test_short_help_option_displays_usage(self):
        output = StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit) as exit_error:
            parse_args(["-h"], environ={})
        self.assertEqual(exit_error.exception.code, 0)
        self.assertIn("usage:", output.getvalue())


class TimeframeHeaderTests(unittest.TestCase):
    def test_custom_timeframe_header_accepts_prefix(self):
        self.assertEqual(request_timeframe({"X-Timeprox-Timeframe": "1999"}), "1999")

    def test_accept_datetime_is_converted_to_utc_wayback_timeframe(self):
        self.assertEqual(
            request_timeframe({"Accept-Datetime": "Fri, 31 Dec 1999 23:59:59 GMT"}),
            "19991231235959",
        )

    def test_custom_timeframe_takes_precedence(self):
        self.assertEqual(
            request_timeframe(
                {
                    "X-Timeprox-Timeframe": "2001",
                    "Accept-Datetime": "Fri, 31 Dec 1999 23:59:59 GMT",
                }
            ),
            "2001",
        )

    def test_missing_headers_use_configured_fallback(self):
        self.assertEqual(request_timeframe({}, "2000"), "2000")

    def test_old_custom_header_is_not_supported(self):
        self.assertEqual(
            request_timeframe({"X-Timeprox-Timestamp": "1999"}, "2000"),
            "2000",
        )

    def test_invalid_headers_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "X-Timeprox-Timeframe"):
            request_timeframe({"X-Timeprox-Timeframe": "not-a-date"})
        with self.assertRaisesRegex(ValueError, "Accept-Datetime"):
            request_timeframe({"Accept-Datetime": "1999"})


class ResponseTests(unittest.TestCase):
    def test_text_rewriting(self):
        text = (
            "\n<html><head><script>banner</script>"
            "<!-- End Wayback Rewrite JS Include --></head>"
            '<a href="https://web.archive.org/web/20000101/http://example.org/">x</a>'
        )
        result = filter_text(text)
        self.assertNotIn("banner", result)
        self.assertIn('href="http://example.org/"', result)

    def test_static_wayback_replay_urls_are_preserved_over_http(self):
        result = filter_text(
            '<img src="https://web.archive.org/web/19990101id_/http://example.org/a.gif">'
            '<script src="https://web.archive.org/web/19990101js_/http://example.org/a.js"></script>'
            '<link rel="stylesheet" href="https://web.archive.org/web/19990101cs_/http://example.org/a.css">'
            '<iframe src="https://web.archive.org/web/19990101if_/http://example.org/"></iframe>'
            '<object data="https://web.archive.org/web/19990101id_/http://example.org/a"></object>'
            '<div style="background:url(https://web.archive.org/web/19990101im_/http://example.org/bg.gif)"></div>'
        )
        self.assertIn('src="http://web.archive.org/web/19990101id_/http://example.org/a.gif"', result)
        self.assertIn('src="http://web.archive.org/web/19990101js_/http://example.org/a.js"', result)
        self.assertIn('href="http://web.archive.org/web/19990101cs_/http://example.org/a.css"', result)
        self.assertIn('src="http://web.archive.org/web/19990101if_/http://example.org/"', result)
        self.assertIn('data="http://web.archive.org/web/19990101id_/http://example.org/a"', result)
        self.assertIn('url(http://web.archive.org/web/19990101im_/http://example.org/bg.gif)', result)

    def test_wayback_navigation_links_are_unwrapped_to_original_urls(self):
        result = filter_text(
            '<a href="https://web.archive.org/web/19990101id_/http://example.org/next">next</a>'
            '<form action="https://web.archive.org/web/19990101/http://example.org/search"></form>'
        )
        self.assertIn('href="http://example.org/next"', result)
        self.assertIn('action="http://example.org/search"', result)
        self.assertNotIn("web.archive.org", result)

    def test_relative_and_absolute_static_assets_use_page_capture(self):
        result = filter_text(
            '<img src="top/logo.gif"><img src="top/main.jpg">'
            '<script src="../scripts/site.js"></script>'
            '<link rel="stylesheet" href="/styles/site.css">'
            '<img src="https://cdn.example.akamaized.net/static/logo.png">'
            '<img src="//cdn.example.net/static/icon.gif">'
            '<a href="next.html">next</a><form action="/search"></form>',
            page_url="http://example.com/",
            capture_time="19990101123456",
        )
        self.assertIn(
            'src="http://web.archive.org/web/19990101123456id_/http://example.com/top/logo.gif"',
            result,
        )
        self.assertIn(
            'src="http://web.archive.org/web/19990101123456id_/http://example.com/top/main.jpg"',
            result,
        )
        self.assertIn(
            'src="http://web.archive.org/web/19990101123456id_/http://example.com/scripts/site.js"',
            result,
        )
        self.assertIn(
            'href="http://web.archive.org/web/19990101123456id_/http://example.com/styles/site.css"',
            result,
        )
        self.assertIn(
            'src="http://web.archive.org/web/19990101123456id_/https://cdn.example.akamaized.net/static/logo.png"',
            result,
        )
        self.assertIn(
            'src="http://web.archive.org/web/19990101123456id_/http://cdn.example.net/static/icon.gif"',
            result,
        )
        self.assertIn('<a href="next.html">next</a>', result)
        self.assertIn('<form action="/search"></form>', result)

    def test_asset_query_and_fragment_are_preserved_and_escaped(self):
        result = filter_text(
            '<img src="../img/logo.gif?size=large&amp;v=2#preview">',
            page_url="http://example.com/pages/home.html",
            capture_time="20000101120000",
        )
        self.assertIn(
            'src="http://web.archive.org/web/20000101120000id_/http://example.com/img/logo.gif?size=large&amp;v=2#preview"',
            result,
        )

    def test_css_document_relative_urls_are_rewritten(self):
        result = filter_text(
            "body { background: url('../img/bg.gif?x=1#top'); "
            "list-style-image: url(../img/icon.gif) }",
            page_url="http://example.com/css/site.css",
            capture_time="20000101120000",
            css_document=True,
            html_document=False,
        )
        self.assertIn(
            "url('http://web.archive.org/web/20000101120000id_/http://example.com/img/bg.gif?x=1#top')",
            result,
        )
        self.assertIn(
            "url(http://web.archive.org/web/20000101120000id_/http://example.com/img/icon.gif)",
            result,
        )

    def test_non_http_asset_schemes_and_fragments_remain_unchanged(self):
        source = (
            '<img src="mailto:logo@example.com"><script src="javascript:go()"></script>'
            '<img src="data:image/gif;base64,AAAA"><img src="#local">'
        )
        self.assertEqual(
            filter_text(source, "http://example.com/", "20000101"),
            source,
        )

    def test_hop_by_hop_and_archive_headers_are_removed(self):
        result = response_headers(
            {
                "Content-Type": "text/html",
                "Content-Length": "10",
                "X-Archive-Orig-ETag": "abc",
                "X-Archive-Warc-Target-URI": "http://example.org/",
            }
        )
        self.assertEqual(result, {"Content-Type": "text/html", "ETag": "abc"})


class ProxyTests(unittest.TestCase):
    def request(
        self,
        memento=None,
        error=None,
        request_url="http://example.com/",
        user_agent=None,
        timeframe="",
        cache=None,
        request_headers=None,
    ):
        client_options = []
        session_user_agents = []
        session_options = []
        client_urls = []

        class FakeSession:
            def __init__(self, user_agent, **options):
                self.headers = {"User-Agent": user_agent}
                session_options.append(options)

        class FakeClient:
            def __init__(self, session):
                session_user_agents.append(session.headers["User-Agent"])

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def get_memento(self, url, **kwargs):
                client_options.append(kwargs)
                client_urls.append(url)
                if error:
                    raise error
                return memento

        handler = object.__new__(ProxyHandler)
        handler.path = request_url
        handler.timeframe = timeframe
        handler.cache = cache

        class Headers:
            def get(self, name, default=None):
                if name == "User-Agent":
                    return user_agent if user_agent else default
                return (request_headers or {}).get(name, default)

        handler.headers = Headers()
        handler.wfile = BytesIO()
        handler.request_version = "HTTP/1.0"
        handler.requestline = f"GET {handler.path} HTTP/1.0"
        handler.command = "GET"
        handler.close_connection = False
        handler._headers_buffer = []
        try:
            with patch("timeprox.WaybackSession", FakeSession), patch(
                "timeprox.ReplayAssetSession", FakeSession
            ), patch("timeprox.WaybackClient", FakeClient):
                handler.do_GET()
            raw = handler.wfile.getvalue()
            header, body = raw.split(b"\r\n\r\n", 1)
            status = int(header.split(b"\r\n", 1)[0].split()[1])
            headers = dict(
                line.decode().split(": ", 1)
                for line in header.split(b"\r\n")[1:]
            )
            response = type("Response", (), {
                "status": status,
                "getheader": lambda self, name: next(
                    (value for key, value in headers.items() if key.lower() == name.lower()), None
                ),
            })()
            response.client_options = client_options[-1] if client_options else None
            response.user_agent = session_user_agents[-1] if session_user_agents else None
            response.session_options = session_options[-1] if session_options else None
            response.target = client_urls[-1] if client_urls else None
            return response, body
        finally:
            handler.wfile.close()

    def test_text_response_is_rewritten_and_diagnostic_headers_are_added(self):
        response, body = self.request(memento=self.make_memento())
        self.assertEqual(response.status, 200)
        self.assertNotIn(b"toolbar", body)
        self.assertEqual(response.getheader("X-timeprox-request-url"), "http://example.com/")
        self.assertEqual(response.getheader("Content-Type"), "text/html; charset=windows-1252")

    def test_wayback_guessed_charset_is_used_for_text_decoding(self):
        original = (
            b'<html><body>\x83\x89<a href="https://web.archive.org/web/20000101/'
            b'http://example.com/">x</a></body></html>'
        )
        rewritten = original.replace(
            b"https://web.archive.org/web/20000101/http://example.com/",
            b"http://example.com/",
        )
        memento = self.make_memento(
            content_type="text/html",
            content=original,
            encoding="windows-1252",
            raw_headers={"X-Archive-Guessed-Charset": "shift_jis"},
        )
        response, body = self.request(memento=memento)
        self.assertEqual(body, rewritten)
        self.assertIn(b"\x83\x89", body)
        self.assertEqual(
            response.getheader("Content-Type"),
            "text/html; charset=shift_jis",
        )

    def test_utf8_html_keeps_charset_and_rewrites_in_utf8(self):
        original = (
            '<html><head>toolbar<!-- End Wayback Rewrite JS Include --></head>'
            '<body>日本語<a href="https://web.archive.org/web/20000101/'
            'http://example.com/">x</a></body></html>'
        ).encode("utf-8")
        memento = self.make_memento(
            content_type="text/html; charset=utf-8",
            content=original,
            encoding="windows-1252",
        )
        response, body = self.request(memento=memento)
        self.assertNotIn(b"toolbar", body)
        self.assertIn("日本語".encode("utf-8"), body)
        self.assertIn(b'href="http://example.com/"', body)
        self.assertEqual(response.getheader("Content-Type"), "text/html; charset=utf-8")

    def test_archived_windows_1252_charset_overrides_replay_guess(self):
        original = (
            b'<html><body>caf\xe9<a href="https://web.archive.org/web/20000101/'
            b'http://example.com/">x</a></body></html>'
        )
        memento = self.make_memento(
            content_type="text/html",
            content=original,
            encoding="utf-8",
            raw_headers={
                "X-Archive-Orig-Content-Type": "text/html; charset=windows-1252",
                "X-Archive-Guessed-Charset": "utf-8",
            },
        )
        response, body = self.request(memento=memento)
        self.assertIn(b"caf\xe9", body)
        self.assertNotIn("café".encode("utf-8"), body)
        self.assertEqual(
            response.getheader("Content-Type"),
            "text/html; charset=windows-1252",
        )

    def test_css_response_rewrites_assets_and_keeps_its_charset(self):
        response, body = self.request(
            memento=self.make_memento(
                "text/css; charset=utf-8",
                b"body{background:url('../images/bg.gif')}",
                "utf-8",
            ),
            request_url="http://example.com/css/site.css",
        )
        self.assertIn(
            b"url('http://web.archive.org/web/19980614id_/http://example.com/images/bg.gif')",
            body,
        )
        self.assertEqual(
            response.getheader("Content-Type"),
            "text/css; charset=utf-8",
        )

    def test_unsupported_guessed_charset_falls_back_to_memento_encoding(self):
        memento = self.make_memento(
            content_type="text/html",
            content=(
                b'<p>caf\xe9<a href="https://web.archive.org/web/20000101/'
                b'http://example.com/">x</a></p>'
            ),
            encoding="windows-1252",
            raw_headers={"X-Archive-Guessed-Charset": "not-a-real-codec"},
        )
        response, body = self.request(memento=memento)
        self.assertIn(b"caf\xe9", body)
        self.assertIn(b'href="http://example.com/"', body)
        self.assertEqual(response.getheader("Content-Type"), "text/html")

    def test_configured_timeframe_uses_nearest_capture_and_forwards_user_agent(self):
        response, _body = self.request(
            memento=self.make_memento(),
            request_url="http://www.yahoo.com/",
            user_agent="RetroBrowser/1.0",
            timeframe="1999",
        )
        self.assertFalse(response.client_options["exact"])
        self.assertEqual(response.client_options["target_window"], timedelta.max)
        self.assertEqual(response.user_agent, "RetroBrowser/1.0")
        self.assertEqual(
            response.target,
            "https://web.archive.org/web/19990614065737id_/http://www.yahoo.com/",
        )

    def test_replay_assets_use_bounded_nearest_capture_and_short_session(self):
        request_url = (
            "http://web.archive.org/web/19990101123456id_/"
            "http://example.com/images/logo.gif"
        )
        response, _body = self.request(
            memento=self.make_memento("image/gif", b"GIF"),
            request_url=request_url,
        )
        self.assertTrue(is_wayback_replay_request(request_url))
        self.assertFalse(response.client_options["exact"])
        self.assertEqual(response.client_options["target_window"], timedelta(days=730))
        self.assertEqual(
            response.session_options,
            {"timeout": 15, "retries": 2, "backoff": 1},
        )

    def test_custom_timeframe_header_overrides_configured_timeframe(self):
        response, _body = self.request(
            memento=self.make_memento(),
            request_url="http://www.yahoo.com/",
            timeframe="2001",
            request_headers={"X-Timeprox-Timeframe": "1999"},
        )
        self.assertEqual(
            response.target,
            "https://web.archive.org/web/19990614065737id_/http://www.yahoo.com/",
        )

    def test_accept_datetime_header_overrides_configured_timeframe(self):
        response, _body = self.request(
            memento=self.make_memento(),
            request_url="http://www.yahoo.com/",
            timeframe="2001",
            request_headers={"Accept-Datetime": "Fri, 31 Dec 1999 23:59:59 GMT"},
        )
        self.assertEqual(
            response.target,
            "https://web.archive.org/web/19991231235959id_/http://www.yahoo.com/",
        )

    def test_effective_timeframe_is_used_for_cache_lookup_and_storage(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = ResponseCache(directory)
            request_headers = {"X-Timeprox-Timeframe": "1999"}
            self.request(
                memento=self.make_memento(),
                request_url="http://www.yahoo.com/",
                cache=cache,
                request_headers=request_headers,
            )
            self.assertIsNotNone(cache.get("http://www.yahoo.com/", "1999"))
            self.assertIsNone(cache.get("http://www.yahoo.com/", "2000"))
            second, _body = self.request(
                memento=self.make_memento(),
                request_url="http://www.yahoo.com/",
                cache=cache,
                request_headers={"X-Timeprox-Timeframe": "2000"},
            )
        self.assertIsNotNone(second.target)
        self.assertIn("/web/20000614065737id_/", second.target)

    def test_invalid_timeframe_header_returns_400(self):
        response, body = self.request(
            request_headers={"X-Timeprox-Timeframe": "not-a-date"}
        )
        self.assertEqual(response.status, 400)
        self.assertIn(b"X-Timeprox-Timeframe", body)
        self.assertIsNone(response.target)

    @staticmethod
    def make_memento(
        content_type="text/html; charset=windows-1252",
        content=None,
        encoding="windows-1252",
        raw_headers=None,
    ):
        return type("FakeMemento", (), {
            "status_code": 200,
            "headers": {"Content-Type": content_type},
            "encoding": encoding,
            "_raw_headers": raw_headers or {},
            "content": content or b"<html><head>toolbar<!-- End Wayback Rewrite JS Include --></head><body>ok</body></html>",
            "memento_url": "https://web.archive.org/web/19980614id_/http://example.com/",
            "__enter__": lambda self: self,
            "__exit__": lambda self, *_args: False,
        })()

    def test_missing_memento_returns_proxy_404(self):
        response, body = self.request(error=NoMementoError())
        self.assertEqual(response.status, 404)
        self.assertIn(b"timeprox: Not Found", body)
        self.assertIn(b"Wayback URL:", body)

    def test_wayback_rate_limit_is_forwarded_as_429(self):
        response, body = self.request(error=RateLimitError(None, 15))
        self.assertEqual(response.status, 429)
        self.assertEqual(response.getheader("Retry-After"), "15")
        self.assertIn(b"timeprox: Wayback rate limit exceeded", body)
        self.assertIn(b"retry after 15 s", body)

    def test_binary_response_is_forwarded_unchanged(self):
        binary = b"\x00\x89GIF\xff"
        response, body = self.request(
            memento=self.make_memento("image/gif", binary)
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(body, binary)

    def test_successful_response_is_cached_and_served_without_wayback_fetch(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = ResponseCache(directory)
            memento = self.make_memento()
            first, first_body = self.request(memento=memento, cache=cache)
            second, second_body = self.request(cache=cache)
        self.assertEqual(first.status, 200)
        self.assertEqual(second.status, 200)
        self.assertEqual(second_body, first_body)
        self.assertEqual(second.getheader("X-timeprox-archive-url"), memento.memento_url)
        self.assertIsNone(second.target)

    def test_cache_stores_raw_and_processed_bodies_in_separate_trees(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = ResponseCache(directory)
            original = (
                b'<html><head>toolbar<!-- End Wayback Rewrite JS Include --></head>'
                b'<a href="https://web.archive.org/web/20000101/'
                b'http://example.com/">x</a></html>'
            )
            memento = self.make_memento(content=original)
            _response, served_body = self.request(memento=memento, cache=cache)

            with cache._database() as connection:
                row = connection.execute("SELECT * FROM responses").fetchone()
            raw_path = Path(directory) / row["raw_relative_path"]
            processed_path = Path(directory) / row["relative_path"]
            self.assertTrue(row["raw_relative_path"].startswith("raw/"))
            self.assertTrue(row["relative_path"].startswith("processed/"))
            self.assertEqual(raw_path.read_bytes(), original)
            self.assertEqual(processed_path.read_bytes(), served_body)
            self.assertIn(b"toolbar", raw_path.read_bytes())
            self.assertNotIn(b"toolbar", processed_path.read_bytes())

    def test_stale_processed_cache_is_regenerated_from_raw_without_wayback(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = ResponseCache(directory)
            original = (
                b'<html><head>toolbar<!-- End Wayback Rewrite JS Include --></head>'
                b'<a href="https://web.archive.org/web/20000101/'
                b'http://example.com/">x</a></html>'
            )
            memento = self.make_memento(content=original)
            self.request(memento=memento, cache=cache)
            with cache._database() as connection:
                connection.execute("UPDATE responses SET body_format_version = 3")
                row = connection.execute("SELECT relative_path FROM responses").fetchone()
            processed_path = Path(directory) / row["relative_path"]
            processed_path.write_bytes(b"stale processed body")

            response, body = self.request(cache=cache)

            self.assertEqual(response.status, 200)
            self.assertIsNone(response.target)
            self.assertNotIn(b"toolbar", body)
            self.assertIn(b'href="http://example.com/"', body)
            self.assertNotEqual(body, b"stale processed body")
            with cache._database() as connection:
                self.assertEqual(
                    connection.execute(
                        "SELECT body_format_version FROM responses"
                    ).fetchone()[0],
                    5,
                )

    def test_rate_limit_is_not_cached(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = ResponseCache(directory)
            self.request(error=RateLimitError(None, 15), cache=cache)
            self.assertIsNone(cache.get("http://example.com/", ""))

    def test_upstream_failure_returns_proxy_502(self):
        response, body = self.request(error=RuntimeError("offline"))
        self.assertEqual(response.status, 502)
        self.assertIn(b"timeprox: Bad Gateway", body)
        self.assertIn(b"offline", body)


if __name__ == "__main__":
    unittest.main()
