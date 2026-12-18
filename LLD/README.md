# LLD - Practice Desk

## Data model (SQLite; see `practicedesk/core.py` SCHEMA)
firms(id) 1-N users(role owner|admin|accountant|client) ; firms 1-N clients ; assignments(user_id, client_id) ;
documents(id, firm_id, client_id, filename, sha256, status, stage, stage_done, failed_stage, error, attempts, not_before, sim, UNIQUE(client_id, sha256)) ;
pages(doc_id, page_no, source text|ocr, rotation, lines_json[text,bbox,segments,conf]) ; extractions(doc_id, structured_json, warnings_json) ;
chunks(id, doc_id, client_id, firm_id, ord, page, section, clause, kind, text, bbox_json) + chunks_fts(text, section) ; workspace_state(client_id, version) ; chat_messages(user_id, client_id, firm_id, ...).

## Access checks (every route; `app.client_for` / `doc_for`)
1. Session user required (401). 2. client.firm_id must equal user.firm_id else **404** (no existence leak across firms). 3. owner/admin: any client of own firm; accountant/client: needs an `assignments` row else **403**.
4. Documents are always fetched with `id AND client_id AND firm_id`, so a document id from another workspace is 404 even for an owner. 5. Search/chat SQL always filters `c.client_id=? AND c.firm_id=? AND d.status='ready'`.
6. Signup always creates a new firm. Assign endpoint only accepts users of the caller's firm. Client users get one workspace.
Chat answers are stateless per question (no prior-turn context), history is keyed (user, client), so switching clients cannot leak context.

## API contracts
| Method/path | Request | Response |
|---|---|---|
|POST /api/signup, /api/login, /api/logout, GET /api/me| JSON | user, firm, accessible clients |
|POST /api/clients; POST /api/firm/members; POST /api/clients/{cid}/assign| owner/admin only | ids |
|POST /api/clients/{cid}/documents (multipart `files`, optional `simulate`)| up to many files | 202 `{documents:[{id,status,duplicate,accepted,error?}]}` |
|GET /api/clients/{cid}/documents | | `{workspace_version, documents:[{id,filename,status,stage,failure_in,attempts,error,page_count}]}` |
|POST .../documents/{id}/retry ; DELETE .../documents/{id} | | document |
|GET .../documents/{id}/extraction | | `{document, structured:{vendor,invoice_number,date,currency,line_items[{description,quantity,unit_price,amount,source{page,bbox,anchor}}],totals,reconciliation[]}, pages:[{page,source,transcription[{text,bbox,confidence}]}], warnings[{type,page,bbox,message}]}` |
|POST /api/clients/{cid}/chat `{question, document_id?}` | | `{status answered|not_found, answer, items[], evidence[{filename,page,section,passage,before,after,link,bbox}], conflicts[], cache{hit,key,workspace_version}}` |
|GET .../pages/{n}/image?bbox=x0,y0,x1,y1 | normalised 0..1 | PNG with highlight (citation target) |

## Job states and retry rules
```mermaid
stateDiagram-v2
  [*] --> Queued: upload accepted (id returned)
  Queued --> Processing: fair claim
  Processing --> Ready: extraction ok + index tx commits
  Processing --> Queued: transient error, attempts<3, backoff 1s,2s
  Processing --> Failed: permanent error, or attempts==3 (failed_stage recorded)
  Failed --> Queued: manual retry (attempts reset)
  Processing --> Queued: process restart (lease lost)
```
Idempotency: extraction replaces pages/extraction rows in one tx; `stage_done='extracted'` lets a retry resume at indexing; indexing purges the doc's chunks + FTS rows and re-inserts and flips to Ready in ONE tx,
so no partial index is visible and retries never duplicate hits. Dedupe: `UNIQUE(client_id, sha256)`; a concurrent identical upload hits IntegrityError and returns the existing record.
What survives restart: everything (SQLite WAL + files on disk). Lost: in-process cache only.

## Citation mapping
Text pages: `pdftotext -bbox` word boxes; scans: Tesseract word boxes (after rotation/deskew; the rotated page image is stored so boxes align). Words -> lines (y clustering) -> segments (x gap > 3% width) -> bbox normalised 0..1.
A chunk's bbox is the union of its lines; a structured field's bbox is its segment. Citation = {doc_id, page (1-based), bbox, anchor text}; link opens the page image with the box highlighted.

## Upload-to-search sequence
```mermaid
sequenceDiagram
  participant UI
  participant API
  participant DB
  participant Worker
  UI->>API: POST documents (file)
  API->>API: authZ (firm, client), validate, sha256
  API->>DB: insert Queued (or return existing duplicate)
  API-->>UI: 202 + doc id
  Worker->>DB: claim (fair) -> Processing
  Worker->>Worker: extract (text or OCR) + parse
  Worker->>DB: tx: pages + structured (stage_done=extracted)
  Worker->>DB: tx: chunks + FTS + Ready + workspace_version++
  UI->>API: POST chat (question)
  API->>API: authZ then cache key (..., workspace_version)
  API->>DB: FTS on Ready docs of this client/firm
  API-->>UI: answer + cited passages + page links
```
