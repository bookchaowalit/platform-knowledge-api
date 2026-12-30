"""Hosted document store (SPEC-002): document bodies with full version history.

Each space (for example ``knowledge-base``) holds documents by relative path. Every write
and delete adds a version row, so nothing is ever overwritten in place. Two
implementations share one contract: ``PostgresStore`` for the service and ``MemoryStore``
for tests and local development. Paths are checked here, before any storage call, so
neither implementation can store a traversing or secret-looking path.

Search (SPEC-004): every write also cuts a text document into chunks with keyword terms
(``search_index``), in the same transaction, so keyword search follows each version at
once. Embedding vectors are made outside the service and added to those chunks later.
"""

from __future__ import annotations

import base64
import builtins
import hashlib
import math
import mimetypes
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from threading import RLock
from time import monotonic
from typing import Any, Protocol

import search_index as si
from outbox import OUTBOX_INSERT_SQL, OUTBOX_SQL, document_event, enqueue

MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
MAX_SEGMENT_BYTES = 255
MAX_PATH_LENGTH = 500
MAX_LIST_LIMIT = 1000
MAX_INDEX_BATCH = 200
MAX_EMBED_BATCH = 256
# How long a missing search index is remembered before the tables are looked for again.
INDEX_RECHECK_SECONDS = 60.0
VISIBILITIES = frozenset({"private", "public"})
MEDIA_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*$")
SPACE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
# Directory or file names that look like credentials or repository internals are refused,
# so a careless sync can never upload them.
FORBIDDEN_SEGMENTS = frozenset({".git", ".ssh", ".gnupg", ".aws"})
# Every .env* name (.env, .env.local, .envrc, .env-prod, ...) is refused.
FORBIDDEN_NAME_RE = re.compile(r"^(\.env.*|.*\.(pem|key|p12|pfx))$", re.IGNORECASE)
TEXT_MEDIA = {
    ".md": "text/markdown",
    ".mdx": "text/markdown",
    ".csv": "text/csv",
    ".json": "application/json",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".py": "text/x-python",
    ".ts": "text/plain",
    ".log": "text/plain",
    ".txt": "text/plain",
    ".svg": "image/svg+xml",
}


class StoreError(Exception):
    """An expected store failure with a safe public message (never a path or body)."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


@dataclass(frozen=True)
class DocumentMeta:
    path: str
    sha256: str
    size: int
    media_type: str
    visibility: str
    version: int
    updated_at: datetime
    deleted: bool = False

    def to_payload(self, *, with_deleted: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "path": self.path,
            "sha256": self.sha256,
            "size": self.size,
            "media_type": self.media_type,
            "visibility": self.visibility,
            "version": self.version,
            "updated_at": self.updated_at.astimezone(UTC)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z"),
        }
        if with_deleted:
            payload["deleted"] = self.deleted
        return payload


@dataclass(frozen=True)
class Document:
    meta: DocumentMeta
    content: bytes = field(repr=False)

    def to_payload(self) -> dict[str, Any]:
        payload = self.meta.to_payload()
        if is_text(self.meta.media_type, self.content):
            payload["encoding"] = "utf-8"
            payload["content"] = self.content.decode("utf-8")
        else:
            payload["encoding"] = "base64"
            payload["content_base64"] = base64.b64encode(self.content).decode("ascii")
        return payload


@dataclass(frozen=True)
class WriteResult:
    meta: DocumentMeta
    changed: bool


@dataclass(frozen=True)
class Page:
    documents: list[DocumentMeta]
    total: int


@dataclass(frozen=True)
class SearchHit:
    path: str
    title: str
    heading: str
    passage: str
    score: float
    version: int
    matched: tuple[str, ...]
    similarity: float | None = None

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "path": self.path,
            "title": self.title,
            "heading": self.heading,
            "passage": self.passage,
            "score": self.score,
            "version": self.version,
            "matched": list(self.matched),
        }
        if self.similarity is not None:
            payload["similarity"] = round(self.similarity, 4)
        return payload


@dataclass(frozen=True)
class SearchResult:
    hits: list[SearchHit]
    mode: str  # "hybrid" when the query vector was used, else "keyword"


@dataclass(frozen=True)
class IndexStatus:
    documents: int
    indexed_documents: int
    chunks: int
    embedded_chunks: int

    def to_payload(self) -> dict[str, int]:
        return {
            "documents": self.documents,
            "indexed_documents": self.indexed_documents,
            "chunks": self.chunks,
            "embedded_chunks": self.embedded_chunks,
        }


@dataclass(frozen=True)
class PendingChunk:
    path: str
    version: int
    seq: int
    text: str

    def to_payload(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "version": self.version,
            "seq": self.seq,
            "text": self.text,
        }


@dataclass(frozen=True)
class ChunkEmbedding:
    path: str
    version: int
    seq: int
    embedding: tuple[float, ...]


@dataclass(frozen=True)
class IndexRow:
    seq: int
    title: str
    heading: str
    body: str
    tokens: tuple[int, ...]


class Store(Protocol):
    def list(
        self,
        space: str,
        *,
        prefix: str = "",
        limit: int = 100,
        offset: int = 0,
        after: str = "",
    ) -> Page: ...

    def get(self, space: str, path: str, *, version: int | None = None) -> Document: ...

    def history(self, space: str, path: str) -> builtins.list[DocumentMeta]: ...

    def put(
        self,
        space: str,
        path: str,
        content: bytes,
        *,
        media_type: str | None = None,
        visibility: str = "private",
        if_version: int | None = None,
    ) -> WriteResult: ...

    def delete(
        self, space: str, path: str, *, if_version: int | None = None
    ) -> DocumentMeta: ...

    def ping(self) -> None: ...

    def search(
        self,
        space: str,
        query: str,
        *,
        embedding: Sequence[float] | None = None,
        model: str | None = None,
        prefix: str = "",
        limit: int = 10,
    ) -> SearchResult: ...

    def index_status(self, space: str, *, model: str | None = None) -> IndexStatus: ...

    def index_documents(
        self, space: str, *, after: str = "", limit: int = 50, rebuild: bool = False
    ) -> tuple[int, str | None]: ...

    def index_pending(
        self, space: str, model: str, *, limit: int = 64
    ) -> builtins.list[PendingChunk]: ...

    def index_embed(
        self, space: str, model: str, items: Sequence[ChunkEmbedding]
    ) -> int: ...


def is_text(media_type: str, content: bytes) -> bool:
    textual = media_type.startswith("text/") or media_type in {
        "application/json",
        "application/yaml",
        "image/svg+xml",
    }
    if not textual:
        return False
    try:
        content.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def guess_media_type(path: str) -> str:
    suffix = "." + path.rsplit(".", 1)[-1].lower() if "." in path else ""
    return (
        TEXT_MEDIA.get(suffix)
        or mimetypes.guess_type(path)[0]
        or "application/octet-stream"
    )


def check_path(path: str) -> str:
    invalid = StoreError(400, "invalid_path", "path is not a valid document path")
    if (
        not isinstance(path, str)
        or not 0 < len(path) <= MAX_PATH_LENGTH
        or path.startswith("/")
        or path.endswith("/")
        or "\\" in path
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in path)
    ):
        raise invalid
    segments = path.split("/")
    for segment in segments:
        # Secret-looking names are refused at every level (a .env/ or keys.pem/ folder too).
        if (
            segment in {"", ".", ".."}
            # A pulled snapshot writes each segment as a file name: 255 bytes is the limit.
            or len(segment.encode("utf-8")) > MAX_SEGMENT_BYTES
            or segment.lower() in FORBIDDEN_SEGMENTS
            or FORBIDDEN_NAME_RE.match(segment)
        ):
            raise invalid
    return path


def check_prefix(prefix: str) -> str:
    if prefix == "":
        return prefix
    probe = prefix.removesuffix("/")
    check_path(probe)
    return prefix


def check_after(after: str) -> None:
    """A keyset cursor is the last path of the previous page."""
    if after:
        check_path(after)


def check_page(limit: int, offset: int) -> None:
    if not 1 <= limit <= MAX_LIST_LIMIT:
        raise StoreError(400, "invalid_limit", "limit must be between 1 and 1000")
    if offset < 0:
        raise StoreError(400, "invalid_offset", "offset must not be negative")


def check_write(
    content: bytes, media_type: str | None, visibility: str, path: str
) -> str:
    if len(content) > MAX_DOCUMENT_BYTES:
        raise StoreError(413, "document_too_large", "document is larger than 10 MiB")
    if visibility not in VISIBILITIES:
        raise StoreError(400, "invalid_visibility", "visibility is private or public")
    resolved = media_type or guess_media_type(path)
    if not MEDIA_TYPE_RE.fullmatch(resolved) or len(resolved) > 100:
        raise StoreError(400, "invalid_media_type", "media_type is not valid")
    return resolved


def check_if_version(if_version: int | None) -> None:
    if if_version is not None and (
        isinstance(if_version, bool)
        or not isinstance(if_version, int)
        or if_version < 0
    ):
        raise StoreError(400, "invalid_if_version", "if_version must be 0 or more")


def check_query(query: str) -> str:
    if not isinstance(query, str) or not 0 < len(query.strip()) <= si.MAX_QUERY_LENGTH:
        raise StoreError(400, "invalid_query", "q must be 1 to 500 characters")
    return query.strip()


def check_search_limit(limit: int) -> None:
    if isinstance(limit, bool) or not 1 <= limit <= si.MAX_SEARCH_LIMIT:
        raise StoreError(400, "invalid_limit", "limit must be between 1 and 50")


def check_batch(limit: int, maximum: int) -> None:
    if isinstance(limit, bool) or not 1 <= limit <= maximum:
        raise StoreError(400, "invalid_limit", f"limit must be between 1 and {maximum}")


def check_model(model: str) -> str:
    if not isinstance(model, str) or not si.MODEL_RE.fullmatch(model):
        raise StoreError(400, "invalid_model", "model is not a valid model name")
    return model


MAX_FLOAT32 = 3.4028234e38


def check_embedding(embedding: Sequence[float]) -> tuple[float, ...]:
    invalid = StoreError(400, "invalid_embedding", "embedding is not a valid vector")
    if (
        not isinstance(embedding, list | tuple)
        or not si.MIN_EMBEDDING_DIMS <= len(embedding) <= si.MAX_EMBEDDING_DIMS
    ):
        raise invalid
    values: list[float] = []
    for value in embedding:
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise invalid
        try:
            number = float(value)
        except OverflowError:
            raise invalid from None
        # pgvector keeps 32-bit floats; `not <=` refuses NaN too.
        if not abs(number) <= MAX_FLOAT32:
            raise invalid
        values.append(number)
    if not any(values):
        raise invalid
    return tuple(values)


def check_vector_query(
    embedding: Sequence[float] | None, model: str | None
) -> tuple[tuple[float, ...], str] | None:
    """A query vector always comes with the name of the model that made it."""
    if embedding is None and model is None:
        return None
    if embedding is None or model is None:
        raise StoreError(400, "invalid_embedding", "send embedding and model together")
    return check_embedding(embedding), check_model(model)


def wrong_dimensions() -> StoreError:
    return StoreError(
        400, "invalid_embedding", "embedding does not match the indexed model"
    )


def search_unavailable() -> StoreError:
    return StoreError(503, "search_unavailable", "the search index is not set up")


def index_rows(path: str, media_type: str, content: bytes) -> list[IndexRow]:
    """The chunks of one document version; nothing for binary files, CSV or SVG."""
    if not si.indexable(media_type):
        return []
    try:
        # Postgres text cannot hold NUL: such a document is indexed without it.
        text = content.decode("utf-8").replace("\x00", "")
    except UnicodeDecodeError:
        return []
    title = si.title_of(path, text)
    return [
        IndexRow(
            chunk.seq,
            title,
            chunk.heading,
            chunk.text,
            # The path and title are searchable from every chunk (names, ids, dates).
            tuple(si.term_ids(f"{path}\n{title}\n{chunk.heading}\n{chunk.text}")),
        )
        for chunk in si.chunks(text)
    ]


def make_hits(
    best: Sequence[si.Fused],
    rows: dict[si.Key, tuple[int, str, str, str]],
    query: str,
) -> list[SearchHit]:
    """``rows`` maps (path, seq) to (version, title, heading, body)."""
    hits: list[SearchHit] = []
    for item in best:
        row = rows.get(item.key)
        if row is None:
            continue  # the document changed between ranking and reading
        version, title, heading, body = row
        matched = (("keyword",) if item.keyword else ()) + (
            ("meaning",) if item.similarity is not None else ()
        )
        hits.append(
            SearchHit(
                item.key[0],
                title,
                heading,
                si.passage(body, query),
                item.score,
                version,
                matched,
                item.similarity,
            )
        )
    return hits


def parent_paths(path: str) -> list[str]:
    """Every directory above path: a/b/c.md -> [a, a/b]."""
    parts = path.split("/")[:-1]
    return ["/".join(parts[: i + 1]) for i in range(len(parts))]


def path_conflict() -> StoreError:
    return StoreError(
        409, "path_conflict", "a document and a folder cannot share one path"
    )


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def conflict() -> StoreError:
    return StoreError(
        409, "version_conflict", "the document changed since that version"
    )


def not_found() -> StoreError:
    return StoreError(404, "not_found", "document not found")


class _Spaces:
    def __init__(self, spaces: tuple[str, ...]) -> None:
        if not spaces or not all(SPACE_RE.fullmatch(s) for s in spaces):
            raise ValueError("store spaces must be non-empty kebab-case names")
        self.spaces = frozenset(spaces)

    def check_space(self, space: str) -> None:
        if space not in self.spaces:
            raise StoreError(404, "unknown_space", "space not found")


class MemoryStore(_Spaces):
    """In-process store with the same behaviour as PostgresStore (tests, local use)."""

    def __init__(self, *, spaces: tuple[str, ...], index_on_write: bool = True) -> None:
        super().__init__(spaces)
        self.index_on_write = index_on_write
        self._lock = RLock()
        # (space, path) -> (version, chunker, rows); rows carry [model, embedding] once embedded.
        self._index: dict[tuple[str, str], _MemoryIndex] = {}
        # (space, path) -> list of (meta, content or None for a delete), oldest first.
        self._versions: dict[
            tuple[str, str], list[tuple[DocumentMeta, bytes | None]]
        ] = {}

    def ping(self) -> None:
        return

    def _current(self, space: str, path: str) -> tuple[DocumentMeta, bytes] | None:
        versions = self._versions.get((space, path))
        if not versions or versions[-1][1] is None:
            return None
        meta, content = versions[-1]
        assert content is not None
        return meta, content

    def _last_version(self, space: str, path: str) -> int:
        versions = self._versions.get((space, path))
        return versions[-1][0].version if versions else 0

    def list(
        self,
        space: str,
        *,
        prefix: str = "",
        limit: int = 100,
        offset: int = 0,
        after: str = "",
    ) -> Page:
        self.check_space(space)
        check_prefix(prefix)
        check_page(limit, offset)
        check_after(after)
        with self._lock:
            rows = [
                current[0]
                for (row_space, path) in self._versions
                if row_space == space
                and path.startswith(prefix)
                and (current := self._current(space, path))
            ]
        rows.sort(key=lambda meta: meta.path)
        # total counts the whole prefix; `after` only moves the window (keyset paging).
        window = [meta for meta in rows if meta.path > after] if after else rows
        return Page(window[offset : offset + limit], len(rows))

    def get(self, space: str, path: str, *, version: int | None = None) -> Document:
        self.check_space(space)
        check_path(path)
        with self._lock:
            if version is None:
                current = self._current(space, path)
                if current is None:
                    raise not_found()
                return Document(*current)
            for meta, content in self._versions.get((space, path), []):
                if meta.version == version and content is not None:
                    return Document(meta, content)
        raise not_found()

    def history(self, space: str, path: str) -> builtins.list[DocumentMeta]:
        self.check_space(space)
        check_path(path)
        with self._lock:
            versions = [meta for meta, _ in self._versions.get((space, path), [])]
        if not versions:
            raise not_found()
        return versions

    def put(
        self,
        space: str,
        path: str,
        content: bytes,
        *,
        media_type: str | None = None,
        visibility: str = "private",
        if_version: int | None = None,
    ) -> WriteResult:
        self.check_space(space)
        check_path(path)
        resolved = check_write(content, media_type, visibility, path)
        check_if_version(if_version)
        sha = digest(content)
        with self._lock:
            current = self._current(space, path)
            current_version = current[0].version if current else 0
            if if_version is not None and if_version != current_version:
                raise conflict()
            if current is None:
                live = {
                    p for (s, p) in self._versions if s == space and self._current(s, p)
                }
                if any(parent in live for parent in parent_paths(path)) or any(
                    other.startswith(path + "/") for other in live
                ):
                    raise path_conflict()
            if (
                current
                and current[0].sha256 == sha
                and current[0].media_type == resolved
                and current[0].visibility == visibility
            ):
                return WriteResult(current[0], changed=False)
            meta = DocumentMeta(
                path,
                sha,
                len(content),
                resolved,
                visibility,
                self._last_version(space, path) + 1,
                datetime.now(UTC),
            )
            self._versions.setdefault((space, path), []).append((meta, bytes(content)))
            if self.index_on_write:
                self._index_document(space, meta, content)
        return WriteResult(meta, changed=True)

    def delete(
        self, space: str, path: str, *, if_version: int | None = None
    ) -> DocumentMeta:
        self.check_space(space)
        check_path(path)
        check_if_version(if_version)
        with self._lock:
            current = self._current(space, path)
            if current is None:
                raise not_found()
            if if_version is not None and if_version != current[0].version:
                raise conflict()
            old = current[0]
            meta = DocumentMeta(
                path,
                old.sha256,
                0,
                old.media_type,
                old.visibility,
                old.version + 1,
                datetime.now(UTC),
                deleted=True,
            )
            self._versions[(space, path)].append((meta, None))
            self._index.pop((space, path), None)
        return meta

    def _index_document(self, space: str, meta: DocumentMeta, content: bytes) -> None:
        self._index[(space, meta.path)] = _MemoryIndex(
            meta.version,
            si.CHUNKER_VERSION,
            [
                _MemoryChunk(row, frozenset(row.tokens))
                for row in index_rows(meta.path, meta.media_type, content)
            ],
        )

    def _live(
        self, space: str, prefix: str = ""
    ) -> builtins.list[tuple[str, int, _MemoryChunk]]:
        """(path, version, chunk) of every chunk that belongs to a current version."""
        found: builtins.list[tuple[str, int, _MemoryChunk]] = []
        for (row_space, path), entry in sorted(self._index.items()):
            current = self._current(space, path) if row_space == space else None
            if (
                current
                and current[0].version == entry.version
                and path.startswith(prefix)
            ):
                found.extend((path, entry.version, chunk) for chunk in entry.chunks)
        return found

    def search(
        self,
        space: str,
        query: str,
        *,
        embedding: Sequence[float] | None = None,
        model: str | None = None,
        prefix: str = "",
        limit: int = 10,
    ) -> SearchResult:
        self.check_space(space)
        query = check_query(query)
        check_prefix(prefix)
        check_search_limit(limit)
        vector_query = check_vector_query(embedding, model)
        ids = si.query_ids(query)
        with self._lock:
            everything = self._live(space)
            live = [item for item in everything if item[0].startswith(prefix)]
            frequency = {
                term: sum(1 for _, _, chunk in everything if term in chunk.tokens)
                for term in ids
            }
            keyword = si.keyword_rank(
                (((path, chunk.row.seq), chunk.tokens) for path, _, chunk in live),
                ids,
                total=len(everything),
                frequency=frequency,
            )
            vector: list[tuple[si.Key, float]] = []
            if vector_query:
                values, name = vector_query
                embedded = [
                    item
                    for item in everything
                    if item[2].model == name and item[2].embedding is not None
                ]
                if embedded and len(embedded[0][2].embedding or ()) != len(values):
                    raise wrong_dimensions()
                scored = [
                    ((path, chunk.row.seq), si.cosine(values, chunk.embedding or ()))
                    for path, _, chunk in embedded
                    if path.startswith(prefix)
                ]
                vector = si.top_documents(
                    sorted(scored, key=lambda i: (-i[1], i[0])), si.CANDIDATES
                )
            rows = {
                (path, chunk.row.seq): (
                    version,
                    chunk.row.title,
                    chunk.row.heading,
                    chunk.row.body,
                )
                for path, version, chunk in live
            }
        best = si.best_per_document(si.fuse(keyword, vector), limit)
        return SearchResult(
            make_hits(best, rows, query), "hybrid" if vector else "keyword"
        )

    def index_status(self, space: str, *, model: str | None = None) -> IndexStatus:
        self.check_space(space)
        if model is not None:
            check_model(model)
        with self._lock:
            documents = [
                path
                for (s, path) in self._versions
                if s == space and self._current(s, path)
            ]
            indexed = sum(1 for path in documents if not self._needs_index(space, path))
            live = self._live(space)
        embedded = sum(
            1 for _, _, c in live if model and c.model == model and c.embedding
        )
        return IndexStatus(len(documents), indexed, len(live), embedded)

    def _needs_index(self, space: str, path: str) -> bool:
        current = self._current(space, path)
        entry = self._index.get((space, path))
        return current is not None and (
            entry is None
            or entry.version != current[0].version
            or entry.chunker != si.CHUNKER_VERSION
        )

    def index_documents(
        self, space: str, *, after: str = "", limit: int = 50, rebuild: bool = False
    ) -> tuple[int, str | None]:
        self.check_space(space)
        check_after(after)
        check_batch(limit, MAX_INDEX_BATCH)
        with self._lock:
            if not after:
                for key in [k for k in self._index if k[0] == space]:
                    if self._current(*key) is None:
                        del self._index[key]
            paths = sorted(
                path
                for (s, path) in self._versions
                if s == space
                and path > after
                and self._current(s, path)
                and (rebuild or self._needs_index(s, path))
            )[:limit]
            for path in paths:
                current = self._current(space, path)
                assert current is not None
                self._index_document(space, *current)
        return len(paths), (paths[-1] if len(paths) == limit else None)

    def index_pending(
        self, space: str, model: str, *, limit: int = 64
    ) -> builtins.list[PendingChunk]:
        self.check_space(space)
        check_model(model)
        check_batch(limit, MAX_EMBED_BATCH)
        with self._lock:
            return [
                PendingChunk(
                    path,
                    version,
                    chunk.row.seq,
                    si.embedding_text(
                        chunk.row.title, chunk.row.heading, chunk.row.body
                    ),
                )
                for path, version, chunk in self._live(space)
                if chunk.embedding is None or chunk.model != model
            ][:limit]

    def index_embed(
        self, space: str, model: str, items: Sequence[ChunkEmbedding]
    ) -> int:
        self.check_space(space)
        check_model(model)
        checked = check_embeddings(items)
        with self._lock:
            live = {
                (path, version, chunk.row.seq): chunk
                for path, version, chunk in self._live(space)
            }
            known = next(
                (
                    len(c.embedding)
                    for c in live.values()
                    if c.model == model and c.embedding
                ),
                None,
            )
            if checked and known is not None and known != len(checked[0].embedding):
                raise wrong_dimensions()
            updated = 0
            for item in checked:
                chunk = live.get((item.path, item.version, item.seq))
                if chunk is not None:
                    chunk.model, chunk.embedding = model, item.embedding
                    updated += 1
        return updated


@dataclass
class _MemoryChunk:
    row: IndexRow
    tokens: frozenset[int]
    model: str | None = None
    embedding: tuple[float, ...] | None = None


@dataclass
class _MemoryIndex:
    version: int
    chunker: int
    chunks: list[_MemoryChunk]


def check_embeddings(items: Sequence[ChunkEmbedding]) -> list[ChunkEmbedding]:
    """Validated items of one batch: safe paths, and one vector size for all of them."""
    if not 0 < len(items) <= MAX_EMBED_BATCH:
        raise StoreError(400, "invalid_body", "send 1 to 256 embeddings")
    checked = [
        ChunkEmbedding(
            check_path(item.path),
            item.version,
            item.seq,
            check_embedding(item.embedding),
        )
        for item in items
    ]
    if len({len(item.embedding) for item in checked}) != 1:
        raise wrong_dimensions()
    return checked


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS {schema}.store_documents (
    space text NOT NULL,
    path text NOT NULL,
    version integer NOT NULL,
    sha256 text NOT NULL,
    size integer NOT NULL,
    media_type text NOT NULL,
    visibility text NOT NULL CHECK (visibility IN ('private', 'public')),
    content bytea NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (space, path)
);
CREATE TABLE IF NOT EXISTS {schema}.store_versions (
    space text NOT NULL,
    path text NOT NULL,
    version integer NOT NULL,
    sha256 text NOT NULL,
    size integer NOT NULL,
    media_type text NOT NULL,
    visibility text NOT NULL CHECK (visibility IN ('private', 'public')),
    content bytea,
    deleted boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (space, path, version)
);
"""

# SPEC-004. One row per chunk of a document's current version: its text, keyword term hashes
# and, once the indexer has run, the embedding and the model that made it. store_index_state
# records which version of each document was chunked (and with which chunker), so documents
# written before the index existed, or while it failed, are found and chunked later.
SEARCH_SCHEMA_SQL = """
CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS {schema}.store_index_state (
    space text NOT NULL,
    path text NOT NULL,
    version integer NOT NULL,
    chunker integer NOT NULL,
    chunks integer NOT NULL,
    indexed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (space, path)
);
CREATE TABLE IF NOT EXISTS {schema}.store_chunks (
    space text NOT NULL,
    path text NOT NULL,
    seq integer NOT NULL,
    version integer NOT NULL,
    title text NOT NULL,
    heading text NOT NULL,
    body text NOT NULL,
    tokens integer[] NOT NULL,
    model text,
    embedding vector,
    PRIMARY KEY (space, path, seq)
);
CREATE INDEX IF NOT EXISTS store_chunks_tokens
    ON {schema}.store_chunks USING gin (tokens);
"""

# Chunks of current versions only: a chunk whose document moved on (its re-chunk failed) is
# never returned.
LIVE_CHUNKS = (
    "{chunks} c JOIN {documents} d"
    " ON d.space = c.space AND d.path = c.path AND d.version = c.version"
)
# Every chunk of the best %(limit)s documents (a document ranks by its best chunk):
# cutting at a number of chunks would let one long document push every other match out.
TOP_DOCUMENTS = (
    ", ranked AS (SELECT path, seq, score,"
    " {top} OVER (PARTITION BY path) AS top FROM scored),"
    " placed AS (SELECT path, seq, score,"
    ' dense_rank() OVER (ORDER BY {order}, path COLLATE "C") AS place FROM ranked)'
)
KEYWORD_SQL = (
    "WITH q AS (SELECT unnest(%(ids)s::integer[]) AS tok),"
    " total AS (SELECT count(*)::float8 AS n FROM "
    + LIVE_CHUNKS
    + " WHERE c.space = %(space)s),"
    " df AS (SELECT q.tok, count(*)::float8 AS n FROM q JOIN " + LIVE_CHUNKS + ""
    " ON c.tokens @> ARRAY[q.tok] WHERE c.space = %(space)s GROUP BY q.tok),"
    " live AS (SELECT c.path, c.seq, c.tokens FROM " + LIVE_CHUNKS + ""
    " WHERE c.space = %(space)s AND starts_with(c.path, %(prefix)s)"
    " AND c.tokens && %(ids)s::integer[]),"
    " scored AS (SELECT live.path, live.seq,"
    " sum(ln(1 + (total.n - df.n + 0.5) / (df.n + 0.5)))::float8 AS score"
    " FROM live JOIN df ON live.tokens @> ARRAY[df.tok] CROSS JOIN total"
    " GROUP BY live.path, live.seq)"
    + TOP_DOCUMENTS.format(top="max(score)", order="top DESC")
    + " SELECT path, seq, score,"
    " (SELECT sum(ln(1 + (total.n - coalesce(df.n, 0) + 0.5) / (coalesce(df.n, 0) + 0.5)))"
    " FROM q LEFT JOIN df USING (tok) CROSS JOIN total)::float8 AS possible"
    " FROM placed WHERE place <= %(limit)s"
    ' ORDER BY score DESC, path COLLATE "C", seq'
)
VECTOR_SQL = (
    "WITH scored AS (SELECT c.path, c.seq,"
    " c.embedding <=> %(vector)s::vector AS score"
    " FROM " + LIVE_CHUNKS + " WHERE c.space = %(space)s"
    " AND starts_with(c.path, %(prefix)s) AND c.model = %(model)s"
    " AND c.embedding IS NOT NULL)"
    + TOP_DOCUMENTS.format(top="min(score)", order="top")
    + " SELECT path, seq, (1 - score)::float8 AS similarity"
    " FROM placed WHERE place <= %(limit)s"
    ' ORDER BY score, path COLLATE "C", seq'
)

META_COLUMNS = "path, sha256, size, media_type, visibility, version, updated_at"
DOCUMENT_UPSERT_SQL = (
    "INSERT INTO {documents}"
    " (space, path, version, sha256, size, media_type, visibility, content,"
    " updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())"
    " ON CONFLICT (space, path) DO UPDATE SET version = EXCLUDED.version,"
    " sha256 = EXCLUDED.sha256, size = EXCLUDED.size,"
    " media_type = EXCLUDED.media_type, visibility = EXCLUDED.visibility,"
    " content = EXCLUDED.content, updated_at = EXCLUDED.updated_at"
    f" RETURNING {META_COLUMNS}"
)


class PostgresStore(_Spaces):
    """Postgres store: the current row in store_documents, every version in store_versions."""

    def __init__(
        self,
        database_url: str,
        *,
        spaces: tuple[str, ...],
        schema: str = "public",
        min_size: int = 0,
        max_size: int = 4,
        event_key: bytes | None = None,
        index_on_write: bool = True,
    ) -> None:
        super().__init__(spaces)
        self.event_key = event_key  # SPEC-003: keys private path hashes in events
        # SPEC-004: chunk each written version in its transaction (off: the indexer does it).
        self.index_on_write = index_on_write
        self._index_found = False
        self._index_checked = -math.inf
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError("schema must be a plain lower-case identifier")
        from psycopg_pool import ConnectionPool

        self.schema = schema
        # Neon suspends idle compute: check each connection before use and allow a
        # cold resume (about 6-9 s) inside the connect and wait timeouts.
        self.pool = ConnectionPool(
            database_url,
            min_size=min_size,
            max_size=max_size,
            timeout=20,
            check=ConnectionPool.check_connection,
            kwargs={"connect_timeout": 15, "autocommit": False},
            open=True,
        )

    def close(self) -> None:
        self.pool.close()

    def migrate(self, *, search: bool = True) -> None:
        """Create what is missing; nothing is dropped or rewritten. ``search=False`` leaves
        the SPEC-004 tables (and the pgvector extension) out."""
        with self.pool.connection() as conn:
            conn.execute(f"CREATE SCHEMA IF NOT EXISTS {self.schema}")
            conn.execute(SCHEMA_SQL.format(schema=self.schema))
            conn.execute(OUTBOX_SQL.format(schema=self.schema))
            if search:
                # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query -- SEARCH_SCHEMA_SQL is a module constant and the schema is validated in __init__; no values
                conn.execute(SEARCH_SCHEMA_SQL.format(schema=self.schema))

    def drop_schema(self) -> None:
        with self.pool.connection() as conn:
            conn.execute(f"DROP SCHEMA IF EXISTS {self.schema} CASCADE")

    def ping(self) -> None:
        with self.pool.connection() as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SET LOCAL statement_timeout = '2s'")
            # Resolve the columns used by the read routes and verify SELECT without
            # reading any document rows.
            # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query -- META_COLUMNS is a module constant and the table comes from the schema validated in __init__; no values
            conn.execute(
                f"SELECT space, {META_COLUMNS}, content FROM {self._documents} LIMIT 0"
            )
            conn.execute(
                f"SELECT space, path, sha256, size, media_type, visibility, version,"
                f" created_at, content, deleted FROM {self._versions} LIMIT 0"
            )
            # Check the write grants against the actual runtime role. The outbox
            # grants SELECT only on id for ON CONFLICT.
            writable = conn.execute(
                """
                WITH store AS (
                    SELECT %s::regclass AS documents,
                           %s::regclass AS versions,
                           %s::regclass AS outbox
                )
                SELECT NOT pg_is_in_recovery()
                    AND NOT current_setting('default_transaction_read_only')::boolean
                    AND has_table_privilege(documents, 'INSERT')
                    AND has_table_privilege(documents, 'UPDATE')
                    AND has_table_privilege(documents, 'DELETE')
                    AND has_table_privilege(versions, 'INSERT')
                    AND has_column_privilege(outbox, 'id', 'SELECT')
                    AND has_column_privilege(outbox, 'id', 'INSERT')
                    AND has_column_privilege(outbox, 'topic', 'INSERT')
                    AND has_column_privilege(outbox, 'message_key', 'INSERT')
                    AND has_column_privilege(outbox, 'envelope', 'INSERT')
                FROM store
                """,
                (self._documents, self._versions, f"{self.schema}.store_outbox"),
            ).fetchone()
            if writable != (True,):
                raise PermissionError("document store is not writable")
            # Plan the actual statements so a missing conflict index fails the probe.
            # Plain EXPLAIN does not run either insert or advance the outbox sequence.
            # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query -- DOCUMENT_UPSERT_SQL is a module constant on the validated schema; every value is a bound %s parameter
            conn.execute(
                "EXPLAIN (COSTS OFF) "
                + DOCUMENT_UPSERT_SQL.format(documents=self._documents),
                (
                    "readiness",
                    "probe.txt",
                    1,
                    digest(b""),
                    0,
                    "text/plain",
                    "private",
                    b"",
                ),
            )
            # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query -- OUTBOX_INSERT_SQL is a module constant on the validated schema; every value is a bound %s parameter
            conn.execute(
                "EXPLAIN (COSTS OFF) " + OUTBOX_INSERT_SQL.format(schema=self.schema),
                ("readiness", "readiness", "readiness", "{}"),
            )

    @property
    def _documents(self) -> str:
        return f"{self.schema}.store_documents"

    @property
    def _versions(self) -> str:
        return f"{self.schema}.store_versions"

    @property
    def _chunks(self) -> str:
        return f"{self.schema}.store_chunks"

    @property
    def _state(self) -> str:
        return f"{self.schema}.store_index_state"

    def _sql(self, template: str) -> str:
        return template.format(chunks=self._chunks, documents=self._documents)

    def _index_available(self, conn: Any) -> bool:
        """True once the SPEC-004 tables exist. The service runs before that migration too:
        writes then skip the index and search answers 503."""
        if self._index_found:
            return True
        if monotonic() - self._index_checked < INDEX_RECHECK_SECONDS:
            return False
        row = conn.execute(
            "SELECT to_regclass(%s) IS NOT NULL AND to_regclass(%s) IS NOT NULL",
            (self._chunks, self._state),
        ).fetchone()
        self._index_checked = monotonic()
        self._index_found = bool(row and row[0])
        return self._index_found

    def _require_index(self, conn: Any) -> None:
        if not self._index_available(conn):
            raise search_unavailable()

    def _write_index(
        self,
        conn: Any,
        space: str,
        path: str,
        version: int,
        media_type: str,
        content: bytes,
    ) -> int:
        """Replace one document's chunks with those of ``version`` (embeddings start empty)."""
        rows = index_rows(path, media_type, content)
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query -- the table comes from the schema validated in __init__; every value is a bound %s parameter
        conn.execute(
            f"DELETE FROM {self._chunks} WHERE space = %s AND path = %s", (space, path)
        )
        if rows:
            with conn.cursor() as cursor:
                cursor.executemany(
                    f"INSERT INTO {self._chunks}"
                    " (space, path, seq, version, title, heading, body, tokens)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                    [
                        (
                            space,
                            path,
                            row.seq,
                            version,
                            row.title,
                            row.heading,
                            row.body,
                            list(row.tokens),
                        )
                        for row in rows
                    ],
                )
        conn.execute(
            f"INSERT INTO {self._state} (space, path, version, chunker, chunks)"
            " VALUES (%s, %s, %s, %s, %s)"
            " ON CONFLICT (space, path) DO UPDATE SET version = EXCLUDED.version,"
            " chunker = EXCLUDED.chunker, chunks = EXCLUDED.chunks, indexed_at = now()",
            (space, path, version, si.CHUNKER_VERSION, len(rows)),
        )
        return len(rows)

    def _drop_index(self, conn: Any, space: str, path: str) -> None:
        for table in (self._chunks, self._state):
            # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query -- both tables come from the schema validated in __init__; every value is a bound %s parameter
            conn.execute(
                f"DELETE FROM {table} WHERE space = %s AND path = %s", (space, path)
            )

    def _follow_write(
        self,
        conn: Any,
        space: str,
        path: str,
        version: int | None,
        media_type: str = "",
        content: bytes = b"",
    ) -> None:
        """Keep the index in step with a write (``version`` None: a delete), inside the
        write's transaction but behind a savepoint: an index failure never fails the write.
        A document it skipped has no matching store_index_state row, so the indexer
        (``index_documents``) chunks it later."""
        import psycopg

        if not self.index_on_write or not self._index_available(conn):
            return
        try:
            with conn.transaction():
                if version is None:
                    self._drop_index(conn, space, path)
                else:
                    self._write_index(conn, space, path, version, media_type, content)
        except psycopg.Error:
            return

    def search(
        self,
        space: str,
        query: str,
        *,
        embedding: Sequence[float] | None = None,
        model: str | None = None,
        prefix: str = "",
        limit: int = 10,
    ) -> SearchResult:
        self.check_space(space)
        query = check_query(query)
        check_prefix(prefix)
        check_search_limit(limit)
        vector_query = check_vector_query(embedding, model)
        ids = si.query_ids(query)
        keyword: list[tuple[si.Key, float]] = []
        vector: list[tuple[si.Key, float]] = []
        rows: dict[si.Key, tuple[int, str, str, str]] = {}
        with self.pool.connection() as conn:
            # One snapshot for ranking and reading the passages: a concurrent edit
            # cannot pair a new version's chunk with the old version's score.
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            self._require_index(conn)
            if ids:
                # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query -- KEYWORD_SQL is a module constant on the validated schema; every value is a bound parameter
                found = conn.execute(
                    self._sql(KEYWORD_SQL),
                    {
                        "ids": ids,
                        "space": space,
                        "prefix": prefix,
                        "limit": si.CANDIDATES,
                    },
                ).fetchall()
                keyword = si.strong_matches(
                    [((str(r[0]), int(r[1])), float(r[2])) for r in found],
                    float(found[0][3]) if found else 0.0,
                )
            if vector_query:
                values, name = vector_query
                if self._model_dimensions(conn, space, name) not in (None, len(values)):
                    raise wrong_dimensions()
                # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query -- VECTOR_SQL is a module constant on the validated schema; every value is a bound parameter
                found = conn.execute(
                    self._sql(VECTOR_SQL),
                    {
                        "vector": si.vector_literal(values),
                        "space": space,
                        "prefix": prefix,
                        "model": name,
                        "limit": si.CANDIDATES,
                    },
                ).fetchall()
                vector = [((str(r[0]), int(r[1])), float(r[2])) for r in found]
            best = si.best_per_document(si.fuse(keyword, vector), limit)
            if best:
                # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query -- LIVE_CHUNKS is a module constant on the validated schema; every value is a bound %s parameter
                found = conn.execute(
                    "SELECT c.path, c.seq, c.version, c.title, c.heading, c.body FROM "
                    + self._sql(LIVE_CHUNKS)
                    + " WHERE c.space = %s AND c.path = ANY(%s)",
                    (space, [item.key[0] for item in best]),
                ).fetchall()
                rows = {
                    (str(r[0]), int(r[1])): (int(r[2]), str(r[3]), str(r[4]), str(r[5]))
                    for r in found
                }
        return SearchResult(
            make_hits(best, rows, query), "hybrid" if vector else "keyword"
        )

    def _model_dimensions(self, conn: Any, space: str, model: str) -> int | None:
        row = conn.execute(
            f"SELECT vector_dims(embedding) FROM {self._chunks}"
            " WHERE space = %s AND model = %s AND embedding IS NOT NULL LIMIT 1",
            (space, model),
        ).fetchone()
        return int(row[0]) if row else None

    def index_status(self, space: str, *, model: str | None = None) -> IndexStatus:
        self.check_space(space)
        if model is not None:
            check_model(model)
        with self.pool.connection() as conn:
            self._require_index(conn)
            # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query -- LIVE_CHUNKS is a module constant and the tables come from the schema validated in __init__; every value is a bound parameter
            row = conn.execute(
                f"SELECT (SELECT count(*) FROM {self._documents} WHERE space = %(space)s),"
                f" (SELECT count(*) FROM {self._state} s JOIN {self._documents} d"
                " ON d.space = s.space AND d.path = s.path AND d.version = s.version"
                " WHERE s.space = %(space)s AND s.chunker = %(chunker)s),"
                " (SELECT count(*) FROM " + self._sql(LIVE_CHUNKS) + ""
                " WHERE c.space = %(space)s),"
                " (SELECT count(*) FROM " + self._sql(LIVE_CHUNKS) + ""
                " WHERE c.space = %(space)s AND c.model = %(model)s"
                " AND c.embedding IS NOT NULL)",
                {"space": space, "chunker": si.CHUNKER_VERSION, "model": model},
            ).fetchone()
        assert row is not None
        return IndexStatus(int(row[0]), int(row[1]), int(row[2]), int(row[3]))

    def index_documents(
        self, space: str, *, after: str = "", limit: int = 50, rebuild: bool = False
    ) -> tuple[int, str | None]:
        """Chunk up to ``limit`` documents after ``after`` (path order): those whose current
        version is not chunked yet, or with ``rebuild`` every one (their embeddings start
        again). Returns how many were chunked and the cursor for the next call, or None."""
        self.check_space(space)
        check_after(after)
        check_batch(limit, MAX_INDEX_BATCH)
        stale = (
            ""
            if rebuild
            else " AND NOT EXISTS (SELECT 1 FROM "
            + self._state
            + " s WHERE s.space = d.space AND s.path = d.path"
            " AND s.version = d.version AND s.chunker = %(chunker)s)"
        )
        with self.pool.connection() as conn:
            self._require_index(conn)
            if not after:
                # Index rows of documents that no longer exist (a delete whose index step failed).
                for table in (self._chunks, self._state):
                    conn.execute(
                        f"DELETE FROM {table} x WHERE x.space = %s AND NOT EXISTS"
                        f" (SELECT 1 FROM {self._documents} d"
                        " WHERE d.space = x.space AND d.path = x.path)",
                        (space,),
                    )
            # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query -- the tables come from the schema validated in __init__ and `stale` is built from constants; every value is a bound parameter
            found = conn.execute(
                f"SELECT d.path FROM {self._documents} d WHERE d.space = %(space)s"
                ' AND d.path COLLATE "C" > %(after)s'
                + stale
                + ' ORDER BY d.path COLLATE "C" LIMIT %(limit)s',
                {
                    "space": space,
                    "after": after,
                    "limit": limit,
                    "chunker": si.CHUNKER_VERSION,
                },
            ).fetchall()
            conn.commit()
            paths = [str(row[0]) for row in found]
            for path in paths:
                with conn.transaction():
                    # The same lock as a write, so a concurrent put cannot interleave.
                    self._lock_path(conn, space, path)
                    # `stale` again: another run may have indexed it before the lock.
                    # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query -- the tables come from the schema validated in __init__ and `stale` is built from constants; every value is a bound parameter
                    row = conn.execute(
                        f"SELECT d.version, d.media_type, d.content FROM {self._documents} d"
                        " WHERE d.space = %(space)s AND d.path = %(path)s" + stale,
                        {
                            "space": space,
                            "path": path,
                            "chunker": si.CHUNKER_VERSION,
                        },
                    ).fetchone()
                    if row is not None:
                        self._write_index(
                            conn, space, path, int(row[0]), str(row[1]), bytes(row[2])
                        )
        return len(paths), (paths[-1] if len(paths) == limit else None)

    def index_pending(
        self, space: str, model: str, *, limit: int = 64
    ) -> builtins.list[PendingChunk]:
        """Chunks that have no embedding from ``model`` yet, in path order."""
        self.check_space(space)
        check_model(model)
        check_batch(limit, MAX_EMBED_BATCH)
        with self.pool.connection() as conn:
            self._require_index(conn)
            # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query -- LIVE_CHUNKS is a module constant on the validated schema; every value is a bound %s parameter
            rows = conn.execute(
                "SELECT c.path, c.version, c.seq, c.title, c.heading, c.body FROM "
                + self._sql(LIVE_CHUNKS)
                + " WHERE c.space = %s"
                " AND (c.embedding IS NULL OR c.model IS DISTINCT FROM %s)"
                ' ORDER BY c.path COLLATE "C", c.seq LIMIT %s',
                (space, model, limit),
            ).fetchall()
        return [
            PendingChunk(
                str(r[0]),
                int(r[1]),
                int(r[2]),
                si.embedding_text(str(r[3]), str(r[4]), str(r[5])),
            )
            for r in rows
        ]

    def index_embed(
        self, space: str, model: str, items: Sequence[ChunkEmbedding]
    ) -> int:
        """Store embeddings for chunks of exactly the named versions; an item for a version
        that has since changed is ignored. Returns how many chunks were updated."""
        self.check_space(space)
        check_model(model)
        checked = check_embeddings(items)
        with self.pool.connection() as conn, conn.transaction():
            self._require_index(conn)
            # One writer per space and model: two first uploads cannot both find no
            # vectors yet and store different sizes.
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"{self.schema}:{space}:embedding-model:{model}",),
            )
            known = self._model_dimensions(conn, space, model)
            if known is not None and known != len(checked[0].embedding):
                raise wrong_dimensions()
            updated = 0
            for item in checked:
                cursor = conn.execute(
                    f"UPDATE {self._chunks} c SET model = %s, embedding = %s::vector"
                    " WHERE c.space = %s AND c.path = %s AND c.seq = %s"
                    " AND c.version = %s"
                    # Only a chunk of the document's current version (AC-05).
                    f" AND EXISTS (SELECT 1 FROM {self._documents} d"
                    " WHERE d.space = c.space AND d.path = c.path"
                    " AND d.version = c.version)",
                    (
                        model,
                        si.vector_literal(item.embedding),
                        space,
                        item.path,
                        item.seq,
                        item.version,
                    ),
                )
                updated += max(cursor.rowcount, 0)
        return updated

    @staticmethod
    def _meta(row: tuple[Any, ...], *, deleted: bool = False) -> DocumentMeta:
        path, sha256, size, media_type, visibility, version, updated_at = row[:7]
        return DocumentMeta(
            path, sha256, size, media_type, visibility, version, updated_at, deleted
        )

    def list(
        self,
        space: str,
        *,
        prefix: str = "",
        limit: int = 100,
        offset: int = 0,
        after: str = "",
    ) -> Page:
        self.check_space(space)
        check_prefix(prefix)
        check_page(limit, offset)
        check_after(after)
        # starts_with avoids LIKE wildcards in the prefix.
        where = "space = %s AND starts_with(path, %s)"
        with self.pool.connection() as conn:
            total_row = conn.execute(
                f"SELECT count(*) FROM {self._documents} WHERE {where}",
                (space, prefix),
            ).fetchone()
            # Keyset paging: `after` (the last path seen) survives inserts and deletes
            # between pages, where an offset would skip or repeat rows.
            rows = conn.execute(
                f"SELECT {META_COLUMNS} FROM {self._documents} WHERE {where}"
                ' AND path COLLATE "C" > %s'
                ' ORDER BY path COLLATE "C" LIMIT %s OFFSET %s',
                (space, prefix, after, limit, offset),
            ).fetchall()
        total = int(total_row[0]) if total_row else 0
        return Page([self._meta(row) for row in rows], total)

    def get(self, space: str, path: str, *, version: int | None = None) -> Document:
        self.check_space(space)
        check_path(path)
        with self.pool.connection() as conn:
            if version is None:
                row = conn.execute(
                    f"SELECT {META_COLUMNS}, content FROM {self._documents}"
                    " WHERE space = %s AND path = %s",
                    (space, path),
                ).fetchone()
            else:
                row = conn.execute(
                    f"SELECT path, sha256, size, media_type, visibility, version,"
                    f" created_at, content FROM {self._versions}"
                    " WHERE space = %s AND path = %s AND version = %s AND NOT deleted",
                    (space, path, version),
                ).fetchone()
        if row is None:
            raise not_found()
        return Document(self._meta(row), bytes(row[7]))

    def history(self, space: str, path: str) -> builtins.list[DocumentMeta]:
        self.check_space(space)
        check_path(path)
        with self.pool.connection() as conn:
            rows = conn.execute(
                f"SELECT path, sha256, size, media_type, visibility, version,"
                f" created_at, deleted FROM {self._versions}"
                " WHERE space = %s AND path = %s ORDER BY version",
                (space, path),
            ).fetchall()
        if not rows:
            raise not_found()
        return [self._meta(row, deleted=bool(row[7])) for row in rows]

    def _lock_path(self, conn: Any, space: str, path: str) -> None:
        # Serialise writers of one path, including the first create of a new path, and
        # also lock every parent: writers of `a` and `a/b.md` then share the lock on `a`,
        # so the file/folder clash check cannot race. Ascending order avoids deadlocks.
        for key in sorted([*parent_paths(path), path]):
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"{self.schema}:{space}:{key}",),
            )

    def put(
        self,
        space: str,
        path: str,
        content: bytes,
        *,
        media_type: str | None = None,
        visibility: str = "private",
        if_version: int | None = None,
    ) -> WriteResult:
        self.check_space(space)
        check_path(path)
        resolved = check_write(content, media_type, visibility, path)
        check_if_version(if_version)
        sha = digest(content)
        with self.pool.connection() as conn, conn.transaction():
            self._lock_path(conn, space, path)
            current = conn.execute(
                f"SELECT {META_COLUMNS} FROM {self._documents}"
                " WHERE space = %s AND path = %s",
                (space, path),
            ).fetchone()
            current_meta = self._meta(current) if current else None
            current_version = current_meta.version if current_meta else 0
            if if_version is not None and if_version != current_version:
                raise conflict()
            if current_meta is None:
                clash = conn.execute(
                    f"SELECT 1 FROM {self._documents} WHERE space = %s"
                    " AND (path = ANY(%s) OR starts_with(path, %s)) LIMIT 1",
                    (space, parent_paths(path), path + "/"),
                ).fetchone()
                if clash:
                    raise path_conflict()
            if (
                current_meta
                and current_meta.sha256 == sha
                and current_meta.media_type == resolved
                and current_meta.visibility == visibility
            ):
                return WriteResult(current_meta, changed=False)
            last = conn.execute(
                f"SELECT coalesce(max(version), 0) FROM {self._versions}"
                " WHERE space = %s AND path = %s",
                (space, path),
            ).fetchone()
            version = int(last[0] if last else 0) + 1
            # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query -- DOCUMENT_UPSERT_SQL is a module constant on the validated schema; every value is a bound %s parameter
            row = conn.execute(
                DOCUMENT_UPSERT_SQL.format(documents=self._documents),
                (
                    space,
                    path,
                    version,
                    sha,
                    len(content),
                    resolved,
                    visibility,
                    content,
                ),
            ).fetchone()
            conn.execute(
                f"INSERT INTO {self._versions}"
                " (space, path, version, sha256, size, media_type, visibility, content)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    space,
                    path,
                    version,
                    sha,
                    len(content),
                    resolved,
                    visibility,
                    content,
                ),
            )
            # SPEC-003: the event commits or rolls back with the version it describes.
            enqueue(
                conn,
                self.schema,
                *document_event(
                    space=space,
                    path=path,
                    version=version,
                    sha256=sha,
                    size=len(content),
                    media_type=resolved,
                    visibility=visibility,
                    deleted=False,
                    event_key=self.event_key,
                ),
            )
            self._follow_write(conn, space, path, version, resolved, content)
        assert row is not None
        return WriteResult(self._meta(row), changed=True)

    def delete(
        self, space: str, path: str, *, if_version: int | None = None
    ) -> DocumentMeta:
        self.check_space(space)
        check_path(path)
        check_if_version(if_version)
        with self.pool.connection() as conn, conn.transaction():
            self._lock_path(conn, space, path)
            current = conn.execute(
                f"DELETE FROM {self._documents} WHERE space = %s AND path = %s"
                f" RETURNING {META_COLUMNS}",
                (space, path),
            ).fetchone()
            if current is None:
                raise not_found()
            old = self._meta(current)
            if if_version is not None and if_version != old.version:
                raise conflict()  # rolls the DELETE back with the transaction
            row = conn.execute(
                f"INSERT INTO {self._versions}"
                " (space, path, version, sha256, size, media_type, visibility, content,"
                " deleted) VALUES (%s, %s, %s, %s, 0, %s, %s, NULL, true)"
                " RETURNING path, sha256, size, media_type, visibility, version,"
                " created_at",
                (
                    space,
                    path,
                    old.version + 1,
                    old.sha256,
                    old.media_type,
                    old.visibility,
                ),
            ).fetchone()
            enqueue(
                conn,
                self.schema,
                *document_event(
                    space=space,
                    path=path,
                    version=old.version + 1,
                    sha256=old.sha256,
                    size=0,
                    media_type=old.media_type,
                    visibility=old.visibility,
                    deleted=True,
                    event_key=self.event_key,
                ),
            )
            self._follow_write(conn, space, path, None)
        assert row is not None
        return self._meta(row, deleted=True)
