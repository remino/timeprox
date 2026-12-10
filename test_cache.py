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

    def test_trailing_and_explicit_index_paths_are_hashed_separately(self):
        trailing = cache_location("http://example.com/dir/", TIMESTAMP)
        explicit = cache_location("http://example.com/dir/index.html", TIMESTAMP)
        self.assertIn(f"{TIMESTAMP}/hash/", trailing)
        self.assertIn(f"{TIMESTAMP}/hash/", explicit)
        self.assertTrue(trailing.endswith("/index.html"))
        self.assertNotEqual(trailing, explicit)

    def test_case_variants_are_hashed_up_front(self):
        readable = cache_location("http://example.com/file.html", TIMESTAMP)
        uppercase = cache_location("http://example.com/FILE.html", TIMESTAMP)
        self.assertNotIn("/hash/", readable)
        self.assertIn("/hash/", uppercase)

    def test_long_utf8_path_uses_hash(self):
        url = "http://example.com/" + ("a" * 128) + ".html"
        result = cache_location(url, TIMESTAMP)
        self.assertIn(f"{TIMESTAMP}/hash/", result)

    def test_hash_includes_timestamp_scheme_host_and_port(self):
        baseline = cache_location("http://example.com/file.html?q=x", TIMESTAMP)
        variants = (
            cache_location("https://example.com/file.html?q=x", TIMESTAMP),
            cache_location("http://example.com:8080/file.html?q=x", TIMESTAMP),
            cache_location("http://other.example/file.html?q=x", TIMESTAMP),
            cache_location("http://example.com/file.html?q=x", "20000102"),
        )
        self.assertEqual(len(set((baseline, *variants))), 5)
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
