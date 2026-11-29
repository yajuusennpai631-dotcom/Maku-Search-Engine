from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import socket
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Literal
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field
from selectolax.parser import HTMLParser

import trafilatura

from app import crawler, enrichment, groq_rerank, meta_search


APP_NAME = "MakuSearch"
USER_AGENT = "MakuSearchBot/0.1 (+https://github.com/yajuusennpai631-dotcom/Maku-Search-Engine)"
MAX_HTML_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 5
REQUEST_TIMEOUT = 15.0


def database_path() -> Path:
    configured = os.getenv("DATABASE_PATH")
    if configured:
        return Path(configured)
    if Path("/data").is_dir():
        return Path("/data/makusearch.db")
    return Path("data/makusearch.db")


def connect_db() -> sqlite3.Connection:
    path = database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=15)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA busy_timeout=15000")
    return connection


def initialize_database() -> None:
    with connect_db() as db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS pages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL DEFAULT '',
                content_hash TEXT NOT NULL DEFAULT '',
                fetched_at TEXT NOT NULL,
                canonical_url TEXT,
                etag TEXT,
                last_modified TEXT,
                last_checked_at TEXT,
                language TEXT NOT NULL DEFAULT 'und',
                language_confidence REAL NOT NULL DEFAULT 0,
                duplicate_of INTEGER
            )
            """
        )
        db.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts
            USING fts5(title, description, content, url, tokenize='trigram')
            """
        )
        columns = {row["name"] for row in db.execute("PRAGMA table_info(pages)")}
        column_types = {
            "canonical_url": "TEXT",
            "etag": "TEXT",
            "last_modified": "TEXT",
            "last_checked_at": "TEXT",
            "language": "TEXT NOT NULL DEFAULT 'und'",
            "language_confidence": "REAL NOT NULL DEFAULT 0",
            "duplicate_of": "INTEGER",
        }
        for column, column_type in column_types.items():
            if column not in columns:
                db.execute(f"ALTER TABLE pages ADD COLUMN {column} {column_type}")
        db.execute("CREATE INDEX IF NOT EXISTS idx_pages_language ON pages(language)")
        db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_pages_canonical_url "
            "ON pages(canonical_url) WHERE canonical_url IS NOT NULL"
        )
        crawler.initialize_schema(db)
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS search_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                query TEXT NOT NULL,
                result_count INTEGER NOT NULL,
                elapsed_ms REAL NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )


def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
    expected = os.getenv("MAKUSEARCH_API_KEY")
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="Page ingestion is disabled. Configure MAKUSEARCH_API_KEY.",
        )
    if x_api_key is None or not __import__("hmac").compare_digest(x_api_key, expected):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


class FetchRequest(BaseModel):
    url: str = Field(min_length=8, max_length=2048)


class CrawlerSeedRequest(BaseModel):
    url: str = Field(min_length=8, max_length=2048)
    priority: int = Field(default=50, ge=0, le=100)
    depth: int = Field(default=0, ge=0, le=100)


class CrawlerDiscoverRequest(BaseModel):
    url: str = Field(min_length=8, max_length=2048)
    max_urls: int = Field(default=100, ge=1, le=300)


class CrawlerRunRequest(BaseModel):
    batch_size: int = Field(default=1, ge=1, le=10)


class PruneRequest(BaseModel):
    older_than_days: int = Field(default=180, ge=30, le=3650)
    limit: int = Field(default=500, ge=1, le=5000)


class SearchResult(BaseModel):
    title: str
    url: str
    description: str
    snippet: str
    fetched_at: str
    score: float


def normalize_url(url: str) -> str:
    parsed = urlsplit(url.strip())
    if parsed.scheme not in {"http", "https"}:
        raise HTTPException(status_code=400, detail="Only HTTP and HTTPS URLs are supported")
    if not parsed.hostname or parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail="Invalid URL")
    try:
        port = parsed.port
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid URL port") from exc
    if port not in (None, 80, 443):
        raise HTTPException(status_code=400, detail="Non-standard ports are not allowed")
    host = parsed.hostname.lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(".localhost"):
        raise HTTPException(status_code=400, detail="Local addresses are not allowed")
    netloc = host
    if ":" in host:
        netloc = f"[{host}]"
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    path = parsed.path or "/"
    return urlunsplit((parsed.scheme.lower(), netloc, path, parsed.query, ""))


async def validate_public_host(url: str) -> None:
    host = urlsplit(url).hostname
    if not host:
        raise HTTPException(status_code=400, detail="Invalid URL")
    try:
        literal = ipaddress.ip_address(host)
        addresses = [literal]
    except ValueError:
        try:
            records = await asyncio.to_thread(
                socket.getaddrinfo, host, None, type=socket.SOCK_STREAM
            )
        except socket.gaierror as exc:
            raise HTTPException(status_code=502, detail="Host could not be resolved") from exc
        addresses = [ipaddress.ip_address(record[4][0]) for record in records]
    if not addresses or any(not address.is_global for address in addresses):
        raise HTTPException(status_code=400, detail="Private or non-public network addresses are blocked")


async def download_html(start_url: str) -> tuple[str, str]:
    current_url = normalize_url(start_url)
    timeout = httpx.Timeout(REQUEST_TIMEOUT)
    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=False,
        headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
    ) as client:
        for redirect_count in range(MAX_REDIRECTS + 1):
            await validate_public_host(current_url)
            try:
                async with client.stream("GET", current_url) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location or redirect_count >= MAX_REDIRECTS:
                            raise HTTPException(status_code=502, detail="Too many or invalid redirects")
                        current_url = normalize_url(urljoin(current_url, location))
                        continue
                    if response.status_code >= 400:
                        raise HTTPException(
                            status_code=502,
                            detail=f"Source website returned HTTP {response.status_code}",
                        )
                    content_type = response.headers.get("content-type", "").lower()
                    if "text/html" not in content_type and "application/xhtml+xml" not in content_type:
                        raise HTTPException(status_code=415, detail="The URL did not return HTML")
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > MAX_HTML_BYTES:
                            raise HTTPException(status_code=413, detail="HTML exceeds the 2 MiB limit")
                        chunks.append(chunk)
                    encoding = response.encoding or "utf-8"
                    try:
                        html = b"".join(chunks).decode(encoding, errors="replace")
                    except LookupError:
                        html = b"".join(chunks).decode("utf-8", errors="replace")
                    return current_url, html
            except httpx.TimeoutException as exc:
                raise HTTPException(status_code=504, detail="Source website timed out") from exc
            except httpx.RequestError as exc:
                raise HTTPException(status_code=502, detail="Could not fetch source website") from exc
    raise HTTPException(status_code=502, detail="Redirect limit exceeded")


def extract_canonical_url(html: str, base_url: str) -> str | None:
    parser = HTMLParser(html)
    node = parser.css_first('link[rel~="canonical"][href]')
    if node is None:
        return None
    try:
        canonical = crawler.normalize_url(urljoin(base_url, node.attributes["href"]))
    except ValueError:
        return None
    if urlsplit(canonical).hostname != urlsplit(base_url).hostname:
        return None
    return canonical


def extract_page(html: str) -> tuple[str, str, str]:
    parser = HTMLParser(html)
    title_node = parser.css_first("title")
    description_node = parser.css_first('meta[name="description"]')
    if description_node is None:
        description_node = parser.css_first('meta[property="og:description"]')
    title = title_node.text(strip=True) if title_node else ""
    if not title:
        og_title = parser.css_first('meta[property="og:title"]')
        title = og_title.attributes.get("content", "").strip() if og_title else ""
    description = (
        description_node.attributes.get("content", "").strip()
        if description_node else ""
    )
    for node in parser.css(
        "script, style, noscript, template, svg, nav, header, footer, aside, "
        "form, iframe, button"
    ):
        node.decompose()
    main_content = parser.css_first("main") or parser.css_first("article")
    body = main_content or parser.css_first("body")
    content = body.text(separator=" ", strip=True) if body else parser.text(separator=" ", strip=True)
    content = " ".join(content.split())
    try:
        extracted = trafilatura.extract(
            html, include_comments=False, include_tables=True,
            include_links=False, favor_precision=True,
        )
    except (ValueError, RuntimeError):
        extracted = None
    if extracted:
        extracted = " ".join(extracted.split())
        if len(extracted) >= 40:
            content = extracted
    if len(content) > 500_000:
        content = content[:500_000]
    return title[:1000], description[:3000], content


def save_page(
    url: str,
    title: str,
    description: str,
    content: str,
    canonical_url: str | None = None,
    etag: str | None = None,
    last_modified: str | None = None,
) -> dict:
    import hashlib

    fetched_at = datetime.now(timezone.utc).isoformat()
    content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
    language, language_confidence = enrichment.detect_language(content)
    canonical = canonical_url or url
    with connect_db() as db:
        existing_rows = db.execute(
            """
            SELECT id FROM pages
            WHERE url IN (?, ?) OR canonical_url = ?
            ORDER BY CASE WHEN canonical_url = ? THEN 0 ELSE 1 END
            """,
            (url, canonical, canonical, canonical),
        ).fetchall()
        if existing_rows:
            page_id = existing_rows[0]["id"]
            duplicate_ids = [row["id"] for row in existing_rows[1:]]
            if duplicate_ids:
                placeholders = ",".join("?" for _ in duplicate_ids)
                db.execute(
                    f"DELETE FROM pages_fts WHERE rowid IN ({placeholders})",
                    duplicate_ids,
                )
                db.execute(
                    f"DELETE FROM pages WHERE id IN ({placeholders})",
                    duplicate_ids,
                )
            duplicate_of = enrichment.find_near_duplicate(
                db, content, language, exclude_id=page_id
            )
            db.execute(
                """
                UPDATE pages
                SET url=?, canonical_url=?, title=?, description=?, content=?,
                    content_hash=?, fetched_at=?, etag=?, last_modified=?,
                    last_checked_at=?, language=?, language_confidence=?, duplicate_of=?
                WHERE id=?
                """,
                (url, canonical, title, description, content, content_hash,
                 fetched_at, etag, last_modified, fetched_at, language,
                 language_confidence, duplicate_of, page_id),
            )
            db.execute("DELETE FROM pages_fts WHERE rowid = ?", (page_id,))
        else:
            duplicate_of = enrichment.find_near_duplicate(db, content, language)
            cursor = db.execute(
                """
                INSERT INTO pages(
                    url, title, description, content, content_hash, fetched_at,
                    canonical_url, etag, last_modified, last_checked_at,
                    language, language_confidence, duplicate_of
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (url, title, description, content, content_hash, fetched_at,
                 canonical, etag, last_modified, fetched_at, language,
                 language_confidence, duplicate_of),
            )
            page_id = cursor.lastrowid
        db.execute(
            "INSERT INTO pages_fts(rowid, title, description, content, url) VALUES (?, ?, ?, ?, ?)",
            (page_id, title, description, content, canonical),
        )
    return {"id": page_id, "url": canonical, "title": title, "fetched_at": fetched_at, "language": language, "duplicate_of": duplicate_of}


logger = logging.getLogger(__name__)


async def crawler_worker() -> None:
    seeds = [
        value.strip()
        for value in os.getenv("CRAWLER_SEED_URLS", "").split(",")
        if value.strip()
    ]
    if not seeds:
        return
    try:
        interval = int(os.getenv("CRAWLER_INTERVAL_SECONDS", "3600"))
    except ValueError:
        interval = 3600
    interval = max(300, min(interval, 86400))
    try:
        batch_size = int(os.getenv("CRAWLER_BATCH_SIZE", "10"))
    except ValueError:
        batch_size = 10
    batch_size = max(1, min(batch_size, 10))

    while True:
        for seed_url in seeds:
            try:
                normalized = crawler.normalize_url(seed_url)
                await crawler.validate_public_host(normalized)
                with connect_db() as db:
                    crawler.enqueue_url(db, normalized, priority=100, depth=0)
                db = connect_db()
                try:
                    discovery = await crawler.discover_urls(
                        db, normalized, max_urls=50
                    )
                finally:
                    db.close()
                logger.info(
                    "Crawler discovery completed: seed=%s queued=%s",
                    normalized,
                    discovery.get("queued", 0),
                )
            except Exception:
                logger.exception("Crawler discovery failed for seed %s", seed_url)

        try:
            result = await run_crawler(CrawlerRunRequest(batch_size=batch_size))
            logger.info(
                "Crawler batch completed: processed=%s",
                result.get("processed", 0),
            )
        except Exception:
            logger.exception("Crawler batch failed")

        await asyncio.sleep(interval)


@asynccontextmanager
async def lifespan(_: FastAPI):
    initialize_database()
    worker = asyncio.create_task(crawler_worker())
    try:
        yield
    finally:
        worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass


app = FastAPI(title=APP_NAME, version="0.1.0", lifespan=lifespan)


@app.get("/")
async def root():
    return {
        "name": APP_NAME,
        "version": app.version,
        "description": "A lightweight web index and search API for AI agents.",
        "docs": "/docs",
    }


@app.get("/health")
async def health():
    try:
        with connect_db() as db:
            db.execute("SELECT 1").fetchone()
        return {"status": "ok", "database": "connected"}
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="Database unavailable") from exc


@app.post("/api/v1/pages/fetch", dependencies=[Depends(require_api_key)])
async def fetch_page(request: FetchRequest):
    url = normalize_url(request.url)
    final_url, html = await download_html(url)
    title, description, content = extract_page(html)
    if not content:
        raise HTTPException(status_code=422, detail="No readable page content was found")
    return {"status": "indexed", **save_page(final_url, title, description, content)}


def search_ngrams(query: str) -> list[str]:
    grams = []
    seen = set()
    for token in query.split():
        characters = list(token.casefold())
        if len(characters) < 3:
            continue
        for index in range(len(characters) - 2):
            gram = "".join(characters[index:index + 3])
            if gram not in seen:
                seen.add(gram)
                grams.append(gram)
    return grams


def make_snippet(content: str, description: str, query: str, max_length: int = 240) -> str:
    terms = [term for term in query.split() if term]
    if len(query) >= 3:
        terms.extend(search_ngrams(query))
    terms = list(dict.fromkeys(terms))
    sources = [content, description]
    selected = ""
    position = -1
    for source in sources:
        folded = source.casefold()
        matches = [folded.find(term.casefold()) for term in terms]
        matches = [match for match in matches if match >= 0]
        if matches:
            selected = source
            position = min(matches)
            break
    if not selected:
        selected = content or description
    if len(selected) <= max_length:
        return selected
    if position < 0:
        position = 0
    start = max(0, position - max_length // 3)
    end = min(len(selected), start + max_length)
    if end - start < max_length:
        start = max(0, end - max_length)
    snippet = selected[start:end].strip()
    if start > 0:
        snippet = "…" + snippet
    if end < len(selected):
        snippet += "…"
    return snippet


def search_row_score(
    row: sqlite3.Row, grams: list[str], query: str, query_language: str = "und"
) -> float:
    title = row["title"].casefold()
    description = row["description"].casefold()
    content = row["content"].casefold()
    total = max(1, len(grams))
    title_matches = sum(gram in title for gram in grams)
    description_matches = sum(gram in description for gram in grams)
    content_matches = sum(gram in content for gram in grams)
    coverage = min(1.0, (title_matches + description_matches + content_matches) / total)
    title_coverage = title_matches / total
    description_coverage = description_matches / total
    exact_title_bonus = 0.12 if query.casefold() in title else 0.0
    exact_description_bonus = 0.04 if query.casefold() in description else 0.0
    try:
        fetched_at = datetime.fromisoformat(row["fetched_at"])
        if fetched_at.tzinfo is None:
            fetched_at = fetched_at.replace(tzinfo=timezone.utc)
        age_days = max(0.0, (datetime.now(timezone.utc) - fetched_at).total_seconds() / 86400)
    except (TypeError, ValueError):
        age_days = 365.0
    freshness = max(0.0, 1.0 - min(age_days, 365.0) / 365.0)
    bm25_score = min(1.0, max(0.0, -float(row["rank"])) * 100.0)
    language_adjustment = 0.0
    if query_language != "und" and row["language_confidence"] >= 0.55:
        language_adjustment = 0.10 if row["language"] == query_language else -0.08
    return (
        coverage * 0.45
        + title_coverage * 0.20
        + description_coverage * 0.10
        + freshness * 0.10
        + bm25_score * 0.15
        + exact_title_bonus
        + exact_description_bonus
        + language_adjustment
        + enrichment.content_quality_adjustment(row["title"], row["content"])
    )


def search_internal(query: str, limit: int) -> tuple[list[dict], str]:
    with connect_db() as db:
        rows = []
        search_mode = "exact"
        if len(query) >= 3:
            exact_query = '"' + query.replace('"', '""') + '"'
            try:
                rows = db.execute(
                    """
                    SELECT p.id, p.title, COALESCE(p.canonical_url, p.url) AS url,
                           p.description, p.content, p.fetched_at, p.language,
                           p.language_confidence, bm25(pages_fts, 5.0, 2.0, 1.0, 3.0) AS rank
                    FROM pages_fts
                    JOIN pages AS p ON p.id = pages_fts.rowid
                    WHERE pages_fts MATCH ?
                    ORDER BY rank
                    LIMIT 200
                    """,
                    (exact_query,),
                ).fetchall()
            except sqlite3.OperationalError as exc:
                raise HTTPException(
                    status_code=400,
                    detail="Search query could not be parsed",
                ) from exc

            if not rows:
                grams = search_ngrams(query)
                if grams:
                    partial_query = " OR ".join(
                        '"' + gram.replace('"', '""') + '"' for gram in grams
                    )
                    try:
                        rows = db.execute(
                            """
                            SELECT p.id, p.title, COALESCE(p.canonical_url, p.url) AS url,
                                   p.description, p.content, p.fetched_at, p.language,
                                   p.language_confidence,
                                   bm25(pages_fts, 5.0, 2.0, 1.0, 3.0) AS rank
                            FROM pages_fts
                            JOIN pages AS p ON p.id = pages_fts.rowid
                            WHERE pages_fts MATCH ?
                            ORDER BY rank
                            LIMIT 200
                            """,
                            (partial_query,),
                        ).fetchall()
                        search_mode = "partial"
                    except sqlite3.OperationalError as exc:
                        raise HTTPException(
                            status_code=400,
                            detail="Search query could not be parsed",
                        ) from exc

        if not rows:
            pattern = f"%{query}%"
            rows = db.execute(
                """
                SELECT id, title, COALESCE(canonical_url, url) AS url,
                       description, content, fetched_at, language,
                       language_confidence, 0.0 AS rank
                FROM pages
                WHERE title LIKE ? OR description LIKE ? OR content LIKE ?
                ORDER BY fetched_at DESC
                LIMIT 200
                """,
                (pattern, pattern, pattern),
            ).fetchall()
            if len(query) >= 3:
                search_mode = "substring"

        grams = search_ngrams(query) or [query.casefold()]
        query_language, query_confidence = enrichment.detect_language(query, min_length=2)
        if query_confidence < 0.55:
            query_language = "und"
        ranked_rows = sorted(
            rows,
            key=lambda row: (
                search_row_score(row, grams, query, query_language),
                row["fetched_at"],
            ),
            reverse=True,
        )[:limit]
        results = [
            {
                "title": row["title"],
                "url": row["url"],
                "description": row["description"],
                "snippet": make_snippet(row["content"], row["description"], query),
                "fetched_at": row["fetched_at"],
                "score": round(search_row_score(row, grams, query, query_language), 6),
                "source": "internal",
                "sources": ["internal"],
            }
            for row in ranked_rows
        ]
    return results, search_mode


def merge_search_results(internal: list[dict], external: list[dict], limit: int) -> list[dict]:
    merged = []
    by_url = {}
    max_length = max(len(internal), len(external))
    for index in range(max_length):
        for source_results in (internal, external):
            if index >= len(source_results):
                continue
            item = dict(source_results[index])
            existing_index = by_url.get(item["url"])
            if existing_index is not None:
                existing = merged[existing_index]
                sources = list(dict.fromkeys(existing.get("sources", []) + item.get("sources", [])))
                existing["sources"] = sources
                existing["source"] = "hybrid"
                continue
            by_url[item["url"]] = len(merged)
            merged.append(item)
        if len(merged) >= limit:
            break
    return merged[:limit]


@app.get("/api/v1/search")
async def search(
    q: str = Query(min_length=1, max_length=200),
    limit: int = Query(default=10, ge=1, le=50),
    mode: Literal["internal", "meta", "hybrid", "auto"] = Query(default="internal"),
):
    import time

    started = time.perf_counter()
    query = " ".join(q.split())
    if not query:
        raise HTTPException(status_code=400, detail="Search query must not be empty")

    internal_results = []
    external_results = []
    internal_mode = "not_used"
    external_error = None
    actual_mode = mode

    if mode != "meta":
        internal_results, internal_mode = search_internal(query, limit)

    should_search_meta = mode in {"meta", "hybrid"}
    if mode == "auto":
        try:
            minimum_results = int(os.getenv("AUTO_META_MIN_RESULTS", "5"))
        except ValueError:
            minimum_results = 5
        minimum_results = min(limit, max(1, minimum_results))
        should_search_meta = len(internal_results) < minimum_results

    if should_search_meta:
        try:
            external_results = await meta_search.search(query, limit)
        except meta_search.MetaSearchError as exc:
            external_error = str(exc)
            if mode == "meta":
                raise HTTPException(status_code=502, detail=external_error) from exc

    if mode == "internal":
        results = internal_results
    elif mode == "meta":
        results = external_results
    elif mode == "hybrid":
        results = merge_search_results(internal_results, external_results, limit)
    elif should_search_meta:
        results = merge_search_results(internal_results, external_results, limit)
        if external_results:
            actual_mode = "auto_hybrid"
        else:
            actual_mode = "auto_internal"
    else:
        results = internal_results
        actual_mode = "auto_internal"

    if results:
        results = await groq_rerank.rerank_results(query, results)

    elapsed_ms = (time.perf_counter() - started) * 1000
    with connect_db() as db:
        db.execute(
            "INSERT INTO search_logs(query, result_count, elapsed_ms, created_at) VALUES (?, ?, ?, ?)",
            (query, len(results), elapsed_ms, datetime.now(timezone.utc).isoformat()),
        )

    return {
        "query": query,
        "results": results,
        "meta": {
            "result_count": len(results),
            "search_time_ms": round(elapsed_ms, 2),
            "mode": mode,
            "search_mode": actual_mode if mode != "internal" else internal_mode,
            "internal_count": len(internal_results),
            "external_count": len(external_results),
            "external_error": external_error,
        },
    }


@app.get("/api/v1/pages/{page_id}")
async def get_page(page_id: int):
    with connect_db() as db:
        row = db.execute(
            "SELECT id, url, title, description, content, fetched_at FROM pages WHERE id = ?",
            (page_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Page not found")
    return dict(row)


@app.post("/api/v1/crawler/seed", dependencies=[Depends(require_api_key)])
async def add_crawler_seed(request: CrawlerSeedRequest):
    try:
        url = crawler.normalize_url(request.url)
        await crawler.validate_public_host(url)
        with connect_db() as db:
            added = crawler.enqueue_url(
                db, url, priority=request.priority, depth=request.depth
            )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "queued" if added else "already_queued", "url": url}


@app.post("/api/v1/crawler/discover", dependencies=[Depends(require_api_key)])
async def discover_crawler_urls(request: CrawlerDiscoverRequest):
    try:
        url = crawler.normalize_url(request.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        await crawler.validate_public_host(url)
    except ValueError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    db = connect_db()
    try:
        return await crawler.discover_urls(db, url, max_urls=request.max_urls)
    except ValueError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    finally:
        db.close()


@app.post("/api/v1/crawler/run", dependencies=[Depends(require_api_key)])
async def run_crawler(request: CrawlerRunRequest):
    processed = []
    for _ in range(request.batch_size):
        with connect_db() as db:
            item = crawler.claim_next_url(db)
            if item is None:
                break
            try:
                timeout = httpx.Timeout(REQUEST_TIMEOUT)
                limits = httpx.Limits(max_connections=2, max_keepalive_connections=1)
                async with httpx.AsyncClient(
                    timeout=timeout,
                    limits=limits,
                    follow_redirects=False,
                    headers={"User-Agent": USER_AGENT},
                ) as client:
                    with connect_db() as page_db:
                        previous = page_db.execute(
                            "SELECT etag, last_modified FROM pages WHERE url=?",
                            (item["url"],),
                        ).fetchone()
                    conditional_headers = {}
                    if previous and previous["etag"]:
                        conditional_headers["If-None-Match"] = previous["etag"]
                    if previous and previous["last_modified"]:
                        conditional_headers["If-Modified-Since"] = previous["last_modified"]
                    response_metadata = {}
                    final_url, status, content_type, html = await crawler.fetch_resource(
                        client,
                        item["url"],
                        "text/html,application/xhtml+xml",
                        db=db,
                        respect_robots=True,
                        request_headers=conditional_headers,
                        response_metadata=response_metadata,
                    )
                    db.commit()
                    if status == 304:
                        with connect_db() as page_db:
                            page_db.execute(
                                "UPDATE pages SET last_checked_at=? WHERE url=?",
                                (datetime.now(timezone.utc).isoformat(), item["url"]),
                            )
                        crawler.finish_url(db, item["id"], True)
                        processed.append({"url": item["url"], "status": "unchanged"})
                        continue
                    if status in (401, 403):
                        crawler.set_url_state(
                            db, item["id"], "blocked", f"HTTP {status}"
                        )
                        processed.append({"url": item["url"], "status": "blocked"})
                        continue
                    if status in (404, 410):
                        crawler.set_url_state(
                            db, item["id"], "skipped", f"HTTP {status}"
                        )
                        processed.append({"url": item["url"], "status": "skipped"})
                        continue
                    if status == 429 or status >= 500:
                        crawler.finish_url(
                            db, item["id"], False, f"HTTP {status}",
                            retry_delay_seconds=300,
                        )
                        processed.append({
                            "url": item["url"],
                            "status": "retry_wait" if item["attempts"] < 2 else "failed",
                        })
                        continue
                    if status >= 400:
                        crawler.set_url_state(
                            db, item["id"], "skipped", f"HTTP {status}"
                        )
                        processed.append({"url": item["url"], "status": "skipped"})
                        continue
                    if "text/html" not in content_type and "application/xhtml+xml" not in content_type:
                        crawler.set_url_state(
                            db, item["id"], "skipped", "Response was not HTML"
                        )
                        processed.append({"url": item["url"], "status": "skipped"})
                        continue

                    title, description, content = extract_page(html)
                    if not content:
                        crawler.set_url_state(
                            db, item["id"], "skipped", "No readable page content"
                        )
                        processed.append({"url": item["url"], "status": "skipped"})
                        continue

                    canonical_url = extract_canonical_url(html, final_url)
                    indexed = save_page(
                        final_url, title, description, content,
                        canonical_url=canonical_url,
                        etag=response_metadata.get("etag"),
                        last_modified=response_metadata.get("last-modified"),
                    )
                    crawler.finish_url(db, item["id"], True)
                    processed.append({
                        "url": final_url,
                        "status": "indexed",
                        "page_id": indexed["id"],
                        "title": indexed["title"],
                    })
            except crawler.RobotsDisallowed as exc:
                crawler.set_url_state(db, item["id"], "blocked", str(exc))
                processed.append({"url": item["url"], "status": "blocked"})
            except ValueError as exc:
                crawler.finish_url(db, item["id"], False, str(exc))
                processed.append({
                    "url": item["url"],
                    "status": "retry_wait" if item["attempts"] < 2 else "failed",
                    "error": str(exc),
                })
    return {"processed": len(processed), "results": processed}


@app.post("/api/v1/maintenance/prune", dependencies=[Depends(require_api_key)])
async def prune_index(request: PruneRequest):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=request.older_than_days)).isoformat()
    with connect_db() as db:
        rows = db.execute(
            "SELECT id FROM pages WHERE COALESCE(last_checked_at, fetched_at) < ? "
            "ORDER BY COALESCE(last_checked_at, fetched_at) ASC LIMIT ?",
            (cutoff, request.limit),
        ).fetchall()
        page_ids = [row["id"] for row in rows]
        if page_ids:
            placeholders = ",".join("?" for _ in page_ids)
            db.execute(
                f"DELETE FROM pages_fts WHERE rowid IN ({placeholders})",
                page_ids,
            )
            db.execute(
                f"DELETE FROM pages WHERE id IN ({placeholders})",
                page_ids,
            )
    return {"status": "completed", "deleted_pages": len(page_ids)}


@app.get("/api/v1/crawler/stats", dependencies=[Depends(require_api_key)])
async def crawler_stats():
    with connect_db() as db:
        rows = db.execute(
            "SELECT status, COUNT(*) AS count FROM crawl_queue GROUP BY status"
        ).fetchall()
        domains = db.execute("SELECT COUNT(*) FROM domains").fetchone()[0]
    return {
        "domains": domains,
        "queue": {row["status"]: row["count"] for row in rows},
    }


@app.get("/api/v1/stats")
async def stats():
    with connect_db() as db:
        page_count = db.execute("SELECT COUNT(*) FROM pages").fetchone()[0]
        search_count = db.execute("SELECT COUNT(*) FROM search_logs").fetchone()[0]
    return {"indexed_pages": page_count, "search_requests": search_count}
