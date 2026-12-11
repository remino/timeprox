import tempfile
import unittest
from pathlib import Path

from cache import ResponseCache, cache_location, default_cache_dir, resolve_cache_dir


TIMESTAMP = "20000101123456"


class CacheLocationTests(unittest.TestCase):
    def test_readable_path_and_default_port(self):
        self.assertEqual(
            cache_location("https://Example.COM:443/news.html", TIMESTAMP),
            f"{TIMESTAMP}/https/example.com/news.html",
        )

    def test_non_default_port_uses_underscore(self):
        self.assertEqual(
            cache_location("http://example.com:8080/news.html", TIMESTAMP),
            f"{TIMESTAMP}/http/example.com_8080/news.html",
        )

    def test_query_uses_hash_and_query_variants_are_distinct(self):
        first = cache_location("http://example.com/file.html?a=1", TIMESTAMP)
        second = cache_location("http://example.com/file.html?a=2", TIMESTAMP)
        self.assertIn(f"{TIMESTAMP}/hash/", first)
        self.assertTrue(first.endswith("/file.html"))
        self.assertNotEqual(first, second)

    def test_trailing_and_explicit_index_paths_have_same_readable_candidate(self):
        trailing = cache_location("http://example.com/dir/", TIMESTAMP)
        explicit = cache_location("http://example.com/dir/index.html", TIMESTAMP)
        self.assertNotIn("/hash/", trailing)
        self.assertTrue(trailing.endswith("/index.html"))
        self.assertEqual(trailing, explicit)

    def test_case_variants_are_hashed_up_front(self):
        readable = cache_location("http://example.com/file.html", TIMESTAMP)
        uppercase = cache_location("http://example.com/FILE.html", TIMESTAMP)
        self.assertNotIn("/hash/", readable)
        self.assertIn("/hash/", uppercase)

    def test_long_utf8_path_uses_hash(self):
        at_limit = "http://example.com/" + ("a" * 96)
        over_limit = "http://example.com/" + ("a" * 97)
        self.assertNotIn("/hash/", cache_location(at_limit, TIMESTAMP))
        self.assertIn(f"{TIMESTAMP}/hash/", cache_location(over_limit, TIMESTAMP))

    def test_hash_includes_timestamp_scheme_host_and_port(self):
        baseline = cache_location("http://example.com/file.html?q=x", TIMESTAMP)
        variants = (
            cache_location("https://example.com/file.html?q=x", TIMESTAMP),
            cache_location("http://example.com:8080/file.html?q=x", TIMESTAMP),
            cache_location("http://other.example/file.html?q=x", TIMESTAMP),
            cache_location("http://example.com/file.html?q=x", "20000102"),
            cache_location("http://example.com/other.html?q=x", TIMESTAMP),
        )
        self.assertEqual(len(set((baseline, *variants))), 6)
        digest = baseline.split("/")[4]
        self.assertRegex(digest, r"^[0-9a-f]{64}$")

    def test_xdg_and_environment_cache_directory(self):
        self.assertEqual(
            default_cache_dir({"XDG_CACHE_HOME": "/tmp/cache"}),
            Path("/tmp/cache/timeprox"),
        )
        self.assertEqual(
            resolve_cache_dir(None, {"XDG_CACHE_HOME": "/tmp/cache"}),
            Path("/tmp/cache/timeprox"),
        )
        self.assertEqual(
            resolve_cache_dir(
                None,
                {"TIMEPROX_CACHE_DIR": "/tmp/override", "XDG_CACHE_HOME": "/tmp/cache"},
            ),
            Path("/tmp/override"),
        )
        self.assertEqual(
            resolve_cache_dir("/tmp/cli", {"TIMEPROX_CACHE_DIR": "/tmp/env"}),
            Path("/tmp/cli"),
        )


class ResponseCacheTests(unittest.TestCase):
    def _stored_paths(self, cache):
        with cache._database() as connection:
            return {
                row["request_url"]: row["relative_path"]
                for row in connection.execute(
                    "SELECT request_url, relative_path FROM responses"
                )
            }

    def test_first_index_form_keeps_readable_path_and_second_uses_hash(self):
        for first_url, second_url in (
            ("http://www.yahoo.com/", "http://www.yahoo.com/index.html"),
            ("http://example.com/dir/index.html", "http://example.com/dir/"),
        ):
            with self.subTest(first_url=first_url), tempfile.TemporaryDirectory() as directory:
                cache = ResponseCache(directory)
                cache.put(first_url, "", TIMESTAMP, 200, {}, b"first", "archive")
                cache.put(second_url, "", TIMESTAMP, 200, {}, b"second", "archive")
                paths = self._stored_paths(cache)
                first_path = paths[first_url]
                second_path = paths[second_url]
                self.assertNotIn("/hash/", first_path)
                self.assertIn("/hash/", second_path)
                self.assertEqual(cache.get(first_url, "").body, b"first")
                self.assertEqual(cache.get(second_url, "").body, b"second")

    def test_cache_lookup_normalizes_host_case_and_default_port(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = ResponseCache(directory)
            cache.put(
                "http://Example.COM:80/file.html",
                "",
                TIMESTAMP,
                200,
                {},
                b"saved page",
                "archive",
            )
            self.assertEqual(
                cache.get("http://example.com/file.html", "").body,
                b"saved page",
            )

    def test_round_trip_response_and_separate_requested_timestamps(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = ResponseCache(directory)
            cache.put(
                "http://example.com/",
                "1999",
                TIMESTAMP,
                200,
                {"Content-Type": "text/html"},
                b"saved page",
                f"https://web.archive.org/web/{TIMESTAMP}id_/http://example.com/",
            )

            entry = cache.get("http://example.com/", "1999")
            self.assertEqual(entry.body, b"saved page")
            self.assertEqual(entry.status, 200)
            self.assertEqual(entry.capture_timestamp, TIMESTAMP)
            self.assertEqual(entry.headers, {"Content-Type": "text/html"})
            self.assertIsNone(cache.get("http://example.com/", "2000"))

    def test_requested_timestamps_can_share_one_capture_body_path(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = ResponseCache(directory)
            for requested_timestamp in ("1999", "2000"):
                cache.put(
                    "http://example.com/file.html",
                    requested_timestamp,
                    TIMESTAMP,
                    200,
                    {},
                    b"same captured page",
                    "archive",
                )
            self.assertEqual(
                cache.get("http://example.com/file.html", "1999").body,
                b"same captured page",
            )
            self.assertEqual(
                cache.get("http://example.com/file.html", "2000").body,
                b"same captured page",
            )

    def test_missing_body_removes_stale_lookup(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = ResponseCache(directory)
            cache.put("http://example.com/file.html", "", TIMESTAMP, 200, {}, b"x", "archive")
            body_path = Path(directory) / cache_location(
                "http://example.com/file.html", TIMESTAMP
            )
            body_path.unlink()
            self.assertIsNone(cache.get("http://example.com/file.html", ""))


if __name__ == "__main__":
    unittest.main()
