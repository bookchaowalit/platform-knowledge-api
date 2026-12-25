"""Store writes after the 2026-12-18 deploy: every PUT answered 503 in a few ms.

The 93-byte body was ``writes_disabled`` (no writer keys configured), not the catalog
overlay. These tests pin that signature, the startup line that now names it, and that a
PUT through a real Postgres store succeeds while the overlay's first refresh is running.
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from pathlib import Path
from typing import Any

import pytest

import server
from document_store import Document, PostgresStore
from server import CATALOG_SCHEMA_VERSION, KnowledgeApi, KnowledgeRequestHandler

SPACE = "knowledge-base"
DOC = f"/api/v1/store/document?space={SPACE}&path=notes/new.md"


@pytest.fixture
def catalog(tmp_path: Path) -> Path:
    path = tmp_path / "document-catalog.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": CATALOG_SCHEMA_VERSION,
                "documents": [{"path": "docs/a.md", "title": "A"}],
            }
        ),
        encoding="utf-8",
    )
    return path


def wire(payload: dict[str, Any]) -> bytes:
    # The HTTP transport's encoding (KnowledgeRequestHandler._write).
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()


def test_the_production_503_was_writes_disabled(catalog: Path, monkeypatch) -> None:
    monkeypatch.delenv("KNOWLEDGE_API_AUTH_WRITE_KEYS", raising=False)
    api = KnowledgeApi(catalog, environment="production", store=None)
    refusal = api.preauthorize("PUT", DOC, {"authorization": "Bearer x"})
    assert refusal is not None
    assert refusal.status == 503
    assert refusal.payload["error"]["code"] == "writes_disabled"
    assert len(wire(refusal.payload)) == 93  # the size every failed PUT returned
    unavailable = {
        "error": {
            "code": "catalog_unavailable",
            "message": "Knowledge catalog could not be read",
        }
    }
    assert len(wire(unavailable)) == 88
    assert api.write_status() == "disabled (KNOWLEDGE_API_AUTH_WRITE_KEYS is not set)"


def test_write_status_names_invalid_and_development_setups(
    catalog: Path, monkeypatch
) -> None:
    monkeypatch.setenv("KNOWLEDGE_API_AUTH_WRITE_KEYS", "not a key")
    assert (
        KnowledgeApi(catalog, environment="production").write_status()
        == "disabled (KNOWLEDGE_API_AUTH_WRITE_KEYS is invalid)"
    )
    monkeypatch.delenv("KNOWLEDGE_API_AUTH_WRITE_KEYS")
    for name in ("ISSUER", "PUBLIC_KEY", "EXTRA_PUBLIC_KEY", "SUBJECTS"):
        monkeypatch.delenv(f"KNOWLEDGE_API_AUTH_{name}", raising=False)
    assert (
        KnowledgeApi(catalog, token="local", environment="development").write_status()
        == "development token"
    )
    # No token at all: writes need no credentials, and the log must say so.
    assert (
        KnowledgeApi(catalog, token="", environment="development").write_status()
        == "open, no credentials (development without KNOWLEDGE_API_TOKEN)"
    )


def test_startup_prints_the_write_status(catalog: Path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("KNOWLEDGE_API_AUTH_WRITE_KEYS", raising=False)
    monkeypatch.setattr(
        KnowledgeRequestHandler,
        "api",
        KnowledgeApi(catalog, environment="production", store=None),
    )
    monkeypatch.setattr("sys.argv", ["server.py", "--port", "3999"])

    class Stop(Exception):
        pass

    class FakeServer:
        def __init__(self, *args: Any) -> None:
            pass

        def serve_forever(self) -> None:
            raise Stop

        def server_close(self) -> None:
            pass

    monkeypatch.setattr(server, "ThreadingHTTPServer", FakeServer)
    with pytest.raises(Stop):
        server.main()
    assert (
        "store writes: disabled (KNOWLEDGE_API_AUTH_WRITE_KEYS is not set)"
        in capsys.readouterr().out
    )


def test_the_catalog_unavailable_branch_logs_the_error_type(
    catalog: Path, monkeypatch, caplog
) -> None:
    api = KnowledgeApi(catalog, token="", environment="development", store=None)

    def broken(*args: Any) -> Any:
        raise TypeError("secret detail")

    monkeypatch.setattr(api, "_overview", broken)
    with caplog.at_level(logging.WARNING, logger="knowledge-api"):
        response = api.handle("GET", "/api/v1/knowledge")
    assert response.payload["error"]["code"] == "catalog_unavailable"
    assert "(TypeError)" in caplog.text
    assert "secret detail" not in caplog.text


@pytest.fixture
def postgres(database_url: str):
    schema = f"t_{uuid.uuid4().hex[:10]}"
    store = PostgresStore(database_url, spaces=(SPACE,), schema=schema)
    store.migrate()
    try:
        yield store
    finally:
        store.drop_schema()
        store.close()


def test_a_put_succeeds_while_the_first_overlay_refresh_runs(
    catalog: Path, postgres: PostgresStore
) -> None:
    for index in range(30):
        postgres.put(SPACE, f"notes/{index:02}.md", f"# Note {index}\n".encode())
    started, release = threading.Event(), threading.Event()
    timed_out: list[str] = []
    real_get = postgres.get

    def slow_get(space: str, path: str, *, version: int | None = None) -> Document:
        # Hold a pooled connection the way a long read would.
        with postgres.pool.connection():
            started.set()
            if not release.wait(10):
                # The PUT did not finish while this connection was held.
                timed_out.append(path)
        return real_get(space, path, version=version)

    postgres.get = slow_get  # type: ignore[method-assign]
    api = KnowledgeApi(catalog, token="", environment="development", store=postgres)
    assert api.overlay is not None
    api.overlay.wait_seconds = 0
    # Right after start: the first catalog read kicks off the refresh.
    assert api.handle("GET", "/api/v1/knowledge").status == 200
    assert started.wait(10)

    created = api.handle(
        "PUT", DOC, body=json.dumps({"content": "# New\n", "if_version": 0}).encode()
    )
    assert created.status == 201, created.payload
    # The PUT finished while the refresh still held its connection, not after a timeout.
    assert not timed_out
    release.set()
    assert api.overlay._thread is not None
    api.overlay._thread.join(30)

    stored = api.handle("GET", DOC)
    assert stored.payload["document"]["content"] == "# New\n"
    api.overlay.wait_seconds = 30
    found = api.handle("GET", "/api/v1/knowledge?q=new").payload
    assert "knowledge-base/notes/new.md" in [d["path"] for d in found["documents"]]
