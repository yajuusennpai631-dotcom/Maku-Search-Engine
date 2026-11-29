from __future__ import annotations

import asyncio
import ipaddress
import socket
import sqlite3
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import httpx
from selectolax.parser import HTMLParser


CRAWLER_USER_AGENT = "MakuSearchBot"


class RobotsDisallowed(ValueError):
    pass
MAX_RESOURCE_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 5
ROBOTS_CACHE_SECONDS = 86400
MAX_SITEMAPS_PER_DISCOVERY = 10
MAX_DISCOVERED_URLS = 300


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def normalize_url(url: str) -> str:
    try:
        parsed = urlsplit(url.strip())
    except ValueError as exc:
        raise ValueError("Invalid URL") from exc
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError("Only HTTP and HTTPS URLs are supported")
    if not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Invalid URL")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid URL port") from exc
    default_port = 80 if parsed.scheme.lower() == "http" else 443
    if port not in (None, default_port):
        raise ValueError("Non-standard ports are not allowed")
    host = parsed.hostname.lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(".localhost"):
        raise ValueError("Local addresses are not allowed")
    netloc = f"[{host}]" if ":" in host else host
    path = parsed.path or "/"
    return urlunsplit((parsed.scheme.lower(), netloc, path, parsed.query, ""))


async def validate_public_host(url: str) -> None:
    host = urlsplit(url).hostname
    if not host:
        raise ValueError("Invalid URL")
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            records = await asyncio.to_thread(
                socket.getaddrinfo, host, None, type=socket.SOCK_STREAM
            )
        except socket.gaierror as exc:
            raise ValueError("Host could not be resolved") from exc
        addresses = [ipaddress.ip_address(record[4][0]) for record in records]
    if not addresses or any(not address.is_global for address in addresses):
        raise ValueError("Private or non-public network addresses are blocked")


def initialize_schema(db: sqlite3.Connection) -> None:
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS domains (
            domain TEXT PRIMARY KEY,
            next_allowed_at TEXT NOT NULL DEFAULT '',
            robots_txt TEXT,
            robots_fetched_at TEXT,
            crawl_delay REAL NOT NULL DEFAULT 5
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS crawl_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT NOT NULL UNIQUE,
            domain TEXT NOT NULL,
            priority INTEGER NOT NULL DEFAULT 50,
            depth INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            discovered_at TEXT NOT NULL,
            next_attempt_at TEXT NOT NULL,
            locked_until TEXT,
            last_error TEXT
        )
        """
    )
    db.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_crawl_queue_ready
        ON crawl_queue(status, next_attempt_at, priority DESC, id)
        """
    )
    db.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_crawl_queue_domain_status
        ON crawl_queue(domain, status)
        """
    )


def enqueue_url(
    db: sqlite3.Connection,
    url: str,
    priority: int = 50,
    depth: int = 0,
) -> bool:
    normalized = normalize_url(url)
    domain = urlsplit(normalized).hostname
    now = utc_now().isoformat()
    db.execute(
        "INSERT OR IGNORE INTO domains(domain) VALUES (?)",
        (domain,),
    )
    cursor = db.execute(
        """
        INSERT OR IGNORE INTO crawl_queue
            (url, domain, priority, depth, discovered_at, next_attempt_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (normalized, domain, max(0, min(priority, 100)), max(0, depth), now, now),
    )
    return cursor.rowcount == 1


def claim_next_url(
    db: sqlite3.Connection,
    lease_seconds: int = 60,
) -> dict | None:
    now = utc_now()
    now_text = now.isoformat()
    lease_until = (now + timedelta(seconds=lease_seconds)).isoformat()
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute(
            """
            UPDATE crawl_queue
            SET status='pending', locked_until=NULL
            WHERE status='processing' AND locked_until <= ?
            """,
            (now_text,),
        )
        row = db.execute(
            """
            SELECT q.id, q.url, q.domain, q.priority, q.depth, q.attempts,
                   d.crawl_delay
            FROM crawl_queue AS q
            JOIN domains AS d ON d.domain = q.domain
            WHERE q.status IN ('pending', 'retry_wait')
              AND q.next_attempt_at <= ?
              AND (d.next_allowed_at = '' OR d.next_allowed_at <= ?)
              AND NOT EXISTS (
                  SELECT 1 FROM crawl_queue AS active
                  WHERE active.domain = q.domain AND active.status = 'processing'
              )
            ORDER BY q.priority DESC, q.discovered_at ASC
            LIMIT 1
            """,
            (now_text, now_text),
        ).fetchone()
        if row is None:
            db.commit()
            return None
        db.execute(
            """
            UPDATE crawl_queue
            SET status='processing', locked_until=?
            WHERE id=?
            """,
            (lease_until, row["id"]),
        )
        next_allowed = (
            now + timedelta(seconds=max(5.0, float(row["crawl_delay"])))
        ).isoformat()
        db.execute(
            "UPDATE domains SET next_allowed_at=? WHERE domain=?",
            (next_allowed, row["domain"]),
        )
        db.commit()
        return dict(row)
    except Exception:
        db.rollback()
        raise


def finish_url(
    db: sqlite3.Connection,
    queue_id: int,
    success: bool,
    error: str | None = None,
    retry_delay_seconds: int = 300,
    max_attempts: int = 3,
) -> None:
    row = db.execute(
        "SELECT attempts FROM crawl_queue WHERE id=?",
        (queue_id,),
    ).fetchone()
    if row is None:
        raise ValueError("Queue item not found")
    attempts = row["attempts"] + (0 if success else 1)
    if success:
        status = "completed"
        next_attempt = utc_now().isoformat()
    elif attempts < max_attempts:
        status = "retry_wait"
        next_attempt = (
            utc_now() + timedelta(seconds=retry_delay_seconds * (2 ** (attempts - 1)))
        ).isoformat()
    else:
        status = "failed"
        next_attempt = utc_now().isoformat()
    db.execute(
        """
        UPDATE crawl_queue
        SET status=?, attempts=?, next_attempt_at=?, locked_until=NULL, last_error=?
        WHERE id=?
        """,
        (status, attempts, next_attempt, error[:1000] if error else None, queue_id),
    )


def robots_allows(robots_txt: str, url: str, user_agent: str) -> bool:
    parser = RobotFileParser()
    parser.set_url(f"{urlsplit(url).scheme}://{urlsplit(url).netloc}/robots.txt")
    parser.parse(robots_txt.splitlines())
    parser.modified()
    for entry in parser.entries:
        entry.rulelines.sort(key=lambda rule: len(rule.path), reverse=True)
    if parser.default_entry is not None:
        parser.default_entry.rulelines.sort(
            key=lambda rule: len(rule.path), reverse=True
        )
    return parser.can_fetch(user_agent, url)


def save_robots(
    db: sqlite3.Connection,
    domain: str,
    robots_txt: str,
    crawl_delay: float | None = None,
) -> None:
    delay = max(5.0, crawl_delay or 5.0)
    db.execute(
        """
        INSERT INTO domains(domain, robots_txt, robots_fetched_at, crawl_delay)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(domain) DO UPDATE SET
            robots_txt=excluded.robots_txt,
            robots_fetched_at=excluded.robots_fetched_at,
            crawl_delay=excluded.crawl_delay
        """,
        (domain, robots_txt[:500_000], utc_now().isoformat(), delay),
    )


async def fetch_resource(
    client: httpx.AsyncClient,
    start_url: str,
    accept: str,
    db: sqlite3.Connection | None = None,
    respect_robots: bool = False,
    request_headers: dict[str, str] | None = None,
    response_metadata: dict[str, str] | None = None,
) -> tuple[str, int, str, str]:
    current_url = normalize_url(start_url)
    for redirect_count in range(MAX_REDIRECTS + 1):
        await validate_public_host(current_url)
        if respect_robots:
            if db is None:
                raise ValueError("Database connection is required for robots checks")
            robots_txt, _ = await get_robots(client, db, current_url)
            if not robots_allows(robots_txt, current_url, CRAWLER_USER_AGENT):
                raise RobotsDisallowed("Disallowed by robots.txt")
        try:
            async with client.stream(
                "GET",
                current_url,
                headers={"Accept": accept, **(request_headers or {})},
                follow_redirects=False,
            ) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location or redirect_count >= MAX_REDIRECTS:
                        raise ValueError("Too many or invalid redirects")
                    current_url = normalize_url(urljoin(current_url, location))
                    continue
                content_type = response.headers.get("content-type", "").lower()
                if response_metadata is not None:
                    for key in ("etag", "last-modified"):
                        if key in response.headers:
                            response_metadata[key] = response.headers[key]
                if response.status_code == 304:
                    return current_url, 304, content_type, ""
                if response.status_code >= 400:
                    return current_url, response.status_code, content_type, ""
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_RESOURCE_BYTES:
                        raise ValueError("Resource exceeds the 2 MiB limit")
                    chunks.append(chunk)
                encoding = response.encoding or "utf-8"
                try:
                    body = b"".join(chunks).decode(encoding, errors="replace")
                except LookupError:
                    body = b"".join(chunks).decode("utf-8", errors="replace")
                return current_url, response.status_code, content_type, body
        except httpx.TimeoutException as exc:
            raise ValueError("Source website timed out") from exc
        except httpx.RequestError as exc:
            raise ValueError("Could not fetch source website") from exc
    raise ValueError("Redirect limit exceeded")


async def get_robots(
    client: httpx.AsyncClient,
    db: sqlite3.Connection,
    url: str,
) -> tuple[str, list[str]]:
    parsed = urlsplit(url)
    domain = parsed.hostname
    now = utc_now()
    row = db.execute(
        "SELECT robots_txt, robots_fetched_at FROM domains WHERE domain=?",
        (domain,),
    ).fetchone()
    if row and row["robots_txt"] is not None and row["robots_fetched_at"]:
        try:
            fetched_at = datetime.fromisoformat(row["robots_fetched_at"])
            if (now - fetched_at).total_seconds() < ROBOTS_CACHE_SECONDS:
                text = row["robots_txt"]
                return text, sitemap_urls_from_robots(text, url)
        except ValueError:
            pass

    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    _, status, _, text = await fetch_resource(
        client, robots_url, "text/plain,*/*;q=0.1"
    )
    if status in (401, 403):
        text = "User-agent: *\nDisallow: /"
    elif status in (404, 410):
        text = ""
    elif status >= 400:
        raise ValueError(f"robots.txt temporarily unavailable (HTTP {status})")
    parser = RobotFileParser()
    parser.parse(text.splitlines())
    delay = parser.crawl_delay(CRAWLER_USER_AGENT) or parser.crawl_delay("*")
    save_robots(db, domain, text, float(delay) if delay else 5.0)
    return text, sitemap_urls_from_robots(text, url)


def sitemap_urls_from_robots(robots_txt: str, base_url: str) -> list[str]:
    urls = []
    for line in robots_txt.splitlines():
        key, separator, value = line.partition(":")
        if separator and key.strip().lower() == "sitemap":
            try:
                urls.append(normalize_url(urljoin(base_url, value.strip())))
            except ValueError:
                continue
    return urls[:MAX_SITEMAPS_PER_DISCOVERY]


def parse_sitemap(xml_text: str) -> tuple[list[str], list[str]]:
    if "<!DOCTYPE" in xml_text.upper() or "<!ENTITY" in xml_text.upper():
        return [], []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return [], []
    root_name = root.tag.rsplit("}", 1)[-1].lower()
    locations = [
        (element.text or "").strip()
        for element in root.iter()
        if element.tag.rsplit("}", 1)[-1].lower() == "loc"
    ]
    locations = [value for value in locations if value]
    if root_name == "sitemapindex":
        return [], locations[:MAX_DISCOVERED_URLS]
    if root_name == "urlset":
        return locations[:MAX_DISCOVERED_URLS], []
    return [], []


def parse_feed(xml_text: str, base_url: str) -> list[str]:
    if "<!DOCTYPE" in xml_text.upper() or "<!ENTITY" in xml_text.upper():
        return []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    links: list[str] = []
    for element in root.iter():
        name = element.tag.rsplit("}", 1)[-1].lower()
        if name == "link":
            href = element.attrib.get("href")
            rel = element.attrib.get("rel", "alternate").lower()
            if href and rel in {"alternate", "self"}:
                links.append(urljoin(base_url, href))
            elif element.text and element.text.strip():
                links.append(urljoin(base_url, element.text.strip()))
    return links[:MAX_DISCOVERED_URLS]


def parse_html_discovery(html: str, base_url: str) -> tuple[list[str], list[str]]:
    parser = HTMLParser(html)
    page_urls: list[str] = []
    feed_urls: list[str] = []
    for node in parser.css("a[href]"):
        href = node.attributes.get("href", "").strip()
        if href:
            page_urls.append(urljoin(base_url, href))
    for node in parser.css('link[rel~="alternate"][href]'):
        rel_type = node.attributes.get("type", "").lower()
        if "rss" in rel_type or "atom" in rel_type:
            feed_urls.append(urljoin(base_url, node.attributes["href"]))
    return page_urls[:MAX_DISCOVERED_URLS], feed_urls[:20]


async def discover_urls(
    db: sqlite3.Connection,
    start_url: str,
    max_urls: int = MAX_DISCOVERED_URLS,
) -> dict:
    start_url = normalize_url(start_url)
    max_urls = max(1, min(max_urls, MAX_DISCOVERED_URLS))
    timeout = httpx.Timeout(15.0)
    limits = httpx.Limits(max_connections=5, max_keepalive_connections=2)
    discovered: set[str] = set()
    rejected = 0
    feeds_found = 0
    sitemaps_found = 0
    async with httpx.AsyncClient(
        timeout=timeout,
        limits=limits,
        follow_redirects=False,
        headers={"User-Agent": CRAWLER_USER_AGENT},
    ) as client:
        robots_txt, sitemap_urls = await get_robots(client, db, start_url)
        if not robots_allows(robots_txt, start_url, CRAWLER_USER_AGENT):
            db.commit()
            return {
                "source_url": start_url,
                "queued": 0,
                "rejected": 0,
                "robots_blocked": True,
                "sitemaps": 0,
                "feeds": 0,
            }

        page_urls: list[str] = []
        feed_urls: list[str] = []
        sitemap_queue = list(sitemap_urls)
        visited_sitemaps: set[str] = set()
        sitemap_page_urls: list[str] = []
        sitemap_limit = MAX_SITEMAPS_PER_DISCOVERY

        while sitemap_queue and len(visited_sitemaps) < sitemap_limit:
            sitemap_url = sitemap_queue.pop(0)
            try:
                sitemap_url = normalize_url(sitemap_url)
                if sitemap_url in visited_sitemaps:
                    continue
                visited_sitemaps.add(sitemap_url)
                sitemap_robots, _ = await get_robots(client, db, sitemap_url)
                if not robots_allows(sitemap_robots, sitemap_url, CRAWLER_USER_AGENT):
                    continue
                _, status, content_type, body = await fetch_resource(
                    client, sitemap_url, "application/xml,text/xml,*/*;q=0.1"
                )
                if status >= 400 or not body:
                    continue
                urls, nested = parse_sitemap(body)
                sitemap_page_urls.extend(urls)
                sitemap_queue.extend(nested[: sitemap_limit - len(visited_sitemaps)])
                if "rss" in content_type or "atom" in content_type:
                    feed_urls.extend(parse_feed(body, sitemap_url))
            except ValueError:
                rejected += 1

        try:
            _, status, content_type, html = await fetch_resource(
                client, start_url, "text/html,application/xhtml+xml"
            )
            if status < 400 and html and (
                "text/html" in content_type or "application/xhtml+xml" in content_type
            ):
                page_urls, feed_urls_from_html = parse_html_discovery(html, start_url)
                feed_urls.extend(feed_urls_from_html)
        except ValueError:
            rejected += 1

        feeds: list[str] = []
        for feed_url in feed_urls[:20]:
            try:
                feed_url = normalize_url(feed_url)
                feed_robots, _ = await get_robots(client, db, feed_url)
                if not robots_allows(feed_robots, feed_url, CRAWLER_USER_AGENT):
                    continue
                _, status, _, body = await fetch_resource(
                    client, feed_url, "application/rss+xml,application/atom+xml,application/xml,text/xml"
                )
                if status < 400 and body:
                    feeds.extend(parse_feed(body, feed_url))
                    feeds_found += 1
            except ValueError:
                rejected += 1

        candidates = sitemap_page_urls + page_urls + feeds
        semaphore = asyncio.Semaphore(10)

        async def validate_candidate(candidate: str) -> str | None:
            async with semaphore:
                try:
                    normalized = normalize_url(candidate)
                    await validate_public_host(normalized)
                    return normalized
                except ValueError:
                    return None

        candidate_batch = candidates[: max_urls * 3]
        validated = await asyncio.gather(
            *(validate_candidate(candidate) for candidate in candidate_batch)
        )
        for normalized in validated:
            if len(discovered) >= max_urls:
                break
            if normalized is None:
                rejected += 1
                continue
            if normalized == start_url:
                continue
            discovered.add(normalized)

    queued = 0
    for url in discovered:
        if enqueue_url(db, url, priority=50, depth=1):
            queued += 1
    db.commit()
    return {
        "source_url": start_url,
        "queued": queued,
        "rejected": rejected,
        "robots_blocked": False,
        "sitemaps": len(visited_sitemaps),
        "feeds": feeds_found,
    }



def set_url_state(
    db: sqlite3.Connection,
    queue_id: int,
    status: str,
    error: str | None = None,
) -> None:
    if status not in {"blocked", "skipped"}:
        raise ValueError("Unsupported terminal crawler status")
    db.execute(
        """
        UPDATE crawl_queue
        SET status=?, locked_until=NULL, last_error=?
        WHERE id=?
        """,
        (status, error[:1000] if error else None, queue_id),
    )
