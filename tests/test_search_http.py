"""SPEC-004 over the API handler, the real HTTP transport and scripts/store_index.py."""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import httpx
import pytest
from search_fixtures import DOCS, SPACE, TOY_MODEL, toy_vector

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import store_index  # noqa: E402 - after scripts/ is on sys.path
import store_sync  # noqa: E402

from document_store import MemoryStore  # noqa: E402
from server import (  # noqa: E402
    CATALOG_SCHEMA_VERSION,
    MAX_SEARCH_BYTES,
    KnowledgeApi,
    KnowledgeRequestHandler,
)

SEARCH = f"/api/v1/store/search?space={SPACE}"
INDEX = f"/api/v1/store/index?space={SPACE}"


def make_api(tmp_path: Path, store: MemoryStore | None = None) -> KnowledgeApi:
    catalog = tmp_path / "catalog.json"
    catalog.write_text(
        json.dumps({"schema_version": CATALOG_SCHEMA_VERSION, "documents": []}),
        encoding="utf-8",
    )
    return KnowledgeApi(
        catalog,
        token="",
        environment="development",
        store=store or MemoryStore(spaces=(SPACE,)),
    )


@pytest.fixture
def api(tmp_path: Path) -> KnowledgeApi:
    api = make_api(tmp_path)
    for path, text in DOCS.items():
        created = api.handle(
            "PUT",
            f"/api/v1/store/document?space={SPACE}&path={path}",
            body=json.dumps({"content": text}).encode(),
        )
        assert created.status == 201
    return api


def post(api: KnowledgeApi, payload: Any) -> Any:
    return api.handle("POST", SEARCH, body=json.dumps(payload).encode())


def test_search_answers_a_thai_question_over_the_api(api: KnowledgeApi) -> None:
    response = post(api, {"q": "ฐานข้อมูลสำรองไว้ที่ไหน", "limit": 3})
    assert response.status == 200
    assert response.payload["space"] == SPACE
    assert response.payload["mode"] == "keyword"
    top = response.payload["results"][0]
    assert set(top) == {
        "path",
        "title",
        "heading",
        "passage",
        "score",
        "version",
        "matched",
    }
    assert top["path"] == "ops/backup.md"
    assert top["title"] == "นโยบายสำรองข้อมูล"
    assert "Cloudflare R2" in top["passage"]
    assert len(response.payload["results"]) <= 3


def test_the_index_routes_build_embeddings_and_search_by_meaning(
    api: KnowledgeApi,
) -> None:
    status = api.handle("GET", INDEX).payload["index"]
    assert status == {
        "documents": len(DOCS),
        "indexed_documents": len(DOCS),
        "chunks": len(DOCS),
        "embedded_chunks": 0,
    }
    pending = api.handle(
        "GET", f"/api/v1/store/index/pending?space={SPACE}&model={TOY_MODEL}&limit=100"
    )
    chunks = pending.payload["chunks"]
    assert len(chunks) == len(DOCS)
    assert set(chunks[0]) == {"path", "version", "seq", "text"}
    stored = api.handle(
        "PUT",
        f"/api/v1/store/index/embeddings?space={SPACE}",
        body=json.dumps(
            {
                "model": TOY_MODEL,
                "items": [
                    {
                        "path": c["path"],
                        "version": c["version"],
                        "seq": c["seq"],
                        "embedding": toy_vector(c["text"]),
                    }
                    for c in chunks
                ],
            }
        ).encode(),
    )
    assert (stored.status, stored.payload["updated"]) == (200, len(DOCS))
    question = "ถ้าเซิร์ฟเวอร์พังจะกู้คืนระบบอย่างไร"
    found = post(
        api, {"q": question, "embedding": toy_vector(question), "model": TOY_MODEL}
    )
    assert found.payload["mode"] == "hybrid"
    top = found.payload["results"][0]
    assert top["path"] == "en/disaster-recovery.md"
    assert top["matched"] == ["meaning"]
    assert 0 < top["similarity"] <= 1
    embedded = api.handle("GET", f"{INDEX}&model={TOY_MODEL}").payload["index"]
    assert embedded["embedded_chunks"] == len(DOCS)
    again = api.handle(
        "PUT", f"/api/v1/store/index/documents?space={SPACE}&rebuild=1&limit=4"
    )
    assert again.payload == {"space": SPACE, "indexed": 4, "next": "notes/deploy.md"}


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        (None, "invalid_json"),
        ([], "invalid_body"),
        ({}, "invalid_body"),
        ({"q": 5}, "invalid_body"),
        ({"q": "ok", "limit": "3"}, "invalid_body"),
        ({"q": "ok", "limit": True}, "invalid_body"),
        ({"q": "ok", "prefix": 1}, "invalid_body"),
        ({"q": "ok", "model": 1}, "invalid_body"),
        ({"q": "ok", "extra": 1}, "invalid_body"),
        ({"q": "ok", "embedding": "x", "model": TOY_MODEL}, "invalid_embedding"),
        ({"q": " "}, "invalid_query"),
        ({"q": "ok", "limit": 99}, "invalid_limit"),
    ],
)
def test_a_bad_search_body_is_a_400(api: KnowledgeApi, payload: Any, code: str) -> None:
    body = b"not json" if payload is None else json.dumps(payload).encode()
    response = api.handle("POST", SEARCH, body=body)
    assert response.status == 400
    assert response.payload["error"]["code"] == code


def test_bad_index_requests_and_methods(api: KnowledgeApi) -> None:
    embeddings = f"/api/v1/store/index/embeddings?space={SPACE}"
    good = {"path": "ops/backup.md", "version": 1, "seq": 0, "embedding": [0.1] * 8}
    for payload in (
        {"model": TOY_MODEL},
        {"model": 1, "items": []},
        {"model": TOY_MODEL, "items": ["x"]},
        {"model": TOY_MODEL, "items": [{**good, "extra": 1}]},
        {"model": TOY_MODEL, "items": [{**good, "version": "1"}]},
        {"model": TOY_MODEL, "items": [{**good, "seq": True}]},
        {"model": TOY_MODEL, "items": [{**good, "embedding": "x"}]},
        {"model": TOY_MODEL, "items": [{**good, "path": 1}]},
    ):
        response = api.handle("PUT", embeddings, body=json.dumps(payload).encode())
        assert (response.status, response.payload["error"]["code"]) == (
            400,
            "invalid_body",
        ), payload
    bad_path = {"model": TOY_MODEL, "items": [{**good, "path": "../x"}]}
    refused = api.handle("PUT", embeddings, body=json.dumps(bad_path).encode())
    assert refused.payload["error"]["code"] == "invalid_path"
    assert api.handle("GET", SEARCH).status == 405
    assert api.handle("POST", INDEX).status == 405
    missing = api.handle("GET", f"/api/v1/store/index/pending?space={SPACE}")
    assert missing.payload["error"]["code"] == "missing_model"
    rebuild = api.handle(
        "PUT", f"/api/v1/store/index/documents?space={SPACE}&rebuild=yes"
    )
    assert rebuild.payload["error"]["code"] == "invalid_rebuild"
    assert api.handle("POST", "/api/v1/store/search").status == 400  # no space


def test_search_without_a_store_is_a_503(tmp_path: Path) -> None:
    catalog = tmp_path / "catalog.json"
    catalog.write_text(
        json.dumps({"schema_version": CATALOG_SCHEMA_VERSION, "documents": []}),
        encoding="utf-8",
    )
    api = KnowledgeApi(catalog, token="", environment="development")
    response = api.handle("POST", SEARCH, body=b'{"q": "x"}')
    assert (response.status, response.payload["error"]["code"]) == (
        503,
        "store_unavailable",
    )


@pytest.fixture
def http_server(api: KnowledgeApi) -> Iterator[tuple[str, int]]:
    handler = type("Handler", (KnowledgeRequestHandler,), {"api": api, "gateway": None})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield "127.0.0.1", server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


def test_search_over_real_http_reads_a_small_body_only(
    http_server: tuple[str, int],
) -> None:
    connection = HTTPConnection(*http_server, timeout=5)
    try:
        body = json.dumps({"q": "ควรเข้านอนกี่โมง"}).encode()
        connection.request(
            "POST", SEARCH, body=body, headers={"Content-Type": "application/json"}
        )
        response = connection.getresponse()
        payload = json.loads(response.read())
        assert response.status == 200
        assert payload["results"][0]["path"] == "health/sleep.md"
    finally:
        connection.close()
    connection = HTTPConnection(*http_server, timeout=5)
    try:
        connection.putrequest("POST", SEARCH)
        connection.putheader("Content-Length", str(MAX_SEARCH_BYTES + 1))
        connection.endheaders()
        response = connection.getresponse()
        assert response.status == 413
        assert json.loads(response.read())["error"]["code"] == "request_too_large"
    finally:
        connection.close()


# --- scripts/store_index.py -----------------------------------------------------------------


class ToyModel:
    name = TOY_MODEL

    def __init__(self) -> None:
        self.calls: list[tuple[int, str]] = []

    def embed(self, texts: list[str], *, kind: str) -> list[list[float]]:
        self.calls.append((len(texts), kind))
        return [toy_vector(text) for text in texts]


def client_for(api: KnowledgeApi) -> store_sync.StoreClient:
    def handle(request: httpx.Request) -> httpx.Response:
        response = api.handle(
            request.method,
            str(request.url.raw_path.decode()),
            headers=dict(request.headers),
            body=request.content or None,
        )
        return httpx.Response(response.status, json=response.payload)

    http = httpx.Client(
        transport=httpx.MockTransport(handle), base_url="https://api.test"
    )
    return store_sync.StoreClient(http, read_token=lambda: "r", write_token=lambda: "w")


def test_the_indexer_builds_the_first_index_and_is_safe_to_run_again(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """AC-09: documents stored before the index existed become searchable by meaning."""
    store = MemoryStore(spaces=(SPACE,), index_on_write=False)
    api = make_api(tmp_path, store)
    for path, text in DOCS.items():
        store.put(SPACE, path, text.encode())
    client, model = client_for(api), ToyModel()

    assert store_index.main(["status"], client=client, model=model) == 0
    assert f"0/{len(DOCS)} documents chunked" in capsys.readouterr().out

    assert store_index.main(["run"], client=client, model=model) == 0
    out = capsys.readouterr().out
    assert f"chunked {len(DOCS)} documents" in out
    assert f"embedded {len(DOCS)} chunks with {TOY_MODEL}; left 0" in out
    assert f"{len(DOCS)}/{len(DOCS)} documents chunked" in out
    assert "สำรอง" not in out  # counts only, never document text

    model.calls.clear()
    assert store_index.main(["run"], client=client, model=model) == 0
    assert "chunked 0 documents" in capsys.readouterr().out
    assert model.calls == []  # nothing to embed the second time

    question = "ถ้าเซิร์ฟเวอร์พังจะกู้คืนระบบอย่างไร"
    assert store_index.main(["search", question], client=client, model=model) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0] == "mode: hybrid"
    assert "en/disaster-recovery.md" in out.splitlines()[1]

    store.index_on_write = True
    store.put(SPACE, "notes/new.md", "# ใหม่\n\nบันทึกการประชุม\n".encode())
    assert store_index.main([], client=client, model=model) == 0  # run is the default
    assert "embedded 1 chunks" in capsys.readouterr().out

    assert store_index.main(["rebuild"], client=client, model=model) == 0
    out = capsys.readouterr().out
    assert f"chunked {len(DOCS) + 1} documents" in out
    assert f"embedded {len(DOCS) + 1} chunks" in out

    assert store_index.main(["run", "--no-embed"], client=client) == 0
    with pytest.raises(SystemExit):
        store_index.main(["search"], client=client, model=model)
    with pytest.raises(SystemExit):
        store_index.main(["run", "extra"], client=client, model=model)


def test_the_indexer_stops_when_vectors_are_not_accepted(tmp_path: Path) -> None:
    """A chunk whose vector the API does not store is tried once per run, never forever."""
    store = MemoryStore(spaces=(SPACE,))
    api = make_api(tmp_path, store)
    store.put(SPACE, "notes/a.md", b"# A\n\ntext\n")
    client = client_for(api)

    class Racing(ToyModel):
        def embed(self, texts: list[str], *, kind: str) -> list[list[float]]:
            # The document changes while its chunk is being embedded.
            store.put(SPACE, "notes/a.md", f"# A\n\ntext {len(self.calls)}\n".encode())
            return super().embed(texts, kind=kind)

    model = Racing()
    assert store_index.embed_pending(client, SPACE, model) == (0, 1)
    assert (
        store_index.main(["run"], client=client, model=model) == 1
    )  # not complete yet


def test_the_indexer_reports_a_missing_model_and_api_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import embedder

    api = make_api(tmp_path)
    client = client_for(api)

    def unavailable(*, download: bool) -> Any:
        raise embedder.EmbedderUnavailable("the model is not here")

    monkeypatch.setattr(store_index, "load_model", unavailable)
    assert store_index.main(["run"], client=client) == 2
    assert "cannot embed: the model is not here" in capsys.readouterr().err
    assert store_index.main(["status"], client=client) == 0  # status needs no model
    assert "embedded" not in capsys.readouterr().out
    assert store_index.main(["search", "anything"], client=client) == 0
    assert capsys.readouterr().out.strip() == "mode: keyword"
    assert store_index.main(["status", "--space", "nope"], client=client) == 2
    assert "404" in capsys.readouterr().err
