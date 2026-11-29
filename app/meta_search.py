from __future__ import annotations

import html
import ipaddress
import os
import re
from urllib.parse import urlsplit, urlunsplit

import httpx


class MetaSearchError(Exception):
    pass


def normalize_result_url(value: str) -> str | None:
    try:
        parsed = urlsplit(value.strip())
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.port not in (None, 80, 443)
        ):
            return None
        host = parsed.hostname.lower().rstrip(".")
        if host in {"localhost", "localhost.localdomain"} or host.endswith((".localhost", ".local", ".internal")):
            return None
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if address is not None and not address.is_global:
            return None
        port = parsed.port
        netloc = f"[{host}]" if ":" in host else host
        if port is not None and port != (443 if parsed.scheme.lower() == "https" else 80):
            netloc = f"{netloc}:{port}"
        return urlunsplit((parsed.scheme.lower(), netloc, parsed.path or "/", parsed.query, ""))
    except ValueError:
        return None


def clean_text(value: str, max_length: int) -> str:
    value = re.sub(r"<[^>]*>", " ", html.unescape(value))
    return " ".join(value.split())[:max_length]


def parse_results(payload: dict, limit: int, query: str = "") -> list[dict]:
    raw_results = payload.get("results")
    query_terms = list(dict.fromkeys(
        re.findall(r"[^\\W_]+", query.casefold(), flags=re.UNICODE)
    ))
    if not isinstance(raw_results, list):
        raise MetaSearchError("SearXNG returned an invalid response")

    results = []
    seen = set()
    for item in raw_results:
        if not isinstance(item, dict):
            continue
        url_value = item.get("url")
        title_value = item.get("title")
        if not isinstance(url_value, str) or not isinstance(title_value, str):
            continue
        url = normalize_result_url(url_value)
        title = clean_text(title_value, 1000)
        if not url or not title or url in seen:
            continue
        seen.add(url)
        description = clean_text(str(item.get("content") or ""), 3000)
        searchable_text = (title + " " + description).casefold()
        matched_terms = [term for term in query_terms if term in searchable_text]
        if query_terms and not matched_terms:
            continue
        relevance = len(matched_terms) / max(1, len(query_terms))
        if query.casefold() in searchable_text:
            relevance = min(1.0, relevance + 0.25)
        published = item.get("publishedDate")
        results.append({
            "title": title,
            "url": url,
            "description": description,
            "snippet": description[:240],
            "fetched_at": "",
            "published_at": str(published) if published else "",
            "score": round(relevance, 6),
            "source": "meta",
            "sources": ["meta"],
            "engine": clean_text(str(item.get("engine") or ""), 100),
        })
        if len(results) >= limit:
            break
    return results


async def search(query: str, limit: int) -> list[dict]:
    base_url = os.getenv("SEARXNG_BASE_URL", "").strip().rstrip("/")
    if not base_url:
        raise MetaSearchError("SearXNG is not configured")

    parsed = urlsplit(base_url)
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise MetaSearchError("SEARXNG_BASE_URL is invalid")

    try:
        timeout_seconds = float(os.getenv("SEARXNG_TIMEOUT_SECONDS", "8"))
    except ValueError:
        timeout_seconds = 8.0
    timeout_seconds = min(20.0, max(1.0, timeout_seconds))

    endpoint = base_url + "/search"
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds),
            follow_redirects=False,
            headers={"User-Agent": "MakuSearch/0.1"},
        ) as client:
            params = {"q": query, "format": "json"}
            if any(
                chr(0x3040) <= char <= chr(0x30ff)
                or chr(0x3400) <= char <= chr(0x9fff)
                for char in query
            ):
                params["language"] = "ja-JP"
            response = await client.get(endpoint, params=params)
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise MetaSearchError("SearXNG request failed") from exc

    if not isinstance(payload, dict):
        raise MetaSearchError("SearXNG returned an invalid response")
    return parse_results(payload, limit, query)
