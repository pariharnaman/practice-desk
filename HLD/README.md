# HLD - Practice Desk

## System diagram (upload, processing, indexing, chat; firm/client boundaries)
```mermaid
flowchart LR
  subgraph Firm A tenant
    U1[Accountant / client user] -->|session| API
  end
  subgraph Firm B tenant
    U2[Accountant] -->|session| API
  end
  API[API: authN + firm check (404) + client assignment check (403)] -->|202 + doc id| DB[(SQLite -> Postgres: documents, pages, chunks, FTS)]
  API -->|raw bytes sha256| OBJ[(Object store: files/pages)]
  DB --> Q{{Queue = documents.status=queued}}
  Q -->|fair claim: fewest running per firm, cap per firm| W[Workers]
  W -->|bounded OCR slots| OCR[pdftotext / Tesseract]
  OCR --> W -->|pages + structured + warnings| DB
  W -->|one tx: chunks+FTS+status=ready+workspace_version++| DB
  API -->|chat: authZ first, then cache key firm|client|scope|query|ws_version| CACHE[(Result cache)]
  CACHE -->|miss| SEARCH[FTS5 BM25 on READY docs of client+firm only] --> DB
```
Every table row carries `firm_id` and `client_id`; every query filters on both; the URL client id is re-validated against the session's firm on each request.

## Production assumptions (stated, not measured)
* 3,000 accountants across ~600 firms; ~15% concurrently active at peak (450). 25,000 client workspaces.
* Inflow: 60,000 docs/day average (avg 4 pages), 5x burst in filing week (~3.5 docs/s). ~240k pages/day -> ~2.8 pages/s sustained, 14 pages/s burst.
* Query: 450 active users x 1 question/min = ~8 QPS peak; target p95 < 800 ms uncached, < 100 ms cached.

## What scales separately
API (stateless, CPU-light) / OCR workers (CPU heavy; ~4 s/page/core -> ~60 cores at burst, autoscaled on queue age) / index+search (Postgres FTS or OpenSearch, read replicas; per-tenant routing) / object storage / cache (Redis).
Text-layer PDFs bypass OCR entirely (cheap lane); only scanned pages consume OCR capacity (expensive lane, separate queue).

## Fairness and shared-resource limits (implemented in prototype: `core.claim`, `OCR_SLOTS`)
Claim picks the firm with the fewest running jobs, then oldest; a firm may hold at most `PER_FIRM_LIMIT` concurrent jobs; global `OCR_SLOTS` bound on heavy step.
Production: per-firm token bucket on pages/min plus weighted fair queuing by plan; per-firm queued-page quota with 429 backpressure.

## Signals
Queue depth and oldest-queued age per lane (alert if p95 age > 5 min); processing time per page; retry/failure rate by stage; OCR dependency latency/error rate (circuit breaker opens at >30% errors over 1 min);
search p50/p95, cache hit ratio, no-answer rate; DB lock wait.

## Dependency slow/unavailable
OCR down/slow: jobs stay Queued/retry with exponential backoff (max 3, then Failed with stage shown + manual retry); text PDFs continue; already-Ready docs stay searchable.
Model (if added later): answers degrade to extractive evidence-only (what the prototype already does).

## Storage, indexing, cost trade-offs
Originals in object storage (cheap, immutable, content-addressed); page images re-rendered lazily and cached; transcription+bboxes in DB (~20 KB/page, ~5 GB/day at 240k pages -> tier to cold storage after 90 days).
Lexical FTS is nearly free to run; dense embeddings add ~1 vector/chunk (~5 chunks/page) - defer until lexical recall proves insufficient. OCR is the dominant cost: avoid it when a text layer exists, run at 200 dpi, skip exact-duplicate bytes (sha256 per workspace).
