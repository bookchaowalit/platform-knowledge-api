# platform-knowledge-api
Moved out of solo-empire `services/knowledge-api` on 2026-10-11 with its history (subtree split). Reads a generated document catalog JSON (`data/document-catalog.json`, configurable path via `KNOWLEDGE_API_CATALOG_PATH`). `vendor/service-auth` is a vendored copy of `bookchaowalit/platform-auth-sdk`.

**Ownership.** The real catalog is private document metadata and is **not in git**: architecture-docs generates it (`task docs:catalog` there) and [scripts/deploy_catalog.py](scripts/deploy_catalog.py) stages it as `data/document-catalog.json` of a local checkout and deploys it (see [Deploy](#deploy)). To self-host, copy `data/document-catalog.example.json` to `data/document-catalog.json` (or point `KNOWLEDGE_API_CATALOG_PATH` at your own catalog). Check its shape with:

```bash
python3 scripts/validate_catalog.py             # schema_version, non-empty documents, unique paths
```

Test: `uv sync --frozen --all-extras && uv run pytest -q` (lint, types and coverage: see [Run and verify](#run-and-verify))

---

# Solo Empire Knowledge API

Independently runnable service for the Knowledge app. The catalog routes read only the
generated document catalog (metadata); the document store routes (SPEC-002, below) hold
document bodies in Postgres. It never opens SQLite, raw lake objects or nested
repositories. Everything is owner-private, not public data.

## Run and verify

From this repository root. The catalog is produced outside this repository. This repo ships a snapshot at
`data/document-catalog.json` (default); replace it with a freshly generated file, or point
`KNOWLEDGE_API_CATALOG_PATH` (or `--catalog`) at any other path:

```bash
uv sync --frozen --all-extras          # dependencies from uv.lock (vendor/service-auth is a path source)
KNOWLEDGE_API_CATALOG_PATH=/path/to/document-catalog.json uv run python server.py
uvx ruff@0.17.1 check . && uvx ruff@0.17.1 format --check .
uv run mypy .                           # strict on server.py, _sentry.py, knowledge_mcp.py, scripts/
uv run pytest -q --cov                  # CI gates total coverage (see .github/workflows/ci.yml)
```

The listener defaults to `127.0.0.1:3430`. Configure `KNOWLEDGE_API_HOST`,
`KNOWLEDGE_API_PORT`, or `KNOWLEDGE_API_CATALOG_PATH` as needed. `--catalog`
accepts an isolated test catalog. No database migration or ingestion is needed.
Refresh the catalog explicitly after source changes; file mtime triggers reload.

**Live store overlay.** When the document store is configured, the catalog routes merge it
over the generated catalog for each store space with a catalog prefix (today only
`knowledge-base` -> `knowledge-base/`, table `STORE_CATALOG_PREFIXES` in
[catalog_overlay.py](catalog_overlay.py)): documents added through the store are found at once,
deleted ones drop out, and changed ones get fresh metadata, derived from frontmatter and the
first heading with the generator's rules and privacy filters. The overlay refreshes at most every
`KNOWLEDGE_CATALOG_STORE_REFRESH_SECONDS` (default 60) and right after a write through this API;
it reads a document again only when its sha256 changed. If the store fails, the last good merge
(or the generated catalog alone) is served. `catalog.live_store` reports the spaces, the last
refresh and the store revision; `catalog.revision` stays the generated file's hash, which
`scripts/deploy_catalog.py` verifies.
Catalog replacement should be atomic. A request uses one consistent snapshot.

## Document store (SPEC-002)

Since 2026-11-03 this service also **stores documents themselves**, so content can leave
Git (owner decision: repositories keep code and the registry; content lives on hosted
services). The catalog routes above are unchanged; the store has its own routes:

| Route | Scope | Purpose |
|---|---|---|
| `GET /api/v1/store/documents?space=&prefix=&limit=&offset=` | `knowledge:read` | list metadata (no bodies) |
| `GET /api/v1/store/document?space=&path=[&version=]` | `knowledge:read` | content as `content` (UTF-8) or `content_base64` |
| `GET /api/v1/store/history?space=&path=` | `knowledge:read` | every version, deletes included |
| `PUT /api/v1/store/document?space=&path=` | `knowledge:write` | JSON `{content \| content_base64, media_type?, visibility?, if_version?}` |
| `DELETE /api/v1/store/document?space=&path=[&if_version=]` | `knowledge:write` | delete; history is kept |

- Every write adds a version; nothing is overwritten in place. `if_version: 0` creates only,
  `if_version: N` updates only version N (else 409 `version_conflict`). An identical write is a no-op.
- Paths are relative and checked before storage: no traversal, no `.git/`, `.ssh/`, `.env*`,
  `*.pem`, `*.key`. A document is at most 10 MiB, a request at most 16 MiB.
- Storage is Postgres (`KNOWLEDGE_STORE_DATABASE_URL`, runtime role with data grants only;
  `KNOWLEDGE_STORE_SPACES`, default `knowledge-base`). Without a URL the routes answer 503
  `store_unavailable` and probes report `store: disabled`. Monitor `GET /ready/store` for
  document storage. It requires both scoped JWT policies and a PostgreSQL probe of the
  document, version and outbox schema and runtime permissions. The probe plans the actual
  document upsert and outbox insert to check their conflict indexes. It uses a read-only
  transaction, reads no document rows, and executes no writes. `GET /ready` gates catalog
  deployment on the catalog and read authorization and reports the same store state for
  diagnostics.
- Events (SPEC-003): each write that adds a version also records a `knowledge.document.*` event in
  `store_outbox` (same transaction); `.github/workflows/relay-outbox.yml` publishes them hourly to
  Kafka `platform.events.v1`. Private events carry only an HMAC path key (`KNOWLEDGE_EVENT_KEY`).
- Create or update the tables with the owner role:
  `KNOWLEDGE_STORE_OWNER_DATABASE_URL=... uv run python scripts/store_migrate.py --runtime-role <role>`.
- Move a directory in, prove parity, or take a snapshot out (tokens minted like the MCP's):

```bash
uv run python scripts/store_sync.py push   --root ../knowledge-base --include diary/entries
uv run python scripts/store_sync.py verify --root ../knowledge-base --include diary/entries
uv run python scripts/store_sync.py pull   --out /tmp/knowledge-base-snapshot
# refresh an earlier snapshot: unchanged documents (SHA-256 match) are copied, not fetched
uv run python scripts/store_sync.py pull   --out /tmp/kb-new --reuse /tmp/knowledge-base-snapshot
# A mirror of a Git checkout (architecture-docs CI does this on every push to main):
uv run python scripts/store_sync.py push --space architecture-docs --root ../architecture-docs --prune
# Edit one large document without passing it through an agent: get, edit locally, put back
uv run python scripts/store_sync.py get --path registries/artifact-hub.json --out /tmp/hub.json
uv run python scripts/store_sync.py put --path registries/artifact-hub.json --file /tmp/hub.json --if-version 7
```

`get` prints the version it saved (the file is mode 0600); `put` needs that version as
`--if-version` (0 creates only) and is refused with 409 if someone wrote since; an existing
document keeps its media type unless `--media-type` is given. The source file must be a regular
file whose path has no hidden, env-file or secret-looking name (`.config/`, `client.env`, `*.pem`).
Outside the MCP the token issuer `SOLO_WEB_PUBLIC_ORIGIN` comes from the environment or, if unset,
from `client.env` (read as data, mode 0600 required).

`--prune` deletes store documents that are no longer in the source, before it writes, so a
file that became a folder frees its name; deleted versions stay in the history.

Past chats from the ChatGPT and Claude.ai apps come in with `scripts/chat_import.py`, from the
data export either app sends (the zip as it is, its folder, or one `conversations.json`;
ChatGPT's `conversations-NNN.json` shards too):

```bash
uv run python scripts/chat_import.py ~/Downloads/export.zip --dry-run   # counts and paths, writes nothing
uv run python scripts/chat_import.py ~/Downloads/export.zip
```

Each conversation becomes one Markdown document,
`sessions/imported/<provider>/<yyyy>/<yyyy-mm-dd>-<slug>-<key>.md` (`<key>` is a short hash of the
conversation id), with front matter (provider, conversation id, title, created, updated, message
count, export file and its sha256). ChatGPT threads follow the branch the app shows; private
reasoning, tool calls and tool output are left out (`--with-tools` keeps the last two). A second
run writes only what changed, with `if_version`, and finds a renamed conversation by its key, so
there is never a duplicate. A message that names a secret and gives it
(`password: ...`, `api_key = ...`) is withheld whole, also when it was harmless; text that looks like a key or token is replaced by `<hidden>` (the rules of the hub's session diary, which also hide long runs of letters mixed with
digits), and a conversation that names the company is left out and only counted
(`--skip-pattern REGEX` leaves more out). No message text is printed.

`knowledge.search` over the MCP answers with the matching documents only (`overview: true` adds the counts
of the whole catalog, about 9 kB). The HTTP route is unchanged.

The MCP adds `knowledge.store.list`, `.get`, `.history`, `.put` and `.delete`. Writes are
off unless the MCP registration sets `KNOWLEDGE_MCP_WRITE=1`; they then mint a separate
`knowledge:write` token. An agent can only write private documents (publishing is an owner
step) and must pass the `if_version` it read to delete. `knowledge.store.delete` first asks the person
(a form naming the space, path and version; platform-cellkit SPEC-003): `EMPIRE_MCP_CONFIRM=ask` (default; a client
without forms deletes as before), `require` (refuse such a client) or `off`. Each question can be
answered once: a confirmed answer echoed again in `requestState` (for example after a `503`) is refused with
`cancelled: confirmation already used` before the API is called, so the person is asked again. The API also never
deletes twice: a delete adds a tombstone version, so a repeat gets `404` while the document stays deleted and `409`
once it was written again. Paths the store refuses (`notes//a.md`, `.env`) are rejected before any question, and the
form shows invisible, right-to-left and private-use characters as fixed-width `\uXXXX` / `\UXXXXXXXX` escapes. Tests run the store contract against an in-memory store and a
real Postgres (embedded `pgserver`, or `KNOWLEDGE_STORE_TEST_DATABASE_URL`).

## Search by meaning and keyword (SPEC-004)

Ask a question in Thai or English and get the documents that answer it. The index lives in the
store's own Postgres (pgvector); keyword terms are made by the service on every write, and
vectors are made on the caller's side by a free local model, so the API image carries no model
and there is no paid service. Design and reasons: [specs/004-semantic-search/spec.md](specs/004-semantic-search/spec.md).

| Route | Scope | Purpose |
|---|---|---|
| `POST /api/v1/store/search?space=` | `knowledge:read` | JSON `{q, limit?, prefix?, embedding?, model?}` → `results` with `path`, `title`, `heading`, `passage`, `score`, `matched`; `mode` is `hybrid` or `keyword` |
| `GET /api/v1/store/index?space=[&model=]` | `knowledge:read` | index counts |
| `GET /api/v1/store/index/pending?space=&model=&limit=` | `knowledge:read` | chunks with no vector from that model |
| `PUT /api/v1/store/index/documents?space=&after=&limit=&rebuild=` | `knowledge:write` | chunk documents that are not chunked yet (all with `rebuild=1`) |
| `PUT /api/v1/store/index/embeddings?space=` | `knowledge:write` | store vectors `{model, items: [{path, version, seq, embedding}]}` |

- The MCP tool is `knowledge.store.search` (read-only). It embeds the question locally when the
  `embed` extra and the model are on the machine, else it searches by keyword only.
- A write or delete updates the keyword index in the same transaction (a failure there never
  fails the write; `KNOWLEDGE_STORE_INDEX_ON_WRITE=0` turns it off). Vectors follow at the next
  indexer run. Until the migration has run, search answers 503 `search_unavailable`.
- Build and refresh the index from the owner's machine (safe to run again or interrupt):

```bash
uv sync --frozen --all-extras                                       # the embed extra: onnxruntime, tokenizers
uv run python scripts/store_index.py run --space knowledge-base     # what changed; first run downloads the model (about 470 MB)
uv run python scripts/store_index.py status --space knowledge-base
uv run python scripts/store_index.py rebuild --space knowledge-base # everything, from scratch
uv run python scripts/store_index.py search "สำรองข้อมูลไว้ที่ไหน"
```

- The model is `intfloat/multilingual-e5-small` at a pinned revision (`embedder.py`;
  `KNOWLEDGE_EMBED_MODEL` picks another entry of `embedder.MODELS`). Its name is stored with
  each vector; after a change of model, run `rebuild`.

## Boundary and authentication

- `GET /health` is public liveness, not catalog readiness. Its `commit` is the Git commit the
  running build was made from (see [Deploy](#deploy)).
- Knowledge endpoints require scoped JWT authorization in production. Static
  `KNOWLEDGE_API_TOKEN` is supported only in local development.
- The default host is loopback. A non-loopback host requires valid scoped JWT
  configuration and forces production authorization. Metadata belongs to the
  single allowed owner; this pilot does not grant multi-tenant access.
- `KNOWLEDGE_API_CORS_ORIGINS` is an exact comma-separated origin allowlist.
  Browser use normally goes through the frontend's same-origin proxy.
- Responses are `no-store`. Request logging is disabled. Do not place tokens
  in URLs, source files, or tracked configuration.
- Arbitrary files, document bodies, private source records, and external
  canonical URLs are not returned. Parent/related references resolve only to
  paths in the curated catalog. This is not a full Markdown link graph.
- Catalog limits: 20 MiB, 20,000 records, page size 1–100, offset 0–5,000.
  Related and child paths are each capped at 20; detail neighbors at 40.

See the versioned [response contract](contracts/knowledge.v1.md) and its
machine-readable [JSON Schema](contracts/knowledge.v1.json).

This repository is the standalone home of the knowledge API (moved out of solo-empire 2026-10-11).

## Deploy

The repository root is the Docker build context (service + `vendor/service-auth` + the `data/` catalog snapshot).

```bash
docker build -t solo-knowledge-api .
railway up --ci --no-gitignore --service solo-knowledge-api   # uploads the git-ignored catalog; .railwayignore keeps the rest out
```

The service is not on CD (a push does not deploy) because the catalog is never in git.
Refresh and deploy it with one command, which stops at the first failed step. Run it with
`uv run` after `uv sync --frozen --extra mcp`: the live check reuses the MCP's URL policy and
JWT minting (httpx, mcp, PyJWT, cryptography), and a plain `uv sync` stops with that hint:

```bash
export SOLO_ARCHITECTURE_DOCS_ROOT=/path/to/architecture-docs
export SOLO_ARCHITECTURE_TOOLS=/path/to/platform-ops-cli/architecture   # default: the sibling ops-cli clone
export EMPIRE_KNOWLEDGE_API=https://<api-host> SOLO_WEB_PUBLIC_ORIGIN=https://<solo-web-host>
export KNOWLEDGE_API_RAILWAY_PROJECT=<project-id>   # omit in a railway-linked checkout
uv run python scripts/deploy_catalog.py --dry-run   # freshness + validate + stage only
uv run python scripts/deploy_catalog.py             # ...then railway up and live verification
```

Steps: the generator check (`scripts/document_catalog.py --check`, from platform-ops-cli/architecture
since architecture-docs SPEC-001 moved the tooling there; a tree that still has its own `scripts/` uses that) must pass;
the source is validated and staged atomically; `railway up --ci --no-gitignore` uploads it; the
script waits for `/ready` 200 and then requires the live `catalog.revision` (read with a JWT minted
like the MCP's, see [MCP server](#mcp-server-knowledge-mcp)) to equal the staged snapshot's SHA-256.
`--source FILE` deploys another catalog (no generator check); `--no-freshness-check` skips it.
The generator runs on python3 from PATH outside this repository's virtualenv, because its
output differs between Python versions; set `SOLO_ARCHITECTURE_DOCS_PYTHON` to pin another.
Environment and service default to `production` / `solo-knowledge-api`
(`KNOWLEDGE_API_RAILWAY_ENVIRONMENT`, `KNOWLEDGE_API_RAILWAY_SERVICE`). `--url` must pass the same https-only check as
`EMPIRE_KNOWLEDGE_API`, and requests never follow redirects, so the token stays on that host.
Nothing secret is printed.

`GET /health` answers `commit`: the checkout's commit, which the script uploads as `data/commit.txt`
(git-ignored, removed after the upload). `-dirty` after it means the checkout had uncommitted
changes. It is `null` when unknown, as after a manual `railway up` or `docker build`.

The image contains the declared catalog snapshot, service code and auth library;
no document bodies or root repository mount. Its source path is explicitly
`/app/data/document-catalog.json`. Local runs default to `data/document-catalog.json`;
`KNOWLEDGE_API_CATALOG_PATH` or `--catalog` overrides it. URL sources are not implemented.
See [service.yaml](service.yaml). Target assignment and live deployment remain pending.

## Scoped authorization and readiness

[Railway configuration](.railway/railway.ts) selects the Dockerfile and `/ready`
health check (30 seconds), with at most 3 restarts after failure. It declares
no region, resources, runtime secret values, or existing cloud deployment.

Railway variable `SENTRY_DSN` turns on error reporting (unset = off, see [_sentry.py](_sentry.py)).

Configure `KNOWLEDGE_API_AUTH_ISSUER` with the exact HTTPS origin of Solo Web,
`KNOWLEDGE_API_AUTH_PUBLIC_KEY` with its PEM RSA public key (at least 2048 bits),
and `KNOWLEDGE_API_AUTH_SUBJECTS` with the comma-separated allowed OIDC owner
subjects. See [.env.example](.env.example); provide configuration at runtime.
The signing private key belongs only to Solo Web and is never copied to this image.
Optional `KNOWLEDGE_API_AUTH_EXTRA_PUBLIC_KEY` adds one more trusted PEM RSA key
(at least 2048 bits) for the local MCP below, so it never needs Solo Web's key.
Tokens signed by it pass exactly the same issuer, audience, subject, tenant,
scope and time checks. An invalid extra key fails closed (`/ready` 503).

These read keys never sign writes. `KNOWLEDGE_API_AUTH_WRITE_KEYS` lists the writer keys,
each as a `spaces=` line (comma-separated store spaces, or `*` for every configured space)
followed by that writer's PEM public key, for example `spaces=*` + the MCP key and
`spaces=architecture-docs` + the architecture-docs mirror key. A `knowledge:write` token
passes only when one of these keys signed it and the request's `space` is one it may write
(else `403 forbidden`). Unset, or any malformed block, turns every write off with
`503 writes_disabled` (reads are unaffected); only a local development fixture without JWT
configuration still writes with its static token.

At startup the service prints `store writes: enabled (N writer key(s))` or why writes are disabled, and `GET /ready/store` answers 503 without writer keys. Check both after a deploy: on 2026-12-18 the first image built since 2026-11-04 shipped this rule to a service without `KNOWLEDGE_API_AUTH_WRITE_KEYS`, and every PUT answered `503 writes_disabled` while `/ready` stayed 200.

Reads require an RS256 JWT: `iss` matches that origin, `aud=knowledge-api`,
`sub` is allowed, `tenant_id=owner`, `scope=knowledge:read`, and
`iat`, `nbf`, `exp`, `jti` are required. Lifetime is at most 120 seconds
with 5 seconds clock leeway. The verifier uses only the configured local key
and rejects remote key headers. Key rotation replaces the configured public
key and restarts the service; old signatures then fail. Missing configuration
returns `503 reads_disabled`; invalid tokens return `401 unauthorized`;
a valid token for another owner/tenant/scope returns `403 forbidden`.
Production never accepts `KNOWLEDGE_API_TOKEN`. Partial JWT configuration
fails closed even in development.

`GET /health` is public liveness. `GET /ready` returns 200 only when the
source snapshot parses and JWT configuration is valid; otherwise it returns
503 with safe source/auth states. A local fixture with auth disabled reports
`auth=development`, not deployment readiness. Metadata contains a SHA-256
`revision` of its source snapshot and preserves its original dates.
Atomic source replacement triggers reload. This does not assert provider
freshness or a live deployment.

The listener accepts PaaS `PORT`; explicit `KNOWLEDGE_API_PORT` or `--port`
takes precedence. Package installation is required; no sibling source-path
injection is used at runtime.

## MCP server (`knowledge-mcp`)

`knowledge_mcp.py` is this service's MCP server (stdio). It is read-only: `knowledge.search` (text, root area, type, status, tag; paged) and `knowledge.document.get` (one document's metadata and neighbours). `knowledge.store.search` (SPEC-004) searches inside the stored documents by meaning and keyword. Every tool is one HTTP call to the
deployed or local API; there is no file or database access, no tool takes an identity argument (actor, workspace,
tenant, token, ...), unknown arguments are rejected before any HTTP call, and errors are a fixed message from the HTTP
status (for example `403: forbidden`), never upstream text.

**Auth (backend auth is unchanged).** The API accepts only a 120-second RS256 service JWT from Solo Web
(`aud=knowledge-api`, `scope=knowledge:read`, `tenant_id=owner`, allowlisted owner `sub`). For local use the MCP mints that same
token itself, per call, as the Solo Web BFF does: it reads Solo Web's signing key and the owner subject from files
(never printed or returned), signs a 60-second token fixed to this service's audience and scope, and sends it as the
bearer. No tool argument can change the subject, audience or scope.

The key file is the MCP's own key, not Solo Web's: its public half is set as
`KNOWLEDGE_API_AUTH_EXTRA_PUBLIC_KEY` on the API (and, for writes, in a `spaces=*` block of
`KNOWLEDGE_API_AUTH_WRITE_KEYS`), and the private half lives in
Infisical `/knowledge-mcp` and in `~/.config/solo-web/service-private.pem`.
Revoke it by unsetting that variable; Solo Web is not affected.

| Variable | Meaning |
|---|---|
| `EMPIRE_KNOWLEDGE_API` | API base URL (env, else `~/.config/empire-platform/client.env`); https, http only on loopback |
| `SOLO_WEB_PUBLIC_ORIGIN` | the JWT issuer: Solo Web's public https origin (not a secret) |
| `SOLO_WEB_SERVICE_KEY_FILE` | default `~/.config/solo-web/service-private.pem`, mode 600 |
| `SOLO_WEB_OWNER_SUBJECTS_FILE` | default `~/.config/solo-web/owner-subjects.txt`, mode 600; the first subject is used |
| `EMPIRE_TOKEN` | optional ready service JWT; used instead of minting (the key is then not read) |

Trade-off: the MCP key is trusted only by this API, but anyone holding it can read the owner's catalog metadata, so
keep it mode 600 on the owner's machine. A narrower alternative, if the key must not sit beside agents, is a Solo Web owner-session
endpoint that issues a per-service token; set `EMPIRE_TOKEN` from it and the key is never read.

Run: `uv sync --frozen --all-extras`, then `.venv/bin/knowledge-mcp` (see `.mcp.json`).
Tests: `.venv/bin/pytest tests/test_mcp.py` (fake HTTP transport and a throwaway key; the minted token is checked with
the vendored `service_auth` verifier the API uses).
