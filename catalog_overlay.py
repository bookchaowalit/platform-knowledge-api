"""Live document-store overlay for the generated catalog.

The generated catalog (``data/document-catalog.json``) is a snapshot baked into the image.
Spaces held by the hosted document store (SPEC-002) keep changing after it was made, so
this module lists their current documents, derives catalog metadata for each Markdown
document the same way ``document_catalog.py`` (platform-ops-cli/architecture) does, and
lets the API merge the result over the snapshot: for a store-owned prefix the store is
authoritative.

Bodies are read only to derive metadata, cached by (space, path, sha256), and never
returned. A failed refresh keeps the last good overlay; the catalog never fails because
the store is down.
"""

from __future__ import annotations

import hashlib
import logging
import posixpath
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from threading import RLock, Thread
from time import monotonic
from typing import Any

from document_store import Store, StoreError

LOG = logging.getLogger("knowledge-api.catalog")

# Store space -> its catalog path prefix (the generator's ``--source NAME=DIR``, which also
# becomes the root area). architecture-docs is the generator's own root and has no prefix;
# it stays off this table until its ownership of unprefixed paths is defined.
STORE_CATALOG_PREFIXES: dict[str, str] = {"knowledge-base": "knowledge-base/"}
MAX_RECORDS = 20_000
LIST_PAGE = 1000
# Directory names the generator never walks (document_catalog.py SKIP_DIR_NAMES).
SKIP_DIR_NAMES = frozenset(
    {
        "build",
        "dist",
        "node_modules",
        "venv",
        "__pycache__",
    }
)
FRONTMATTER_FIELDS = frozenset(
    {
        "title",
        "aliases",
        "tags",
        "created",
        "updated",
        "description",
        "parent",
        "related",
        "status",
        "canonical",
    }
)
LINK_PATTERN = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
HEADING_PATTERN = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)
KEY_PATTERN = re.compile(r"^([A-Za-z][A-Za-z0-9_-]*):\s*(.*)$")
ITEM_PATTERN = re.compile(r"^\s+-\s*(.*)$")
BLOCK_SCALAR = re.compile(r"^([|>])[-+]?[0-9]?$")


def _scalar(value: str) -> Any:
    value = value.strip()
    if not value:
        return None
    if value.startswith("[") and value.endswith("]"):
        return [
            part.strip().strip("\"'") for part in value[1:-1].split(",") if part.strip()
        ]
    return value.strip("\"'")


def parse_frontmatter(text: str) -> tuple[dict[str, Any], bool]:
    """A leading ``---`` block of ``key: value``, ``key: [a, b]``, ``- item`` lists and
    ``key: >`` / ``key: |`` block scalars (chomping indicators ignored).

    The generator's no-PyYAML fallback, plus block lists and scalars; anything else is ignored.
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, False
    closing = next(
        (index for index in range(1, len(lines)) if lines[index].strip() == "---"), None
    )
    if closing is None:
        return {}, False
    parsed: dict[str, Any] = {}
    key: str | None = None
    body = lines[1:closing]
    index = 0
    while index < len(body):
        line = body[index]
        index += 1
        item = ITEM_PATTERN.match(line)
        if item and key is not None and isinstance(parsed.get(key), list):
            if value := _scalar(item.group(1)):
                parsed[key].append(value)
            continue
        match = KEY_PATTERN.match(line)
        key = None
        if not match:
            continue
        block = BLOCK_SCALAR.match(match.group(2).strip())
        if block:
            # Indented (or blank) continuation lines belong to the scalar.
            folded: list[str] = []
            while index < len(body) and (
                not body[index].strip() or body[index][:1] in {" ", "\t"}
            ):
                folded.append(body[index].strip())
                index += 1
            if match.group(1) in FRONTMATTER_FIELDS:
                joiner = " " if block.group(1) == ">" else "\n"
                text = joiner.join(part for part in folded if part).strip()
                parsed[match.group(1)] = text or []
            continue
        if match.group(1) in FRONTMATTER_FIELDS:
            key = match.group(1)
            value = _scalar(match.group(2))
            parsed[key] = [] if value is None else value
    return {k: v for k, v in parsed.items() if v != []}, True


def as_string(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list | tuple):
        return ", ".join(as_string(item) for item in value if as_string(item))
    return str(value).strip()


def as_string_list(value: Any) -> list[str]:
    if value is None:
        return []
    values = value if isinstance(value, list | tuple) else [value]
    return [as_string(item) for item in values if as_string(item)]


def infer_status(path: str, metadata: Mapping[str, Any]) -> str:
    explicit = as_string(metadata.get("status")).lower()
    if explicit:
        return explicit
    parts = set(path.lower().split("/"))
    if "generated" in parts or path.startswith("data/indexes/"):
        return "generated"
    if "template" in parts or path.startswith("templates/"):
        return "template"
    if "evidence" in parts:
        return "evidence"
    if "archive" in parts or path.startswith(("plans/", "sessions/")):
        return "historical"
    if path.startswith("dashboard/"):
        return "current"
    return "unclassified"


def infer_document_type(path: str, metadata: Mapping[str, Any]) -> str:
    lower = "/" + path.lower()
    tags = {tag.lower() for tag in as_string_list(metadata.get("tags"))}
    name = posixpath.basename(path).lower()
    checks = (
        (
            name in {"readme.md", "index.md"}
            or bool(tags & {"index", "moc", "manifest"}),
            "index",
        ),
        ("/architecture/" in lower or "architecture" in tags, "architecture"),
        ("/governance/" in lower or "policy" in tags, "policy"),
        ("/lifecycle/" in lower or "lifecycle" in tags, "lifecycle"),
        ("/references/" in lower or "reference" in tags, "reference"),
        ("/runbook" in lower or "runbook" in tags, "runbook"),
        (
            "/evidence/" in lower or infer_status(path, metadata) == "evidence",
            "evidence",
        ),
        ("template" in lower or "template" in tags, "template"),
        (lower.startswith("/dashboard/") or "dashboard" in tags, "dashboard"),
    )
    return next((kind for hit, kind in checks if hit), "document")


def title_for(path: str, text: str, metadata: Mapping[str, Any]) -> str:
    title = as_string(metadata.get("title"))
    if title:
        return title
    heading = HEADING_PATTERN.search(text)
    if heading:
        return heading.group(1).strip()
    stem = posixpath.splitext(posixpath.basename(path))[0]
    return stem.replace("-", " ").replace("_", " ").strip().title()


def clean_text(value: Any, limit: int = 180) -> str:
    text = " ".join(as_string(value).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def namespace_reference(
    source_path: str, reference: str, documents: frozenset[str], prefix: str
) -> str:
    """Resolve a reference inside its own space, then add the space's catalog prefix."""
    value = reference.strip().strip("<>")
    if value.startswith(("http://", "https://", "mailto:")):
        return ""
    value = value.split("#", 1)[0].split("?", 1)[0].strip().replace("\\", "/")
    if not value or value.startswith("/"):
        return ""
    names = (
        [value] if value.endswith((".md", ".mdx")) else [f"{value}.md", f"{value}.mdx"]
    )
    base = posixpath.dirname(source_path)
    for candidate in [posixpath.join(base, name) for name in names] + names:
        normalized = posixpath.normpath(candidate)
        if normalized in documents:
            return prefix + normalized
    return ""


def resolve_references(
    derived: Mapping[str, Any], prefix: str, documents: frozenset[str]
) -> dict[str, Any]:
    """A derived row with its parent and related resolved inside its space's documents."""
    row = dict(derived)
    source_path = str(row["path"])[len(prefix) :]
    row["parent"] = (
        namespace_reference(source_path, row.pop("_parent_ref", ""), documents, prefix)
        or None
    )
    row["related"] = [
        ref
        for item in row.pop("_related_refs", [])
        if (ref := namespace_reference(source_path, item, documents, prefix))
    ]
    return row


def derive_source(source_path: str, text: str, prefix: str) -> dict[str, Any]:
    """One catalog source row, shaped as the generator writes it (references unresolved)."""
    metadata, has_frontmatter = parse_frontmatter(text)
    path = prefix + source_path
    links = [
        url
        for url in LINK_PATTERN.findall(text)
        if not url.startswith(("http://", "https://", "mailto:"))
    ]
    return {
        "path": path,
        "title": title_for(source_path, text, metadata),
        "description": clean_text(metadata.get("description")),
        "root_area": path.split("/", 1)[0] if "/" in path else "(root)",
        "document_type": infer_document_type(source_path, metadata),
        "status": infer_status(source_path, metadata),
        "created": as_string(metadata.get("created")),
        "updated": as_string(metadata.get("updated")),
        # Raw references; resolve_references() resolves them against the merged catalog,
        # so a target added later resolves without reading this document again.
        "_parent_ref": as_string(metadata.get("parent")),
        "_related_refs": as_string_list(metadata.get("related")),
        "parent": None,
        "related": [],
        "aliases": as_string_list(metadata.get("aliases")),
        "tags": as_string_list(metadata.get("tags")),
        "has_frontmatter": has_frontmatter,
        "internal_link_count": len(links),
    }


@dataclass(frozen=True)
class OverlayState:
    """One successful refresh: catalog path -> derived source row, per owned prefix."""

    generation: int
    spaces: tuple[str, ...]
    prefixes: tuple[str, ...]
    present: frozenset[str]  # every listed store document, as a catalog path
    rows: dict[str, dict[str, Any]] = field(repr=False)
    revision: str = ""  # sha256 over every included (path, sha256)
    refreshed_at: str = ""


def _utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class StoreCatalogOverlay:
    """Keep catalog rows for the store's spaces fresh, without blocking for long."""

    def __init__(
        self,
        store: Store,
        spaces: tuple[str, ...],
        *,
        path_filter: Callable[[str], bool],
        refresh_seconds: float = 60.0,
        wait_seconds: float = 1.0,
    ) -> None:
        self.store = store
        self.spaces = tuple(s for s in spaces if s in STORE_CATALOG_PREFIXES)
        self.path_filter = path_filter
        self.refresh_seconds = refresh_seconds
        self.wait_seconds = wait_seconds
        self._lock = RLock()
        self._refresh_lock = RLock()
        self._thread: Thread | None = None
        self._state: OverlayState | None = None
        self._dirty = True
        self._fresh_until = 0.0
        self._generation = 0
        # (space, path) -> (sha256, derived row) of the last refresh.
        self._cache: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}

    def invalidate(self) -> None:
        """A write went through this API: refresh on the next catalog read."""
        with self._lock:
            self._dirty = True

    def current(self) -> OverlayState | None:
        """The last good overlay, after starting (and briefly awaiting) a due refresh."""
        with self._lock:
            due = self._dirty or monotonic() >= self._fresh_until
            if due and (self._thread is None or not self._thread.is_alive()):
                self._dirty = False
                self._thread = Thread(target=self.refresh, daemon=True)
                self._thread.start()
            thread = self._thread
        if thread is not None and thread.is_alive() and self.wait_seconds > 0:
            thread.join(self.wait_seconds)
        with self._lock:
            return self._state

    def refresh(self) -> None:
        """List every owned space and derive rows for new or changed documents."""
        with self._refresh_lock:
            try:
                state = self._build()
            except Exception as exc:  # noqa: BLE001 - any store failure keeps the last good overlay
                LOG.warning(
                    "store catalog refresh failed (%s); serving the last good catalog",
                    type(exc).__name__,
                )
                with self._lock:
                    self._fresh_until = monotonic() + self.refresh_seconds
                return
            with self._lock:
                self._state = state
                self._fresh_until = monotonic() + self.refresh_seconds

    def _list(self, space: str, budget: int) -> list[Any]:
        metas: list[Any] = []
        after = ""
        while True:
            page = self.store.list(space, limit=LIST_PAGE, after=after)
            metas.extend(page.documents)
            if len(metas) > budget:
                raise StoreError(
                    503, "catalog_too_large", "store exceeds the catalog record limit"
                )
            if len(page.documents) < LIST_PAGE:
                return metas
            after = page.documents[-1].path

    def _eligible(self, source_path: str, media_type: str) -> bool:
        directories = source_path.split("/")[:-1]
        return (
            source_path.casefold().endswith((".md", ".mdx"))
            and media_type.startswith("text/")
            and not any(
                part in SKIP_DIR_NAMES or part.startswith(".") for part in directories
            )
            and self.path_filter(source_path)
        )

    def _build(self) -> OverlayState:
        rows: dict[str, dict[str, Any]] = {}
        present: set[str] = set()
        cache: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}
        digest = hashlib.sha256()
        for space in self.spaces:
            prefix = STORE_CATALOG_PREFIXES[space]
            metas = self._list(space, MAX_RECORDS - len(present))
            present.update(prefix + meta.path for meta in metas)
            eligible = [
                meta for meta in metas if self._eligible(meta.path, meta.media_type)
            ]
            included = {meta.path for meta in eligible}
            for meta in metas:
                # Held but not derived (a .md stored as binary) keeps its static row.
                if meta.path not in included and self.path_filter(meta.path):
                    digest.update(f"{prefix}{meta.path}\0kept\0".encode())
            for meta in eligible:
                key = (space, meta.path)
                cached = self._cache.get(key)
                if cached is None or cached[0] != meta.sha256:
                    try:
                        document = self.store.get(space, meta.path)
                    except StoreError as exc:
                        if exc.status == 404:  # deleted after the listing
                            present.discard(prefix + meta.path)
                            continue
                        raise
                    text = document.content.decode("utf-8", errors="replace")
                    cached = (
                        document.meta.sha256,
                        derive_source(meta.path, text, prefix),
                    )
                cache[key] = cached
                rows[prefix + meta.path] = cached[1]
                # Only included documents: an excluded path (diary/entries/) never
                # changes the revision.
                digest.update(f"{prefix}{meta.path}\0{cached[0]}\0".encode())
        with self._lock:
            self._generation += 1
            generation = self._generation
        self._cache = cache
        return OverlayState(
            generation=generation,
            spaces=self.spaces,
            prefixes=tuple(STORE_CATALOG_PREFIXES[space] for space in self.spaces),
            present=frozenset(present),
            rows=rows,
            revision=digest.hexdigest(),
            refreshed_at=_utc_now(),
        )


def merge_sources(
    static: list[Mapping[str, Any]],
    state: OverlayState,
    normalize: Callable[[Any], str | None],
) -> list[Mapping[str, Any]]:
    """The static catalog with the store authoritative under the owned prefixes.

    A static row under an owned prefix is replaced by the store's row, kept when the store
    holds that path but no row was derived (not Markdown text), and dropped when the store
    no longer holds it. The static row's graph fields fill in what the derived row lacks.
    """
    merged: list[Mapping[str, Any]] = []
    replaced: dict[str, Mapping[str, Any]] = {}
    for source in static:
        try:
            path = normalize(source.get("path"))
        except Exception:  # noqa: BLE001 - an invalid static path is dropped later as today
            path = None
        if not path or not path.startswith(state.prefixes):
            merged.append(source)
        elif path in state.rows:
            replaced[path] = source
        elif path in state.present:
            merged.append(source)
    known: dict[str, set[str]] = {prefix: set() for prefix in state.prefixes}
    for source in merged:
        try:
            path = normalize(source.get("path"))
        except Exception:  # noqa: BLE001 - an invalid static path is dropped later as today
            path = None
        for prefix in state.prefixes:
            if path and path.startswith(prefix):
                known[prefix].add(path[len(prefix) :])
    for path in state.rows:
        for prefix in state.prefixes:
            if path.startswith(prefix):
                known[prefix].add(path[len(prefix) :])
    documents = {prefix: frozenset(paths) for prefix, paths in known.items()}
    for path, derived in state.rows.items():
        prefix = next(item for item in state.prefixes if path.startswith(item))
        row = resolve_references(derived, prefix, documents[prefix])
        if (old := replaced.get(path)) is not None:
            for name in ("parent", "related", "internal_link_count"):
                if not row.get(name) and old.get(name):
                    row[name] = old[name]
        merged.append(row)
    return merged
