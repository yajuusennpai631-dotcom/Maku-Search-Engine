# MakuSearch

A lightweight, self-hostable web-page index and search API designed for AI agents.

## Current capabilities

- Fetch a single public HTML page by URL and index it in SQLite.
- Register crawler seed URLs in a deduplicated SQLite frontier.
- Track crawl queue states, priorities, leases, and per-domain pacing.
- Automatically retrieve and cache robots.txt rules and sitemap declarations.
- Discover URLs from XML sitemaps, RSS/Atom feeds, and HTML links.
- Extract the page title, description, canonical URL, and readable body text with Trafilatura, retaining the existing selectolax fallback.
- Detect indexed page languages with Lingua and use confident language matches as a search-ranking signal.
- Flag near-duplicate pages with datasketch MinHash without deleting or suppressing either page.
- Optionally rerank the final search results with Groq; search continues normally when Groq is not configured or unavailable.
- Merge same-domain canonical duplicates into one indexed record.
- Revalidate pages with ETag and Last-Modified conditional requests.
- Remove old index records through an authenticated maintenance endpoint.
- Search indexed pages with SQLite FTS5's trigram tokenizer, including a partial n-gram fallback when exact matching finds no results.
- Rank results using title/description relevance, FTS5 relevance, and freshness.
- Generate snippets around matching query text.
- Return compact JSON search results.
- Expose health and index statistics endpoints.
- Block localhost, private, and non-public destination IP addresses during URL ingestion.
- Revalidate redirect destinations and cap redirects, response size, and request time.

## Requirements

- Python 3.12+
- SQLite with FTS5 and the trigram tokenizer enabled

## Run locally

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

The local database is created at `data/makusearch.db`. If `/data` exists, the application uses `/data/makusearch.db` by default. Override this with `DATABASE_PATH`.

## API

- `GET /` — service information
- `GET /health` — database health check
- `GET /api/v1/search?q=キーワード&limit=10&mode=internal` — search using `internal`, `meta`, `hybrid`, or `auto` mode
- `POST /api/v1/pages/fetch` — fetch and index one URL (requires `X-API-Key`)
- `GET /api/v1/pages/{id}` — retrieve an indexed page
- `GET /api/v1/stats` — index and search counts
- `POST /api/v1/crawler/seed` — enqueue a seed URL (requires `X-API-Key`)
- `GET /api/v1/crawler/stats` — crawler queue statistics (requires `X-API-Key`)
- `POST /api/v1/crawler/discover` — discover URLs from a seed page, sitemaps, and feeds (requires `X-API-Key`)
- `POST /api/v1/crawler/run` — fetch and index queued pages with conditional revalidation (requires `X-API-Key`)
- `POST /api/v1/maintenance/prune` — delete old indexed pages and their FTS records (requires `X-API-Key`)
- `GET /docs` — interactive API documentation

Set `GROQ_API_KEY` and `GROQ_MODEL` to enable optional Groq result reranking. The API key is read only from the environment and is never stored in the database. At most 20 candidate results are sent to Groq; a timeout, API error, or invalid response leaves the original ranking unchanged. Configure these variables in Railway's service variables, not in source code.

Set `SEARXNG_BASE_URL` to enable external meta-search (for example, `http://searxng:8080`). The SearXNG instance must allow the JSON output format. `SEARXNG_TIMEOUT_SECONDS` optionally sets the request timeout (1–20 seconds, default 8). `AUTO_META_MIN_RESULTS` optionally sets the result threshold for `auto` mode (default 5). Set `MAKUSEARCH_API_KEY` before using ingestion and crawler endpoints. Send the same value in the `X-API-Key` header. Search and read endpoints are public in this initial version. Set `CRAWLER_SEED_URLS` to a comma-separated list of starting URLs to enable the background crawler. `CRAWLER_INTERVAL_SECONDS` controls the interval (300–86400 seconds, default 3600), and `CRAWLER_BATCH_SIZE` controls each batch (1–10, default 10). The worker discovers each seed's sitemap/feed/page links and processes a bounded batch at startup and on each interval.

Example:

```bash
curl "http://localhost:8000/api/v1/search?q=日本語"
curl -X POST "http://localhost:8000/api/v1/pages/fetch" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: your-secret-key" \
  -d '{"url":"https://example.com/"}'
```

## Railway

1. Create a Railway service from this GitHub repository.
2. Add a persistent volume mounted at `/data`.
3. Set `MAKUSEARCH_API_KEY` to a long random secret.
4. Optionally set `DATABASE_PATH=/data/makusearch.db`.
5. Deploy. Railway uses the Dockerfile and checks `/health`.

Use one running application replica while SQLite is the database. Back up the persistent volume regularly.

## Search behavior and limitations

The FTS5 trigram tokenizer is already enabled and supports substring matching for Japanese text without spaces. Trafilatura improves main-content extraction and is preferred when it returns a usable article body, even if that body is shorter than the raw page text. Lingua adds a language label and confidence to each indexed page, and datasketch flags likely near-duplicates for later review; near-duplicates remain searchable. Search ranking applies language relevance and content-quality adjustments, while multilingual navigation-heavy snippets from meta-search results are demoted rather than removed. When exact matching finds no results, search retries with individual character trigrams and ranks partial matches using title/description coverage, FTS5 relevance, and freshness. Snippets are generated around matching text. Queries shorter than three characters use a SQL `LIKE` fallback. This is not morphological analysis and does not provide synonym expansion.

The crawler currently supports seed registration, URL normalization and deduplication, queue states, leases, per-domain pacing, robots.txt retrieval and 24-hour caching, sitemap discovery, RSS/Atom feed parsing, and HTML link discovery. Scrapy is intentionally not installed in this phase: the existing crawler already implements these core controls, so Scrapy will be evaluated against it before any migration. Queued pages can be fetched and indexed in authenticated batches of up to 10 using `/api/v1/crawler/run`. When `CRAWLER_SEED_URLS` is configured, the API service starts a background worker that discovers each configured seed and processes a bounded batch at startup and on the configured interval. Manual discovery remains available through the authenticated API and is capped at 300 candidate URLs per request. It also does not yet include cross-domain canonical consolidation, advanced ranking, or multi-worker write coordination. Only explicitly submitted pages are fetched. Fetching is limited to HTML responses up to 2 MiB.

The URL fetcher performs public-IP checks before requests and after redirects. As with ordinary hostname-based HTTP clients, DNS rebinding cannot be eliminated completely without pinning the validated address at the connection layer; do not expose ingestion to untrusted callers until that is addressed.


## Search modes

- `internal` (default) searches only the local SQLite index and preserves the original API behavior.
- `meta` searches only the configured SearXNG instance. If SearXNG is unavailable or unconfigured, the API returns HTTP 502.
- `hybrid` interleaves local and SearXNG results, removes duplicate URLs, and records both sources when the same URL appears in both.
- `auto` searches the local index first and uses SearXNG when the local result count is below `AUTO_META_MIN_RESULTS`. If SearXNG fails, local results are still returned.

SearXNG is an optional external adapter, not the crawler or the source of truth for the local index. The JSON API must be enabled in the SearXNG configuration. External requests use a bounded timeout and do not follow redirects.
