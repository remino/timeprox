import json
import tempfile
import unittest
from pathlib import Path
import sqlite3

from cache import ResponseCache, cache_location, default_cache_dir, resolve_cache_dir


CAPTURE_TIMESTAMP = "20000101123456"


class CacheLocationTests(unittest.TestCase):
    def test_readable_path_and_default_port(self):
        self.assertEqual(
            cache_location("https://Example.COM:443/news.html", CAPTURE_TIMESTAMP),
            f"{CAPTURE_TIMESTAMP}/https/example.com/news.html",
        )

    def test_non_default_port_uses_underscore(self):
        self.assertEqual(
            cache_location("http://example.com:8080/news.html", CAPTURE_TIMESTAMP),
            f"{CAPTURE_TIMESTAMP}/http/example.com_8080/news.html",
        )

    def test_query_uses_hash_and_query_variants_are_distinct(self):
        first = cache_location("http://example.com/file.html?a=1", CAPTURE_TIMESTAMP)
        second = cache_location("http://example.com/file.html?a=2", CAPTURE_TIMESTAMP)
        self.assertIn(f"{CAPTURE_TIMESTAMP}/hash/", first)
        self.assertTrue(first.endswith("/file.html"))
        self.assertNotEqual(first, second)

    def test_trailing_and_explicit_index_paths_have_same_readable_candidate(self):
        trailing = cache_location("http://example.com/dir/", CAPTURE_TIMESTAMP)
        explicit = cache_location("http://example.com/dir/index.html", CAPTURE_TIMESTAMP)
        self.assertNotIn("/hash/", trailing)
        self.assertTrue(trailing.endswith("/index.html"))
        self.assertEqual(trailing, explicit)

    def test_case_variants_are_hashed_up_front(self):
        readable = cache_location("http://example.com/file.html", CAPTURE_TIMESTAMP)
        uppercase = cache_location("http://example.com/FILE.html", CAPTURE_TIMESTAMP)
        self.assertNotIn("/hash/", readable)
        self.assertIn("/hash/", uppercase)

    def test_long_utf8_path_uses_hash(self):
        at_limit = "http://example.com/" + ("a" * 96)
        over_limit = "http://example.com/" + ("a" * 97)
        self.assertNotIn("/hash/", cache_location(at_limit, CAPTURE_TIMESTAMP))
        self.assertIn(f"{CAPTURE_TIMESTAMP}/hash/", cache_location(over_limit, CAPTURE_TIMESTAMP))

    def test_hash_includes_capture_timestamp_scheme_host_and_port(self):
        baseline = cache_location("http://example.com/file.html?q=x", CAPTURE_TIMESTAMP)
        variants = (
            cache_location("https://example.com/file.html?q=x", CAPTURE_TIMESTAMP),
            cache_location("http://example.com:8080/file.html?q=x", CAPTURE_TIMESTAMP),
            cache_location("http://other.example/file.html?q=x", CAPTURE_TIMESTAMP),
            cache_location("http://example.com/file.html?q=x", "20000102"),
            cache_location("http://example.com/other.html?q=x", CAPTURE_TIMESTAMP),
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

    def _stored_raw_paths(self, cache):
        with cache._database() as connection:
            return {
                row["request_url"]: row["raw_relative_path"]
                for row in connection.execute(
                    "SELECT request_url, raw_relative_path FROM responses"
                )
            }

    def test_first_index_form_keeps_readable_path_and_second_uses_hash(self):
        for first_url, second_url in (
            ("http://www.yahoo.com/", "http://www.yahoo.com/index.html"),
            ("http://example.com/dir/index.html", "http://example.com/dir/"),
        ):
            with self.subTest(first_url=first_url), tempfile.TemporaryDirectory() as directory:
                cache = ResponseCache(directory)
                cache.put(first_url, "", CAPTURE_TIMESTAMP, 200, {}, b"first", "archive")
                cache.put(second_url, "", CAPTURE_TIMESTAMP, 200, {}, b"second", "archive")
                paths = self._stored_paths(cache)
                first_path = paths[first_url]
                second_path = paths[second_url]
                raw_paths = self._stored_raw_paths(cache)
                self.assertNotIn("/hash/", first_path)
                self.assertIn("/hash/", second_path)
                self.assertTrue(raw_paths[first_url].startswith("raw/"))
                self.assertTrue(raw_paths[second_url].startswith("raw/"))
                self.assertNotIn("/hash/", raw_paths[first_url])
                self.assertIn("/hash/", raw_paths[second_url])
                self.assertEqual(
                    first_path.removeprefix("processed/"),
                    raw_paths[first_url].removeprefix("raw/"),
                )
                self.assertEqual(
                    second_path.removeprefix("processed/"),
                    raw_paths[second_url].removeprefix("raw/"),
                )
                self.assertEqual(cache.get(first_url, "").body, b"first")
                self.assertEqual(cache.get(second_url, "").body, b"second")

    def test_cache_lookup_normalizes_host_case_and_default_port(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = ResponseCache(directory)
            cache.put(
                "http://Example.COM:80/file.html",
                "",
                CAPTURE_TIMESTAMP,
                200,
                {},
                b"saved page",
                "archive",
            )
            self.assertEqual(
                cache.get("http://example.com/file.html", "").body,
                b"saved page",
            )

    def test_round_trip_response_and_separate_requested_timeframes(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = ResponseCache(directory)
            cache.put(
                "http://example.com/",
                "1999",
                CAPTURE_TIMESTAMP,
                200,
                {"Content-Type": "text/html"},
                b"saved page",
                f"https://web.archive.org/web/{CAPTURE_TIMESTAMP}id_/http://example.com/",
                raw_body=b"raw Wayback body",
                source_headers={"encoding": "utf-8"},
            )

            entry = cache.get("http://example.com/", "1999")
            self.assertEqual(entry.body, b"saved page")
            self.assertEqual(entry.status, 200)
            self.assertEqual(entry.capture_timestamp, CAPTURE_TIMESTAMP)
            self.assertEqual(entry.headers, {"Content-Type": "text/html"})
            self.assertIsNone(cache.get("http://example.com/", "2000"))
            with cache._database() as connection:
                row = connection.execute("SELECT * FROM responses").fetchone()
            raw_path = Path(directory) / row["raw_relative_path"]
            processed_path = Path(directory) / row["relative_path"]
            self.assertTrue(str(raw_path).startswith(directory + "/raw/"))
            self.assertTrue(str(processed_path).startswith(directory + "/processed/"))
            self.assertEqual(raw_path.read_bytes(), b"raw Wayback body")
            self.assertEqual(processed_path.read_bytes(), b"saved page")
            self.assertEqual(json.loads(row["source_headers"]), {"encoding": "utf-8"})

    def test_requested_timeframes_can_share_one_capture_body_path(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = ResponseCache(directory)
            for requested_timeframe in ("1999", "2000"):
                cache.put(
                    "http://example.com/file.html",
                    requested_timeframe,
                    CAPTURE_TIMESTAMP,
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
            cache.put(
                "http://example.com/file.html",
                "",
                CAPTURE_TIMESTAMP,
                200,
                {},
                b"x",
                "archive",
            )
            with cache._database() as connection:
                relative_path = connection.execute(
                    "SELECT relative_path FROM responses"
                ).fetchone()["relative_path"]
            (Path(directory) / relative_path).unlink()
            self.assertIsNone(cache.get("http://example.com/file.html", ""))

    def test_old_request_timestamp_column_is_renamed_without_losing_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "timeprox.sqlite3"
            connection = sqlite3.connect(database)
            connection.execute(
                """CREATE TABLE responses (
                       request_url TEXT NOT NULL,
                       requested_timestamp TEXT NOT NULL,
                       capture_timestamp TEXT NOT NULL,
                       relative_path TEXT NOT NULL,
                       status INTEGER NOT NULL,
                       headers TEXT NOT NULL,
                       archive_url TEXT NOT NULL,
                       PRIMARY KEY (request_url, requested_timestamp)
                   )"""
            )
            relative_path = cache_location(
                "http://example.com/file.html", CAPTURE_TIMESTAMP
            )
            connection.execute(
                """INSERT INTO responses VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    "http://example.com/file.html",
                    "1999",
                    CAPTURE_TIMESTAMP,
                    relative_path,
                    200,
                    "{}",
                    "archive",
                ),
            )
            connection.commit()
            connection.close()
            body_path = Path(directory) / relative_path
            body_path.parent.mkdir(parents=True)
            body_path.write_bytes(b"cached")

            cache = ResponseCache(directory)
            self.assertEqual(
                cache.get("http://example.com/file.html", "1999").body,
                b"cached",
            )
            with cache._database() as migrated:
                columns = {row["name"] for row in migrated.execute("PRAGMA table_info(responses)")}
            self.assertIn("requested_timeframe", columns)
            self.assertNotIn("requested_timestamp", columns)

    def test_old_text_entries_are_reprocessed_from_raw_and_binary_entries_remain(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = ResponseCache(directory)
            source_headers = {
                "headers": {"Content-Type": "text/html; charset=utf-8"},
                "raw_headers": {},
                "encoding": "utf-8",
            }
            cache.put(
                "http://example.com/page.html",
                "1999",
                CAPTURE_TIMESTAMP,
                200,
                {"Content-Type": "text/html"},
                b"processed page",
                "archive",
                raw_body=b"raw page",
                source_headers=source_headers,
            )
            cache.put(
                "http://example.com/image.gif",
                "1999",
                CAPTURE_TIMESTAMP,
                200,
                {"Content-Type": "image/gif"},
                b"binary image",
                "archive",
            )
            cache.put(
                "http://example.com/site.css",
                "1999",
                CAPTURE_TIMESTAMP,
                200,
                {"Content-Type": "text/css"},
                b"body{background:url(old.css)}",
                "archive",
                raw_body=b"body{background:url(raw.css)}",
                source_headers={
                    "headers": {"Content-Type": "text/css; charset=utf-8"},
                    "raw_headers": {},
                    "encoding": "utf-8",
                },
            )
            with cache._database() as connection:
                connection.execute("UPDATE responses SET body_format_version = 2")

            stale = cache.get("http://example.com/page.html", "1999")
            self.assertTrue(stale.needs_processing)
            self.assertEqual(stale.body, b"raw page")
            stale_css = cache.get("http://example.com/site.css", "1999")
            self.assertTrue(stale_css.needs_processing)
            self.assertEqual(stale_css.body, b"body{background:url(raw.css)}")
            self.assertEqual(
                cache.get("http://example.com/image.gif", "1999").body,
                b"binary image",
            )
            cache.update_processed(
                "http://example.com/page.html",
                "1999",
                {"Content-Type": "text/html; charset=utf-8"},
                b"regenerated page",
            )
            self.assertEqual(
                cache.get("http://example.com/page.html", "1999").body,
                b"regenerated page",
            )

    def test_legacy_text_entry_without_raw_is_retained_as_a_cache_miss(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = ResponseCache(directory)
            cache.put(
                "http://example.com/page.html",
                "1999",
                CAPTURE_TIMESTAMP,
                200,
                {"Content-Type": "text/html"},
                b"old processed body",
                "archive",
            )
            with cache._database() as connection:
                connection.execute(
                    "UPDATE responses SET body_format_version = 3, "
                    "raw_relative_path = NULL, source_headers = NULL"
                )
                legacy_path = connection.execute(
                    "SELECT relative_path FROM responses"
                ).fetchone()["relative_path"]

            self.assertIsNone(cache.get("http://example.com/page.html", "1999"))
            self.assertEqual(
                (Path(directory) / legacy_path).read_bytes(), b"old processed body"
            )
            with cache._database() as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM responses").fetchone()[0], 1)

    def test_legacy_binary_entry_is_migrated_locally_to_both_trees(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = ResponseCache(directory)
            cache.put(
                "http://example.com/image.gif",
                "1999",
                CAPTURE_TIMESTAMP,
                200,
                {"Content-Type": "image/gif"},
                b"binary image",
                "archive",
            )
            with cache._database() as connection:
                connection.execute(
                    "UPDATE responses SET body_format_version = 3, "
                    "raw_relative_path = NULL"
                )

            entry = cache.get("http://example.com/image.gif", "1999")
            self.assertEqual(entry.body, b"binary image")
            with cache._database() as connection:
                row = connection.execute("SELECT * FROM responses").fetchone()
            self.assertTrue(row["raw_relative_path"].startswith("raw/"))
            self.assertTrue(row["relative_path"].startswith("processed/"))
            self.assertEqual(
                (Path(directory) / row["raw_relative_path"]).read_bytes(),
                b"binary image",
            )


if __name__ == "__main__":
    unittest.main()
