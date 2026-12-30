# SPEC-004 — Search the document store by meaning and by keyword

Standard: ADR-0004 — TDD + SDD (architecture-docs, `docs/architecture/decisions/ADR-0004-tdd-sdd-standard.md`).

## Document control

| Field | Value |
|---|---|
| Spec ID / version | SPEC-004 / 1.0 |
| Status | implemented on branch `feat/semantic-search`; not deployed (the migration and the first index wait for the owner) |
| Repository / path | bookchaowalit/platform-knowledge-api / `specs/004-semantic-search/spec.md` |
| Owner (maker) | Claude Code |
| Reviewer (checker) | Codex read-only review (Stop hook) |
| Approver | Owner (bookchaowalit) |
| Requirement links | owner goal 2026-12-15: one knowledge store every AI reads through MCP |
| Created | 2026-12-15 |

## 1. Problem and intent

- **Problem:** `knowledge.search` only matches catalog metadata (title, path, tags). An AI that
  asks a question in Thai or English cannot find the document that answers it unless it already
  knows the path, and nothing searches inside the stored documents.
- **Outcome:** one read-only call returns the documents that answer a question: path, title, a
  short matching passage and a score. It works for Thai and English, for exact names and ids,
  and for a question that shares no word with the answer.

## 2. Requirements

| ID | Requirement |
|---|---|
| R1 | No new paid service and no new system: the index lives in the store's own Postgres |
| R2 | Thai and English, and a question in one language can find a note in the other |
| R3 | Keyword and meaning together: exact names, ids and numbers must still be found |
| R4 | The index follows document changes: a write or delete updates it in the same transaction; a failure of the index never fails the write |
| R5 | Indexing is safe to run again and to interrupt; a full rebuild command exists |
| R6 | Read-only for readers: search needs `knowledge:read`; changing the index needs `knowledge:write` |
| R7 | Each result has path, title, heading, a passage of at most 320 characters, a score, and what matched |
| R8 | The existing routes and `knowledge.search` are unchanged; the service keeps working before the migration has run |
| R9 | Private documents: a reader of the space already reads them; search returns no more than `store/document` would |

## 3. Design

### 3.1 Choice and reason

**Hybrid search inside the existing Postgres (pgvector), with the text embedded on the caller's
side by a free local model.**

- *Where the index lives.* Two new tables beside `store_documents`. Neon has pgvector on the free
  plan, so there is no new database, no new plan and no second copy of the documents to keep in
  step. The alternative (a vector database or a search service) is a new system to run, back up
  and pay for.
- *Who embeds.* The API image is `python:3.12-slim` with the standard library only and runs on a
  small Railway instance. A model there would add about 1 GB of memory and a large image, or a
  paid embedding API. Instead the caller embeds: the MCP server (which already runs on the
  owner's WSL for every AI) embeds the question, and `scripts/store_index.py` embeds the
  documents on the same machine. The API only stores and compares vectors. A caller with no
  model still gets keyword search.
- *Why keyword too.* Vectors are weak on names, ids and numbers (`CT 110`, `SPEC-003`,
  a repository name). Keyword terms are made by the service itself on every write, so that half
  is always current and needs no model.
- *Thai keywords without a dictionary.* Thai has no spaces between words. Instead of shipping a
  word list, Thai runs are cut into overlapping pieces of three characters; Latin words and
  numbers are kept whole (lower case, NFKC). Terms are stored as 32-bit hashes in an `integer[]`
  column with a GIN index. Postgres full-text search was not used: it has no Thai configuration,
  and the `simple` one treats a whole Thai sentence as one word.
- *Model.* `intfloat/multilingual-e5-small` (MIT, 100 languages, 384 dimensions, about 470 MB,
  ONNX, pinned revision). On the WSL CPU: about 1 s to load, 4-6 ms a question, 64 chunks in
  1.8 s. On 12 made-up Thai/English questions with vectors alone it put the right note first
  10 times; `multilingual-e5-base` 7; `BAAI/bge-m3` 11 (1024 dimensions, 30 ms a question, more
  memory in every MCP process). The small model was chosen because keyword search covers part of
  the gap and every AI session loads its own copy. The model name and revision are stored with
  every vector, so another model can be added to `embedder.MODELS` later and the index rebuilt.

### 3.2 Data

```sql
CREATE EXTENSION IF NOT EXISTS vector;
store_chunks(space, path, seq, version, title, heading, body, tokens integer[], model text, embedding vector)
  PRIMARY KEY (space, path, seq), GIN (tokens)
store_index_state(space, path, version, chunker, chunks)  PRIMARY KEY (space, path)
```

The migration only adds (`CREATE ... IF NOT EXISTS`, grants to the runtime role); it drops and
rewrites nothing. A chunk counts only while its `version` equals the document's current version,
so an old chunk can never be returned. `embedding` has no fixed dimension and no ANN index: with
about 10-15 thousand chunks an exact scan takes a few milliseconds. Markdown and other text
documents are chunked by heading and paragraph (target 900 characters, at most 1,400, at most
200 chunks a document); binary documents are not indexed.

### 3.3 Search

1. Keyword: chunks that share terms with the question, scored by term rarity (each term once);
   a chunk must reach 25 % of the best possible score for the question.
2. Meaning (when the caller sent a vector): the 50 nearest chunks by cosine distance among chunks
   embedded with the same model.
3. The two lists are joined by reciprocal rank (k = 60); the score is scaled so that 1.0 means
   first in every list used. The best chunk of each document is returned, with a passage cut
   around the question's terms.

### 3.4 Interface

| Route | Scope | Purpose |
|---|---|---|
| `POST /api/v1/store/search?space=` | `knowledge:read` | body `{q, limit?, prefix?, embedding?, model?}` → `{space, mode: hybrid\|keyword, results: [{path, title, heading, passage, score, version, matched, similarity?}]}` |
| `GET /api/v1/store/index?space=[&model=]` | `knowledge:read` | counts: documents, indexed, chunks, embedded |
| `GET /api/v1/store/index/pending?space=&model=&limit=` | `knowledge:read` | chunks with no vector from that model |
| `PUT /api/v1/store/index/documents?space=&after=&limit=&rebuild=0\|1` | `knowledge:write` | chunk a page of documents that are not chunked (or all, with `rebuild=1`) |
| `PUT /api/v1/store/index/embeddings?space=` | `knowledge:write` | body `{model, items: [{path, version, seq, embedding}]}`; items for an old version are ignored |

Search is a POST because a vector does not fit a query string; it changes nothing. Before the
migration has run, these routes answer 503 `search_unavailable` and writes skip the index.

MCP: `knowledge.store.search` (read-only; `space`, `q`, `prefix`, `limit` default 8). It embeds
the question with the local model when the `embed` extra and the model files are there, never
downloads, and otherwise searches by keyword. `knowledge.search` is unchanged.

Settings: `KNOWLEDGE_STORE_INDEX_ON_WRITE` (service, default on), `KNOWLEDGE_EMBED_MODEL`
(caller, default the model above).

## 4. Acceptance criteria and tests

| ID | Criterion | Test |
|---|---|---|
| AC-01 | A Thai question finds the right note among made-up ones | `test_store_search.py` (memory and Postgres), `test_embedder.py` (real model) |
| AC-02 | A question in one language finds a note in the other | same |
| AC-03 | An exact name or id is found with no vector | `test_store_search.py` |
| AC-04 | A write updates the index at once; a delete removes the document from results | same |
| AC-05 | An old version's chunks and vectors are never returned or accepted | same |
| AC-06 | Rebuild and repeated runs give the same index | same, `test_search_http.py` |
| AC-07 | Scopes: read for search and status, write for index changes; invalid bodies are refused | `test_search_http.py` |
| AC-08 | The store works, and search answers 503, before the migration | `test_store_search.py` |
| AC-09 | The indexer chunks, embeds, resumes and reports what is left | `test_search_http.py` |
| AC-10 | The MCP tool is read-only, embeds locally and falls back to keyword | `test_mcp.py` |

`test_embedder.py` runs only where the model is already on the machine (CI skips it). The other
tests use a toy embedding with one axis per idea, so they need no model and no network.

## 5. Rollout (owner)

1. Merge. Run the additive migration with the owner database URL:
   `KNOWLEDGE_STORE_OWNER_DATABASE_URL=... uv run python scripts/store_migrate.py --runtime-role <role>`.
2. Deploy the service (README "Deploy").
3. On WSL, in the main clone (the MCP runs from it): `git pull`, `uv sync --frozen --all-extras`.
4. First index, per space: `uv run python scripts/store_index.py run --space knowledge-base`
   (downloads the model once, then prints counts; exit 0 when complete). Check with `status`.
5. Restart the AI sessions so the MCP lists `knowledge.store.search`.

Afterwards new and changed documents are keyword-searchable at once; their vectors arrive at the
next `store_index.py run`. A timer for that run is a follow-up.

## 6. Limits and risks

- A document changed since the last `run` is found by keyword only until the next run.
- Storage: about 5-8 kB a chunk with its indexes; roughly 60-120 MB for the two spaces today,
  inside Neon's free 0.5 GB but worth checking before the first index (`status` gives the counts).
- The small model misses some loosely worded cross-language questions (one of the probe
  questions); `bge-m3` is the upgrade path if that shows in use.
- Three-character Thai pieces match inside longer words, so a very short Thai query can return
  loosely related notes; the 25 % floor and the meaning list limit this.
