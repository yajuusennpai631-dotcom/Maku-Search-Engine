import asyncio
import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException

from app import main


class MakuSearchCoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = Path(self.temp_dir.name) / "test.db"
        self.original_database_path = main.database_path
        main.database_path = lambda: self.database
        main.initialize_database()

    def tearDown(self):
        main.database_path = self.original_database_path
        self.temp_dir.cleanup()

    def test_normalize_url_removes_fragment_and_normalizes_host(self):
        self.assertEqual(
            main.normalize_url("HTTPS://Example.COM/path#section"),
            "https://example.com/path",
        )

    def test_normalize_url_rejects_non_http_scheme(self):
        with self.assertRaises(HTTPException):
            main.normalize_url("file:///etc/passwd")

    def test_normalize_url_rejects_invalid_port(self):
        with self.assertRaises(HTTPException):
            main.normalize_url("https://example.com:invalid/")

    def test_extract_page_reads_title_description_and_body(self):
        title, description, content = main.extract_page(
            '<html><head><title>検索テスト</title>'
            '<meta name="description" content="説明文"></head>'
            '<body><main>日本語の本文です。</main></body></html>'
        )
        self.assertEqual(title, "検索テスト")
        self.assertEqual(description, "説明文")
        self.assertIn("日本語の本文です。", content)

    def test_saved_page_can_be_found_by_japanese_substring(self):
        main.save_page(
            "https://example.com/",
            "検索テスト",
            "説明文",
            "これは日本語の検索対象コンテンツです。",
        )
        response = asyncio.run(main.search(q="検索対象", limit=10))
        self.assertEqual(response["meta"]["result_count"], 1)
        self.assertEqual(response["results"][0]["url"], "https://example.com/")

    def test_short_query_uses_like_fallback(self):
        main.save_page(
            "https://example.com/",
            "検索テスト",
            "説明文",
            "日本語の本文です。",
        )
        response = asyncio.run(main.search(q="日", limit=10))
        self.assertEqual(response["meta"]["result_count"], 1)


if __name__ == "__main__":
    unittest.main()
