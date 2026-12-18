# Practice Desk - document intelligence for accounting practices (UBI SDE take-home)

Multi-tenant (firm -> client workspace) app: upload PDF/PNG/JPEG, background extraction + indexing, inspect structured data,
ask evidence-backed questions with page-level citations. **Status: working prototype, tests pass (14/14). Not yet deployed - see "Not done".**

## Run locally
```
sudo apt-get install poppler-utils tesseract-ocr     # or use the Dockerfile
pip install -r requirements.txt
python wsgi.py                                       # http://localhost:8000  (seeds demo data on first start)
python -m pytest -q                                  # 14 repeatable checks (~40 s)
```
Demo logins, password `demo-pass-123`: `priya@sharma.example` (Firm A owner), `arjun@sharma.example` (Firm A accountant, Juniper + OCR Lab only),
`meera@sharma.example` (Firm A, Meridian only), `rohan@kaveri.example` (Firm B owner, Cedar Fulfilment). Sign-up creates a brand-new firm only.
Seeded workspaces start processing in the background at boot; use **Load demo fixture** in the UI for the remaining fixtures (text invoice, scanned PNG, rotated JPEG, corrupted PDF).

## Stack / tools disclosed
Python 3.12, Flask, SQLite (WAL + FTS5/BM25), poppler (`pdftotext -bbox`, `pdftoppm`), Tesseract OCR via pytesseract, Pillow, numpy.
**No LLM and no external API is used**: answers are extractive (structured fields + ranked clauses), so no secrets exist and nothing leaves the server.

## Input limits
PDF/PNG/JPEG only, detected by content bytes (not extension); 20 MB/file; 60 pages/PDF; 40 MP/image; 50 files per workspace. Violations return 415/413/409 with a clear message.
Corrupt-but-PDF-looking files are accepted (202) then fail in **extraction** with the reason shown.

## API contract (all routes require a session; see LLD/api.md)
`POST /api/clients/{cid}/documents` -> 202 + document id immediately; `GET .../documents` (status/stage/attempts); `GET .../documents/{id}/extraction`
(pages transcription, structured data, warnings = the JSON export); `GET .../export.json`; `POST .../chat`; `GET .../pages/{n}/image?bbox=` (citation target with highlight).

## Approach
* **Extraction**: text PDFs use exact word boxes from `pdftotext -bbox`; pages with <40 chars of embedded text (scans, handwritten pages) and images go to Tesseract at 200 dpi
  with orientation choice (0/90/180/270 scored) and deskew. Both produce lines -> column segments -> normalised bbox, so one downstream parser serves all inputs.
  Lines with OCR confidence < 70 are flagged `low_confidence_region` (this is how handwriting/ambiguous notes are represented: text kept as-read, marked untrusted, with bbox).
* **Invoices**: columns are located from the header row positions (no fixed template); parties from heading+column; each field/row stores page+bbox+anchor text.
  Totals are checked (rows vs page subtotal, rows vs net/subtotal, printed total vs subtotal+tax+charges) and mismatches are **reported, never corrected**. Missing values are `null`, not 0.
  GSTINs failing the 15-char format are flagged; an OCR look-alike suggestion (O/S->0/5) is shown but never applied.
* **Search**: clause/row-level chunks with parent section; SQLite FTS5 BM25 over the client's *Ready* documents, reranked by key-term coverage with small synonym groups;
  no-answer when best coverage < 60%. Compound questions are split per sub-question. Party/GSTIN questions are answered from structured fields and keep bill-to, seller, manufacturer and GST registrant separate.
* **Reuse**: answers are cached in-process, key = pipeline version | firm | client | scope | normalised query | workspace version (bumped in the same transaction that makes a document Ready/deleted). LRU 256 entries, TTL 10 min; authorisation runs before lookup.
* **Failure handling**: statuses Queued/Processing/Ready/Failed + stage (extraction/indexing). Transient errors retry with exponential backoff, max 3 attempts, resuming at the failed stage (extraction is checkpointed). Permanent errors fail immediately. Restart re-queues in-flight jobs; all state is in SQLite.
  Reproduce: UI "simulate" dropdown (transient extraction / index error, slow processing), or `pytest -k transient`.

## Evaluation (tests/test_practicedesk.py - all pass)
| # | Check | Expected | Observed |
|---|-------|----------|----------|
|1|Steel invoice (text PDF, 2 pages)|30 rows, total 112,406.80, all reconciliations OK|pass|
|2|Timber scan (OCR, skewed)|printed 273,877.48 kept; mismatch (+75.00) + GSTIN format warning raised|pass|
|3|Agreement clause not on opening pages|Schedule C, page 13, "14 calendar days"|pass|
|4|Unanswerable lease question|"Not found in the indexed documents"|pass|
|5|Steel question in Juniper vs Meridian|different suppliers; Meridian cites invoice and registration separately|pass|
|6|Dedupe|same bytes -> one record/one set of chunks; same name, new bytes -> new document|pass|
|7|Transient index error|retry resumes at indexing, ends Ready in 2 attempts|pass|
|8|Corrupted PDF + good file|bad -> Failed(extraction), 1 attempt; good -> Ready|pass|
|9|Validation|non-PDF 415, oversize 413|pass|
|10|Access control|same-firm unassigned 403; other-firm 404 on every route|pass|
|11|Signup isolation|new firm, no clients, other firm's workspace 404|pass|
|12|Cache|repeat = reuse; other workspace = different key; new Ready doc -> bypass|pass|
|13|Chat history|per user per client|pass|
|14|Firm B queries while Firm A job is processing|answered|pass|

## Known limitations / next step
* **Meridian manufacturer GSTIN is returned as `OS3DEMOX0105A1ZX` and flagged NEEDS REVIEW**: OCR misreads the registration's GSTIN (16 chars, fails format). I do not guess it. Next: re-OCR the field crop at higher DPI with a character whitelist.
* Handwriting is detected by OCR confidence only (Tesseract cannot read cursive reliably); the fully handwritten receiving register is mostly flagged for review, not transcribed.
* The 173-row GST register is indexed/searchable but not parsed into structured multi-tax rows (no spreadsheet import needed per brief).
* Retrieval is lexical (BM25 + coverage). The 30-day vs 14-day conflict view appears only when both clauses rank into the evidence set; next: dense embeddings + cross-encoder rerank.
* Cache is per-process (multi-instance deploys need Redis; correctness is preserved because the workspace version is read from the DB).

## Not done (honest status)
* **No live deployment and no GitHub push were done from the build environment (no network).** Dockerfile + `.env.example` are included; deploy to any free Docker host (Render/Fly/HF Spaces) and set `SECRET_KEY`.
* Commit SHA must be taken after you push.
