from __future__ import annotations

import asyncio
import ipaddress
import socket
import sqlite3
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser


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
    parsed = urlsplit(url)
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    parser = RobotFileParser()
    parser.set_url(robots_url)
    parser.parse(robots_txt.splitlines())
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
