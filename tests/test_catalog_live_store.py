"""The catalog merges the live document store over the generated snapshot (catalog_overlay)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import server
from catalog_overlay import parse_frontmatter
from document_store import Document, MemoryStore, Page, StoreError
from server import CATALOG_SCHEMA_VERSION, KnowledgeApi

SPACE = "knowledge-base"


def write_catalog(tmp_path: Path, *documents: dict[str, Any]) -> Path:
    path = tmp_path / "document-catalog.json"
    path.write_text(
        json.dumps(
            {"schema_version": CATALOG_SCHEMA_VERSION, "documents": list(documents)}
        ),
        encoding="utf-8",
    )
    return path


def make(tmp_path: Path, store: MemoryStore | None, *documents: dict[str, Any]):
    api = KnowledgeApi(
        write_catalog(tmp_path, *documents),
        token="",
        environment="development",
        store=store,
    )
    if api.overlay is not None:
        api.overlay.wait_seconds = 5.0  # an in-memory refresh finishes long before
    return api


def put(api: KnowledgeApi, path: str, content: str) -> None:
    response = api.handle(
        "PUT",
        f"/api/v1/store/document?space={SPACE}&path={path}",
        body=json.dumps({"content": content}).encode(),
    )
    assert response.status in {200, 201}, response.payload


def search(api: KnowledgeApi, query: str = "") -> dict[str, Any]:
    response = api.handle("GET", "/api/v1/knowledge" + query)
    assert response.status == 200, response.payload
    return response.payload


def paths(payload: dict[str, Any]) -> list[str]:
    return [document["path"] for document in payload["documents"]]


STATIC = [
    {"path": "docs/a.md", "title": "Architecture A", "root_area": "docs"},
    {
        "path": "knowledge-base/notes/old.md",
        "title": "Old note",
        "root_area": "knowledge-base",
    },
]


def test_a_document_put_into_the_store_is_found_without_a_new_catalog(tmp_path):
    store = MemoryStore(spaces=(SPACE,))
    api = make(tmp_path, store, *STATIC)
    put(api, "notes/old.md", "# Old note\n")
    assert search(api)["summary"]["documents_total"] == 2

    put(
        api,
        "knowledge/creative/art-academy/README.md",
        "---\ntitle: Art Academy\ndescription: Drawing lessons\nstatus: active\n"
        "tags:\n  - art\n  - school\nrelated: [../../2026-12-17-chatgpt.md]\n---\n"
        "# Ignored heading\n[x](other.md)\n",
    )
    put(api, "knowledge/2026-12-17-chatgpt.md", "# ChatGPT web connected\n")

    payload = search(api, "?q=art%20academy")
    assert paths(payload) == ["knowledge-base/knowledge/creative/art-academy/README.md"]
    assert payload["summary"]["documents_total"] == 4
    assert payload["catalog"]["live_store"]["spaces"] == [SPACE]
    assert payload["catalog"]["live_store"]["documents"] == 3

    response = api.handle(
        "GET",
        "/api/v1/knowledge/document?path="
        "knowledge-base/knowledge/creative/art-academy/README.md",
    )
    document = response.payload["document"]
    assert document["title"] == "Art Academy"
    assert document["description"] == "Drawing lessons"
    assert document["status"] == "active"
    assert document["tags"] == ["art", "school"]
    assert document["root_area"] == "knowledge-base"
    assert document["document_type"] == "index"
    assert document["has_frontmatter"] is True
    assert document["internal_link_count"] == 1
    assert document["related"] == ["knowledge-base/knowledge/2026-12-17-chatgpt.md"]
    assert "content" not in document

    heading = search(api, "?q=chatgpt%20web")["documents"][0]
    assert heading["title"] == "ChatGPT web connected"


def test_a_static_row_whose_store_document_was_deleted_disappears(tmp_path):
    store = MemoryStore(spaces=(SPACE,))
    store.put(SPACE, "notes/kept.md", b"# Kept\n")
    api = make(
        tmp_path,
        store,
        *STATIC,
        {"path": "knowledge-base/notes/kept.md", "title": "Kept"},
    )
    payload = search(api)
    # old.md was never in the store: gone; the architecture row is not store-owned.
    assert paths(payload) == ["docs/a.md", "knowledge-base/notes/kept.md"]

    response = api.handle(
        "DELETE", f"/api/v1/store/document?space={SPACE}&path=notes/kept.md"
    )
    assert response.status == 200
    assert paths(search(api)) == ["docs/a.md"]
    assert search(api)["summary"]["documents_total"] == 1
    gone = api.handle(
        "GET", "/api/v1/knowledge/document?path=knowledge-base/notes/kept.md"
    )
    assert gone.status == 404


def test_static_graph_fields_fill_what_the_derived_row_lacks(tmp_path):
    store = MemoryStore(spaces=(SPACE,))
    store.put(SPACE, "notes/a.md", b"# A\n")
    store.put(SPACE, "notes/b.md", b"# B\n")
    api = make(
        tmp_path,
        store,
        {
            "path": "knowledge-base/notes/a.md",
            "related": ["knowledge-base/notes/b.md"],
            "parent": "knowledge-base/notes/b.md",
        },
        {"path": "knowledge-base/notes/b.md"},
    )
    a = api.handle(
        "GET", "/api/v1/knowledge/document?path=knowledge-base/notes/a.md"
    ).payload["document"]
    assert a["title"] == "A"
    assert a["related"] == ["knowledge-base/notes/b.md"]
    assert a["parent"] == "knowledge-base/notes/b.md"
    b = api.handle(
        "GET", "/api/v1/knowledge/document?path=knowledge-base/notes/b.md"
    ).payload["document"]
    assert b["children"] == ["knowledge-base/notes/a.md"]


def test_private_and_non_markdown_store_documents_stay_out(tmp_path):
    store = MemoryStore(spaces=(SPACE,))
    store.put(SPACE, "diary/entries/2026-12-17.md", b"# Private\n")
    store.put(SPACE, "diary/entries/README.md", b"# Diary boundary\n")
    store.put(SPACE, "notes/data.json", b"{}")
    store.put(SPACE, "notes/secrets/x.md", b"# Hidden\n")
    store.put(SPACE, "node_modules/pkg/README.md", b"# Vendored\n")
    api = make(tmp_path, store)
    assert paths(search(api)) == ["knowledge-base/diary/entries/README.md"]


class CountingStore(MemoryStore):
    def __init__(self) -> None:
        super().__init__(spaces=(SPACE,))
        self.gets: list[str] = []
        self.fail: Exception | None = None

    def list(self, space: str, **kwargs: Any) -> Page:
        if self.fail is not None:
            raise self.fail
        return super().list(space, **kwargs)

    def get(self, space: str, path: str, *, version: int | None = None) -> Document:
        self.gets.append(path)
        return super().get(space, path, version=version)


def test_an_unchanged_document_is_never_read_again(tmp_path):
    store = CountingStore()
    store.put(SPACE, "notes/a.md", b"# A\n")
    store.put(SPACE, "notes/b.md", b"# B\n")
    api = make(tmp_path, store)
    search(api)
    assert sorted(store.gets) == ["notes/a.md", "notes/b.md"]

    api.overlay.invalidate()
    search(api)
    assert sorted(store.gets) == ["notes/a.md", "notes/b.md"]

    put(api, "notes/b.md", "# B changed\n")
    payload = search(api, "?q=b%20changed")
    assert paths(payload) == ["knowledge-base/notes/b.md"]
    assert sorted(store.gets) == ["notes/a.md", "notes/b.md", "notes/b.md"]


@pytest.mark.parametrize(
    "error",
    [StoreError(503, "store_unavailable", "down"), ConnectionError("refused")],
)
def test_a_store_error_falls_back_to_the_catalog(tmp_path, error):
    store = CountingStore()
    store.fail = error
    api = make(tmp_path, store, *STATIC)
    payload = search(api)
    assert paths(payload) == ["docs/a.md", "knowledge-base/notes/old.md"]
    assert payload["catalog"]["live_store"]["refreshed_at"] is None

    # A good refresh, then the store goes down again: the last good merge is kept.
    store.fail = None
    store.put(SPACE, "notes/new.md", b"# New\n")
    api.overlay.invalidate()
    good = search(api)
    assert paths(good) == ["docs/a.md", "knowledge-base/notes/new.md"]
    store.fail = error
    api.overlay.invalidate()
    again = search(api)
    assert paths(again) == paths(good)
    assert again["catalog"]["live_store"] == good["catalog"]["live_store"]


def test_without_a_store_the_catalog_is_unchanged(tmp_path):
    api = make(tmp_path, None, *STATIC)
    assert api.overlay is None
    payload = search(api)
    assert paths(payload) == ["docs/a.md", "knowledge-base/notes/old.md"]
    assert "live_store" not in payload["catalog"]


def test_a_store_without_a_catalog_space_adds_no_overlay(tmp_path):
    api = make(tmp_path, MemoryStore(spaces=("architecture-docs",)), *STATIC)
    assert api.overlay is None
    assert "live_store" not in search(api)["catalog"]


def test_frontmatter_parser_reads_simple_values_and_lists():
    text = (
        "---\ntitle: 'Quoted'\ntags: [a, \"b\"]\naliases:\n  - one\n  - two\n"
        "unknown: x\nstatus:\n---\nbody\n"
    )
    assert parse_frontmatter(text) == (
        {"title": "Quoted", "tags": ["a", "b"], "aliases": ["one", "two"]},
        True,
    )
    assert parse_frontmatter("# no frontmatter\n") == ({}, False)
    assert parse_frontmatter("---\ntitle: open\n") == ({}, False)


def test_listing_pages_through_the_store_and_keeps_unparsed_static_rows(
    tmp_path, monkeypatch
):
    monkeypatch.setattr("catalog_overlay.LIST_PAGE", 2)
    store = MemoryStore(spaces=(SPACE,))
    for name in ("a", "b", "c", "d", "e_note-file"):
        store.put(SPACE, f"notes/{name}.md", b"no heading\n")
    store.put(SPACE, "notes/raw.md", b"\x00\x01", media_type="application/octet-stream")
    api = make(
        tmp_path,
        store,
        {"path": "knowledge-base/notes/raw.md", "title": "Raw (static)"},
        {"path": "../escape.md"},
    )
    payload = search(api, "?limit=100")
    assert len(payload["documents"]) == 6
    titles = {document["path"]: document["title"] for document in payload["documents"]}
    assert titles["knowledge-base/notes/raw.md"] == "Raw (static)"
    assert titles["knowledge-base/notes/e_note-file.md"] == "E Note File"
    assert payload["catalog"]["excluded_records"] == 1


def test_a_store_over_the_record_limit_keeps_the_catalog(tmp_path, monkeypatch):
    monkeypatch.setattr("catalog_overlay.MAX_RECORDS", 2)
    store = MemoryStore(spaces=(SPACE,))
    for name in ("a", "b", "c"):
        store.put(SPACE, f"notes/{name}.md", b"# x\n")
    api = make(tmp_path, store, *STATIC)
    assert paths(search(api)) == ["docs/a.md", "knowledge-base/notes/old.md"]


def test_a_merge_over_the_record_limit_serves_the_generated_catalog(
    tmp_path, monkeypatch
):
    monkeypatch.setattr("server.MAX_RECORDS", 2)
    store = MemoryStore(spaces=(SPACE,))
    for name in ("a", "b"):
        store.put(SPACE, f"notes/{name}.md", b"# x\n")
    api = make(tmp_path, store, *STATIC)
    assert paths(search(api)) == ["docs/a.md", "knowledge-base/notes/old.md"]


class RacingStore(MemoryStore):
    """A document deleted between the listing and the read; another read fails."""

    def get(self, space: str, path: str, *, version: int | None = None) -> Document:
        if path == "notes/gone.md":
            raise StoreError(404, "not_found", "document not found")
        if path == "notes/broken.md":
            raise StoreError(500, "store_error", "broken")
        return super().get(space, path, version=version)


def test_a_document_deleted_mid_refresh_is_skipped_and_other_errors_fall_back(
    tmp_path,
):
    store = RacingStore(spaces=(SPACE,))
    store.put(SPACE, "notes/gone.md", b"# Gone\n")
    store.put(SPACE, "notes/here.md", b"# Here\n")
    api = make(tmp_path, store)
    assert paths(search(api)) == ["knowledge-base/notes/here.md"]

    store.put(SPACE, "notes/broken.md", b"# Broken\n")
    api.overlay.invalidate()
    assert paths(search(api)) == ["knowledge-base/notes/here.md"]


def test_status_and_type_follow_the_generator_rules():
    from catalog_overlay import derive_source, resolve_references

    row = derive_source(
        "plans/archive/runbook-x.md",
        "---\ntags: [a, [b]]\naliases: x\nparent: https://example.com\n---\n",
        "knowledge-base/",
    )
    assert (row["status"], row["document_type"]) == ("historical", "runbook")
    assert resolve_references(row, "knowledge-base/", frozenset())["parent"] is None
    assert row["aliases"] == ["x"]


def detail_of(api: KnowledgeApi, path: str) -> dict[str, Any]:
    response = api.handle("GET", f"/api/v1/knowledge/document?path={path}")
    assert response.status == 200, response.payload
    return response.payload["document"]


def test_a_reference_to_a_document_added_later_resolves_without_a_reread(tmp_path):
    store = CountingStore()
    store.put(SPACE, "notes/a.md", b"---\nparent: hub.md\nrelated: [b.md]\n---\n# A\n")
    api = make(tmp_path, store)
    first = detail_of(api, "knowledge-base/notes/a.md")
    assert (first["parent"], first["related"]) == (None, [])

    put(api, "notes/hub.md", "# Hub\n")
    put(api, "notes/b.md", "# B\n")
    later = detail_of(api, "knowledge-base/notes/a.md")
    assert later["parent"] == "knowledge-base/notes/hub.md"
    assert later["related"] == ["knowledge-base/notes/b.md"]
    assert detail_of(api, "knowledge-base/notes/hub.md")["children"] == [
        "knowledge-base/notes/a.md"
    ]
    assert store.gets.count("notes/a.md") == 1


def test_a_document_gone_before_it_is_read_drops_its_static_row(tmp_path):
    store = RacingStore(spaces=(SPACE,))
    store.put(SPACE, "notes/gone.md", b"# Gone\n")
    api = make(
        tmp_path,
        store,
        {"path": "knowledge-base/notes/gone.md", "title": "Gone (static)"},
    )
    payload = search(api)
    assert paths(payload) == []
    assert payload["summary"]["documents_total"] == 0


def test_a_refused_merge_keeps_the_last_good_merge(tmp_path, monkeypatch):
    store = MemoryStore(spaces=(SPACE,))
    store.put(SPACE, "notes/a.md", b"# A\n")
    api = make(tmp_path, store, *STATIC)
    good = search(api)
    assert paths(good) == ["docs/a.md", "knowledge-base/notes/a.md"]

    monkeypatch.setattr("server.MAX_RECORDS", 2)
    put(api, "notes/b.md", "# B\n")
    again = search(api)
    assert paths(again) == paths(good)
    assert again["catalog"]["live_store"] == good["catalog"]["live_store"]


def test_excluded_documents_never_change_the_live_revision(tmp_path):
    store = MemoryStore(spaces=(SPACE,))
    store.put(SPACE, "notes/a.md", b"# A\n")
    api = make(tmp_path, store)
    before = search(api)["catalog"]["live_store"]["revision"]

    put(api, "diary/entries/2026-12-18.md", "# Private\n")
    assert search(api)["catalog"]["live_store"]["revision"] == before

    put(api, "notes/a.md", "# A changed\n")
    assert search(api)["catalog"]["live_store"]["revision"] != before


def test_block_scalars_give_their_text():
    text = (
        "---\ndescription: >-\n  Folded over\n  two lines.\n\ntitle: |\n"
        "  Line one\n  Line two\nignored: >\n  skipped\ntags: [a]\n---\n"
    )
    assert parse_frontmatter(text) == (
        {
            "description": "Folded over two lines.",
            "title": "Line one\nLine two",
            "tags": ["a"],
        },
        True,
    )
    assert parse_frontmatter("---\ndescription: |+\n---\n") == ({}, True)


def test_a_refused_merge_after_a_new_catalog_serves_the_new_catalog(
    tmp_path, monkeypatch
):
    store = MemoryStore(spaces=(SPACE,))
    store.put(SPACE, "notes/a.md", b"# A\n")
    api = make(tmp_path, store, *STATIC)
    old = search(api)["catalog"]["revision"]

    import os

    catalog = write_catalog(
        tmp_path, *STATIC, {"path": "docs/b.md"}, {"path": "docs/c.md"}
    )
    stat = catalog.stat()
    os.utime(catalog, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    monkeypatch.setattr("server.MAX_RECORDS", 3)
    payload = search(api)
    assert payload["catalog"]["revision"] != old
    assert sorted(paths(payload)) == [
        "docs/a.md",
        "docs/b.md",
        "docs/c.md",
        "knowledge-base/notes/old.md",
    ]


def test_a_refused_merge_is_not_rebuilt_on_every_request(tmp_path, monkeypatch):
    monkeypatch.setattr("server.MAX_RECORDS", 1)
    store = MemoryStore(spaces=(SPACE,))
    store.put(SPACE, "notes/a.md", b"# A\n")
    api = make(tmp_path, store, *STATIC)
    merges: list[int] = []
    real_merge = server.merge_sources

    def counting_merge(*args):
        merges.append(1)
        return real_merge(*args)

    monkeypatch.setattr("server.merge_sources", counting_merge)
    first = search(api)
    second = search(api)
    assert paths(first) == paths(second) == ["docs/a.md", "knowledge-base/notes/old.md"]
    assert len(merges) == 1


def test_a_held_binary_markdown_document_counts_in_the_revision(tmp_path):
    store = MemoryStore(spaces=(SPACE,))
    store.put(SPACE, "notes/a.md", b"# A\n")
    store.put(SPACE, "notes/raw.md", b"\x00", media_type="application/octet-stream")
    api = make(tmp_path, store, {"path": "knowledge-base/notes/raw.md", "title": "Raw"})
    before = search(api)
    assert "knowledge-base/notes/raw.md" in paths(before)
    store.delete(SPACE, "notes/raw.md")
    api.overlay.invalidate()
    after = search(api)
    assert "knowledge-base/notes/raw.md" not in paths(after)
    assert (
        after["catalog"]["live_store"]["revision"]
        != before["catalog"]["live_store"]["revision"]
    )
