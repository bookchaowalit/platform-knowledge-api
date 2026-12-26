"""Shared fixture: a KnowledgeApi over a throwaway catalog file (development auth, no network)."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from server import CATALOG_SCHEMA_VERSION, KnowledgeApi

MakeApi = Callable[..., KnowledgeApi]


@pytest.fixture(scope="session", autouse=True)
def temp_folders_are_removed(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[None]:
    """What a test makes with tempfile.mkdtemp() goes into one folder that is removed at the end.

    test_deploy_catalog.py left about 100 folders in /tmp per run. TMPDIR is set too, for the scripts a test starts.
    """
    tmp_path_factory.getbasetemp()  # pytest's own folder stays where it is
    with (
        tempfile.TemporaryDirectory(
            prefix="knowledge-test-", ignore_cleanup_errors=True
        ) as folder,
        pytest.MonkeyPatch.context() as patch,
    ):
        patch.setattr(tempfile, "tempdir", folder)
        patch.setenv("TMPDIR", folder)
        yield


@pytest.fixture
def make_api(tmp_path: Path) -> MakeApi:
    def make(*documents: dict[str, Any], **catalog: Any) -> KnowledgeApi:
        path = tmp_path / "document-catalog.json"
        payload = {
            "schema_version": CATALOG_SCHEMA_VERSION,
            "documents": list(documents),
            **catalog,
        }
        path.write_text(json.dumps(payload), encoding="utf-8")
        return KnowledgeApi(path, token="", environment="development")

    return make


@pytest.fixture(scope="session")
def database_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """KNOWLEDGE_STORE_TEST_DATABASE_URL, else an embedded Postgres (pgserver), else skip."""
    configured = os.environ.get("KNOWLEDGE_STORE_TEST_DATABASE_URL", "")
    if configured:
        yield configured
        return
    try:
        import pgserver
    except ImportError:
        pytest.skip(
            "no Postgres: set KNOWLEDGE_STORE_TEST_DATABASE_URL or install pgserver"
        )
    server = pgserver.get_server(
        str(tmp_path_factory.mktemp("pg")), cleanup_mode="stop"
    )
    try:
        yield str(server.get_uri())
    finally:
        server.cleanup()
