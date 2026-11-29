import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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

    def test_crawler_queue_deduplicates_normalized_urls(self):
        with main.connect_db() as db:
            self.assertTrue(main.crawler.enqueue_url(db, "https://Example.com/a#top"))
            self.assertFalse(main.crawler.enqueue_url(db, "https://example.com/a"))
            count = db.execute("SELECT COUNT(*) FROM crawl_queue").fetchone()[0]
        self.assertEqual(count, 1)

    def test_crawler_claim_respects_domain_single_flight(self):
        with main.connect_db() as db:
            main.crawler.enqueue_url(db, "https://example.com/a", priority=80)
            main.crawler.enqueue_url(db, "https://example.com/b", priority=70)
            db.commit()
            first = main.crawler.claim_next_url(db)
            second = main.crawler.claim_next_url(db)
        self.assertIsNotNone(first)
        self.assertIsNone(second)

    def test_robots_rules_are_respected(self):
        robots = "User-agent: MakuSearchBot\nDisallow: /private\nAllow: /private/public"
        self.assertFalse(main.crawler.robots_allows(
            robots, "https://example.com/private/data", "MakuSearchBot"
        ))
        self.assertTrue(main.crawler.robots_allows(
            robots, "https://example.com/private/public/page", "MakuSearchBot"
        ))

    def test_sitemap_parser_reads_namespaced_urlset(self):
        xml = '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://example.com/a</loc></url></urlset>'
        urls, nested = main.crawler.parse_sitemap(xml)
        self.assertEqual(urls, ["https://example.com/a"])
        self.assertEqual(nested, [])

    def test_sitemap_parser_reads_sitemap_index(self):
        xml = '<sitemapindex><sitemap><loc>https://example.com/map-1.xml</loc></sitemap></sitemapindex>'
        urls, nested = main.crawler.parse_sitemap(xml)
        self.assertEqual(urls, [])
        self.assertEqual(nested, ["https://example.com/map-1.xml"])

    def test_rss_parser_reads_item_links(self):
        xml = '<rss><channel><item><link>https://example.com/post</link></item></channel></rss>'
        self.assertEqual(
            main.crawler.parse_feed(xml, "https://example.com/feed.xml"),
            ["https://example.com/post"],
        )

    def test_atom_parser_reads_entry_links(self):
        xml = '<feed xmlns="http://www.w3.org/2005/Atom"><entry><link href="/post"/></entry></feed>'
        self.assertEqual(
            main.crawler.parse_feed(xml, "https://example.com/feed.xml"),
            ["https://example.com/post"],
        )

    def test_html_parser_finds_links_and_feed_alternates(self):
        html = '<a href="/article">記事</a><link rel="alternate" type="application/rss+xml" href="/feed.xml">'
        pages, feeds = main.crawler.parse_html_discovery(html, "https://example.com/")
        self.assertEqual(pages, ["https://example.com/article"])
        self.assertEqual(feeds, ["https://example.com/feed.xml"])

    def test_robots_parser_finds_sitemap_directive(self):
        robots = "User-agent: *\nSitemap: /sitemap.xml"
        self.assertEqual(
            main.crawler.sitemap_urls_from_robots(robots, "https://example.com/"),
            ["https://example.com/sitemap.xml"],
        )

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

    def test_extract_page_removes_navigation_and_scripts(self):
        title, description, content = main.extract_page(
            '<html><head><meta property="og:title" content="OGタイトル">'
            '<meta property="og:description" content="OG説明">'
            '<script>secret_script_text</script></head><body>'
            '<nav>navigation_text</nav><main>本文テキスト</main>'
            '<footer>footer_text</footer></body></html>'
        )
        self.assertEqual(title, "OGタイトル")
        self.assertEqual(description, "OG説明")
        self.assertIn("本文テキスト", content)
        self.assertNotIn("secret_script_text", content)
        self.assertNotIn("navigation_text", content)
        self.assertNotIn("footer_text", content)

    def test_crawler_run_commits_robots_updates_before_saving_page(self):
        with main.connect_db() as db:
            main.crawler.enqueue_url(db, "https://example.com/article")

        original_fetch = main.crawler.fetch_resource

        async def fake_fetch_resource(
            client,
            start_url,
            accept,
            db=None,
            respect_robots=False,
            request_headers=None,
            response_metadata=None,
        ):
            db.execute(
                "UPDATE domains SET crawl_delay=6 WHERE domain='example.com'"
            )
            return (
                start_url,
                200,
                "text/html",
                "<html><head><title>巡回テスト</title></head>"
                "<body><main>巡回で取得した本文です。</main></body></html>",
            )

        main.crawler.fetch_resource = fake_fetch_resource
        try:
            result = asyncio.run(
                main.run_crawler(main.CrawlerRunRequest(batch_size=1))
            )
        finally:
            main.crawler.fetch_resource = original_fetch

        self.assertEqual(result["processed"], 1)
        self.assertEqual(result["results"][0]["status"], "indexed")
        with main.connect_db() as db:
            count = db.execute("SELECT COUNT(*) FROM pages").fetchone()[0]
        self.assertEqual(count, 1)

    def test_terminal_crawler_states_clear_processing_lease(self):
        with main.connect_db() as db:
            main.crawler.enqueue_url(db, "https://example.com/private")
            db.commit()
            item = main.crawler.claim_next_url(db)
            main.crawler.set_url_state(
                db, item["id"], "blocked", "Disallowed by robots.txt"
            )
            row = db.execute(
                "SELECT status, locked_until FROM crawl_queue WHERE id=?",
                (item["id"],),
            ).fetchone()
        self.assertEqual(row["status"], "blocked")
        self.assertIsNone(row["locked_until"])

    def test_canonical_url_merges_duplicate_pages(self):
        first = main.save_page(
            "https://example.com/article?ref=one",
            "記事", "説明", "本文その一",
            canonical_url="https://example.com/article",
            etag='"v1"',
            last_modified="Wed, 21 Oct 2015 07:28:00 GMT",
        )
        second = main.save_page(
            "https://example.com/article?ref=two",
            "記事更新", "説明更新", "本文その二",
            canonical_url="https://example.com/article",
            etag='"v2"',
            last_modified="Thu, 22 Oct 2015 07:28:00 GMT",
        )
        with main.connect_db() as db:
            rows = db.execute("SELECT id, url, canonical_url, title, etag, last_modified FROM pages").fetchall()
            fts_count = db.execute("SELECT COUNT(*) FROM pages_fts").fetchone()[0]
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["canonical_url"], "https://example.com/article")
        self.assertEqual(rows[0]["title"], "記事更新")
        self.assertEqual(rows[0]["etag"], '"v2"')
        self.assertEqual(rows[0]["last_modified"], "Thu, 22 Oct 2015 07:28:00 GMT")
        self.assertEqual(fts_count, 1)

    def test_canonical_url_rejects_cross_domain(self):
        canonical = main.extract_canonical_url(
            '<link rel="canonical" href="https://other.example/article">',
            "https://example.com/article",
        )
        self.assertIsNone(canonical)

    def test_page_metadata_columns_are_migrated(self):
        with main.connect_db() as db:
            columns = {
                row["name"] for row in db.execute("PRAGMA table_info(pages)").fetchall()
            }
        self.assertTrue(
            {"canonical_url", "etag", "last_modified", "last_checked_at"} <= columns
        )

    def test_saved_page_can_be_found_by_japanese_substring(self):
        main.save_page(
            "https://example.com/",
            "検索テスト",
            "説明文",
            "これは日本語の検索対象コンテンツです。",
        )
        response = asyncio.run(main.search(q="検索対象", limit=10, mode="internal"))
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

    def test_search_falls_back_to_partial_japanese_ngrams(self):
        main.save_page(
            "https://example.com/weather",
            "広島の天気予報",
            "今日の天気",
            "広島市の天気予報を掲載しています。",
        )
        response = asyncio.run(main.search(q="天気予報情報", limit=10, mode="internal"))
        self.assertEqual(response["meta"]["search_mode"], "partial")
        self.assertEqual(response["meta"]["result_count"], 1)

    def test_search_snippet_contains_matching_context(self):
        main.save_page(
            "https://example.com/article",
            "長い記事",
            "記事の説明",
            ("冒頭の関係ない文章です。" * 30) + "ここに重要な検索対象の説明があります。" + ("末尾の文章です。" * 30),
        )
        response = asyncio.run(main.search(q="検索対象", limit=10, mode="internal"))
        self.assertEqual(response["meta"]["result_count"], 1)
        self.assertIn("検索対象", response["results"][0]["snippet"])
        self.assertLess(len(response["results"][0]["snippet"]), 260)

    def test_search_prefers_query_in_title(self):
        main.save_page(
            "https://example.com/body",
            "一般的な記事",
            "説明",
            "検索品質という言葉が本文にあります。",
        )
        main.save_page(
            "https://example.com/title",
            "検索品質の解説",
            "説明",
            "検索機能について説明します。",
        )
        response = asyncio.run(main.search(q="検索品質", limit=10))
        self.assertEqual(response["results"][0]["url"], "https://example.com/title")

    def test_meta_search_parser_filters_invalid_and_duplicate_urls(self):
        payload = {
            "results": [
                {"title": "有効な結果", "url": "https://example.com/a", "content": "説明"},
                {"title": "重複", "url": "https://example.com/a", "content": "重複"},
                {"title": "危険なURL", "url": "javascript:alert(1)", "content": "除外"},
            ]
        }
        results = main.meta_search.parse_results(payload, 10)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["source"], "meta")
        self.assertEqual(results[0]["url"], "https://example.com/a")


    def test_meta_search_demotes_multilingual_navigation_snippets(self):
        payload = {
            "results": [
                {
                    "title": "Википедия",
                    "url": "https://be.wikipedia.org/wiki/Галоўная_старонка",
                    "content": (
                        "English Español Français Русский العربية עברית 日本語 中文 "
                        "한국어 Português Nederlands Polski Svenska Tiếng Việt "
                    ) * 3,
                },
                {
                    "title": "NHK 日本放送協会",
                    "url": "https://www.nhk.or.jp/",
                    "content": "NHKの公式サイトです。日本のニュースや番組情報を掲載しています。",
                },
            ]
        }
        results = main.meta_search.parse_results(payload, 10)
        self.assertEqual(results[0]["url"], "https://www.nhk.or.jp/")
        self.assertLess(
            next(item for item in results if "wikipedia.org" in item["url"])["score"],
            next(item for item in results if "nhk.or.jp" in item["url"])["score"],
        )

    def test_meta_search_parser_rejects_invalid_payload(self):
        with self.assertRaises(main.meta_search.MetaSearchError):
            main.meta_search.parse_results({"unexpected": []}, 10)

    def test_hybrid_search_deduplicates_and_interleaves_sources(self):
        internal = [
            {"url": "https://example.com/a", "source": "internal", "sources": ["internal"]},
            {"url": "https://example.com/b", "source": "internal", "sources": ["internal"]},
        ]
        external = [
            {"url": "https://example.com/a", "source": "meta", "sources": ["meta"]},
            {"url": "https://example.com/c", "source": "meta", "sources": ["meta"]},
        ]
        results = main.merge_search_results(internal, external, 10)
        self.assertEqual([item["url"] for item in results], [
            "https://example.com/a", "https://example.com/b", "https://example.com/c"
        ])
        self.assertEqual(results[0]["source"], "hybrid")
        self.assertEqual(results[0]["sources"], ["internal", "meta"])

    def test_internal_search_remains_default_and_works_without_searxng(self):
        main.save_page(
            "https://example.com/",
            "検索テスト",
            "説明文",
            "日本語の検索対象コンテンツです。",
        )
        response = asyncio.run(main.search(q="検索対象", limit=10, mode="internal"))
        self.assertEqual(response["meta"]["mode"], "internal")
        self.assertEqual(response["meta"]["result_count"], 1)

    def test_meta_search_parser_rejects_private_ip_urls(self):
        payload = {
            "results": [
                {"title": "ローカル", "url": "http://127.0.0.1/admin", "content": "除外"},
                {"title": "公開", "url": "https://example.com/", "content": "採用"},
            ]
        }
        results = main.meta_search.parse_results(payload, 10)
        self.assertEqual([item["url"] for item in results], ["https://example.com/"])


    def test_saved_page_records_detected_language(self):
        page = main.save_page(
            "https://example.com/japanese",
            "日本語の記事",
            "日本語の説明",
            "これは日本語で書かれた検索対象の記事です。" * 20,
        )
        self.assertEqual(page["language"], "ja")

    def test_near_duplicate_pages_are_flagged_not_deleted(self):
        content = "これは重複判定を確認するための日本語本文です。" * 30
        first = main.save_page(
            "https://example.com/first", "記事A", "", content
        )
        second = main.save_page(
            "https://example.com/second", "記事B", "", content
        )
        with main.connect_db() as db:
            count = db.execute("SELECT COUNT(*) FROM pages").fetchone()[0]
        self.assertEqual(second["duplicate_of"], first["id"])
        self.assertEqual(count, 2)


    def test_extract_page_prefers_clean_trafilatura_text_over_navigation_heavy_fallback(self):
        noisy_html = (
            "<html><head><title>Wikipedia</title></head><body>"
            + "<main>" + ("English Español Français Русский 日本語 中文 " * 80) + "</main>"
            + "</body></html>"
        )
        clean_text = "日本についての百科事典の記事本文です。" * 8
        with patch.object(main.trafilatura, "extract", return_value=clean_text):
            _, _, content = main.extract_page(noisy_html)
        self.assertEqual(content, clean_text)

    def test_navigation_heavy_multilingual_content_gets_quality_penalty(self):
        content = "English Español Français Русский العربية עברית 日本語 中文 한국어 " * 20
        self.assertLess(
            main.enrichment.content_quality_adjustment("Wikipedia", content),
            0,
        )

    def test_normal_single_language_article_has_no_navigation_penalty(self):
        content = "これは日本語で書かれた通常の記事本文です。" * 30
        self.assertEqual(
            main.enrichment.content_quality_adjustment("日本の記事", content),
            0.0,
        )

if __name__ == "__main__":
    unittest.main()
