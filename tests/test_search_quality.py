import sqlite3
import unittest

from app.main import extract_page, search_row_score


class SearchQualityTests(unittest.TestCase):
    def test_extract_page_removes_language_navigation(self):
        html = (
            "<html><head><title>日本の案内</title></head><body><main>"
            "<p>日本語の本文です。</p>"
            "<div id='p-lang'>English Deutsch Հայերեն</div>"
            "<div class='mw-portlet-lang'>Italiano Indonesian</div>"
            "<div class='language-selector'>Other languages</div>"
            "</main></body></html>"
        )
        _, _, content = extract_page(html)
        self.assertIn("日本語の本文です。", content)
        self.assertNotIn("English", content)
        self.assertNotIn("Deutsch", content)
        self.assertNotIn("Indonesian", content)
        self.assertNotIn("Other languages", content)

    def test_japanese_query_penalizes_non_japanese_page(self):
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        values = (
            "日本",
            "日本",
            "日本 English Deutsch Հայերեն Italiano",
            "2026-11-29T00:00:00+00:00",
            -0.01,
        )
        foreign_row = connection.execute(
            "SELECT ? AS title, ? AS description, ? AS content, ? AS fetched_at, ? AS rank",
            values,
        ).fetchone()
        japanese_row = connection.execute(
            "SELECT ? AS title, ? AS description, ? AS content, ? AS fetched_at, ? AS rank",
            ("日本", "日本", "日本語について説明します。", *values[3:]),
        ).fetchone()
        foreign_score = search_row_score(foreign_row, ["日本"], "日本")
        japanese_score = search_row_score(japanese_row, ["日本"], "日本")
        self.assertGreater(japanese_score, foreign_score)
        connection.close()


if __name__ == "__main__":
    unittest.main()
