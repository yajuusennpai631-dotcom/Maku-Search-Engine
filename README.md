# MakuSearch

A lightweight, self-hostable web-page index and search API designed for AI agents.

## Current capabilities

- Fetch a single public HTML page by URL and index it in SQLite.\n- Register crawler seed URLs in a deduplicated SQLite frontier.\n- Track crawl queue states, priorities, leases, and per-domain pacing.\n- Parse robots.txt rules through the crawler policy helper.
- Extract the page title, description, and readable body text.
- Search indexed pages with SQLite FTS5's trigram tokenizer.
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
- `GET /api/v1/search?q=キーワード&limit=10` — search indexed pages
- `POST /api/v1/pages/fetch` — fetch and index one URL (requires `X-API-Key`)
- `GET /api/v1/pages/{id}` — retrieve an indexed page
- `GET /api/v1/stats` — index and search counts\n- `POST /api/v1/crawler/seed` — enqueue a seed URL (requires `X-API-Key`)\n- `GET /api/v1/crawler/stats` — crawler queue statistics (requires `X-API-Key`)
- `GET /docs` — interactive API documentation

Set `MAKUSEARCH_API_KEY` before using the ingestion endpoint. Send the same value in the `X-API-Key` header. Search and read endpoints are public in this initial version.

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

The FTS5 trigram tokenizer supports substring matching, which is useful for Japanese text without spaces. Queries shorter than three characters use a slower SQL `LIKE` fallback. This is a first implementation, not a full Japanese morphological search engine.

The crawler foundation currently includes seed registration, URL normalization and deduplication, queue states, leases, per-domain pacing, and a robots.txt policy helper. Autonomous fetching, robots.txt retrieval/cache scheduling, sitemap/RSS discovery, link extraction, and automatic indexing are not yet implemented. It also does not yet include deduplication across different URLs, advanced ranking, or multi-worker write coordination. Only explicitly submitted pages are fetched. Fetching is limited to HTML responses up to 2 MiB.

The URL fetcher performs public-IP checks before requests and after redirects. As with ordinary hostname-based HTTP clients, DNS rebinding cannot be eliminated completely without pinning the validated address at the connection layer; do not expose ingestion to untrusted callers until that is addressed.
