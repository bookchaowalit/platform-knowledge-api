"""SPEC-002 store routes over the API handler and the real HTTP transport (in-memory store)."""

from __future__ import annotations

import base64
import json
import time
import uuid
from collections.abc import Iterator
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import jwt
import psycopg
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from psycopg.conninfo import make_conninfo
from service_auth import AuthPolicy

import gateway
import server as knowledge_server
from document_store import MemoryStore, PostgresStore
from server import (
    CATALOG_SCHEMA_VERSION,
    MAX_REQUEST_BYTES,
    KnowledgeApi,
    KnowledgeRequestHandler,
)

SPACE = "knowledge-base"
DOC = f"/api/v1/store/document?space={SPACE}&path=notes/a.md"


@pytest.fixture
def catalog(tmp_path: Path) -> Path:
    path = tmp_path / "document-catalog.json"
    path.write_text(
        json.dumps({"schema_version": CATALOG_SCHEMA_VERSION, "documents": []}),
        encoding="utf-8",
    )
    return path


def dev_api(catalog: Path, store: MemoryStore | None = None) -> KnowledgeApi:
    return KnowledgeApi(
        catalog,
        token="",
        environment="development",
        store=store or MemoryStore(spaces=(SPACE,)),
    )


def body(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload).encode()


def test_put_get_list_history_and_delete_over_the_api(catalog: Path) -> None:
    api = dev_api(catalog)
    created = api.handle("PUT", DOC, body=body({"content": "# A\n", "if_version": 0}))
    assert created.status == 201
    assert created.payload["document"]["version"] == 1
    assert created.payload["changed"] is True

    read = api.handle("GET", DOC)
    assert read.status == 200
    assert read.payload["document"]["content"] == "# A\n"
    assert read.payload["document"]["encoding"] == "utf-8"

    png = b"\x89PNG\r\n\x1a\n\xff"
    image = f"/api/v1/store/document?space={SPACE}&path=assets/x.png"
    encoded = base64.b64encode(png).decode()
    assert (
        api.handle("PUT", image, body=body({"content_base64": encoded})).status == 201
    )
    assert api.handle("GET", image).payload["document"]["content_base64"] == encoded

    same = api.handle("PUT", DOC, body=body({"content": "# A\n"}))
    assert (same.status, same.payload["changed"]) == (200, False)

    listed = api.handle("GET", f"/api/v1/store/documents?space={SPACE}&prefix=notes/")
    assert listed.status == 200
    assert [d["path"] for d in listed.payload["documents"]] == ["notes/a.md"]
    assert "content" not in listed.payload["documents"][0]
    assert listed.payload["total"] == 1

    stale = api.handle("PUT", DOC, body=body({"content": "x", "if_version": 7}))
    assert (stale.status, stale.payload["error"]["code"]) == (409, "version_conflict")

    deleted = api.handle("DELETE", DOC + "&if_version=1")
    assert deleted.status == 200
    assert deleted.payload["document"]["deleted"] is True
    assert api.handle("GET", DOC).status == 404
    old = api.handle("GET", DOC + "&version=1")
    assert old.payload["document"]["content"] == "# A\n"
    history = api.handle("GET", f"/api/v1/store/history?space={SPACE}&path=notes/a.md")
    assert [v["version"] for v in history.payload["versions"]] == [1, 2]


@pytest.mark.parametrize(
    ("method", "target", "payload", "status", "code"),
    [
        ("PUT", DOC, b"not json", 400, "invalid_json"),
        (
            "PUT",
            DOC,
            body({"content": "a", "content_base64": "YQ=="}),
            400,
            "invalid_body",
        ),
        ("PUT", DOC, body({}), 400, "invalid_body"),
        ("PUT", DOC, body({"content_base64": "***"}), 400, "invalid_body"),
        ("PUT", DOC, body({"content": "a", "extra": 1}), 400, "invalid_body"),
        ("PUT", DOC, body({"content": "a", "if_version": "1"}), 400, "invalid_body"),
        (
            "PUT",
            DOC,
            body({"content": "a", "visibility": "team"}),
            400,
            "invalid_visibility",
        ),
        (
            "GET",
            "/api/v1/store/document?space=knowledge-base",
            None,
            400,
            "missing_path",
        ),
        ("GET", "/api/v1/store/document?path=a.md", None, 400, "missing_space"),
        ("GET", DOC + "&version=x", None, 400, "invalid_version"),
        (
            "GET",
            "/api/v1/store/document?space=nope&path=a.md",
            None,
            404,
            "unknown_space",
        ),
        (
            "GET",
            "/api/v1/store/document?space=knowledge-base&path=../a.md",
            None,
            400,
            "invalid_path",
        ),
        (
            "GET",
            f"/api/v1/store/documents?space={SPACE}&limit=0",
            None,
            400,
            "invalid_limit",
        ),
        ("POST", DOC, body({"content": "a"}), 405, "method_not_allowed"),
    ],
)
def test_bad_store_requests_have_stable_codes(
    catalog: Path,
    method: str,
    target: str,
    payload: bytes | None,
    status: int,
    code: str,
) -> None:
    response = dev_api(catalog).handle(method, target, body=payload)
    assert (response.status, response.payload["error"]["code"]) == (status, code)


def test_without_a_database_the_store_is_a_503(
    catalog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KNOWLEDGE_STORE_DATABASE_URL", raising=False)
    api = KnowledgeApi(catalog, token="", environment="development")
    response = api.handle("GET", DOC)
    assert (response.status, response.payload["error"]["code"]) == (
        503,
        "store_unavailable",
    )
    # Readiness keeps its catalog and auth verdict; the store is only reported.
    ready = api.handle("GET", "/ready")
    assert ready.payload["source"] == "available"
    assert ready.payload["store"] == "disabled"
    store_ready = api.handle("GET", "/ready/store")
    assert (store_ready.status, store_ready.payload["store"]) == (503, "disabled")
    down = api.handle("GET", "/readyz")
    assert (down.status, down.payload) == (503, {"status": "not_ready"})
    configured = dev_api(catalog).handle("GET", "/ready")
    assert configured.payload["store"] == "available"
    up = dev_api(catalog).handle("GET", "/readyz")
    assert (up.status, up.payload) == (200, {"status": "ready"})


class Keys:
    def __init__(self) -> None:
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.public = (
            self.key.public_key()
            .public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            .decode()
        )

    def policy(self, scope: str) -> AuthPolicy:
        return AuthPolicy(
            "https://solo.example",
            "knowledge-api",
            self.public,
            frozenset({"fixture-owner"}),
            scope,
        )

    def headers(self, scope: str) -> dict[str, str]:
        now = int(time.time())
        claims = {
            "iss": "https://solo.example",
            "aud": "knowledge-api",
            "sub": "fixture-owner",
            "tenant_id": "owner",
            "scope": scope,
            "iat": now,
            "nbf": now,
            "exp": now + 60,
            "jti": f"fixture-{scope}-{id(self)}",
        }
        return {
            "Authorization": "Bearer " + jwt.encode(claims, self.key, algorithm="RS256")
        }


def test_writes_need_the_write_scope_and_reads_the_read_scope(catalog: Path) -> None:
    keys = Keys()
    api = KnowledgeApi(
        catalog,
        environment="production",
        auth_policy=keys.policy("knowledge:read"),
        write_policy=keys.policy("knowledge:write"),
        store=MemoryStore(spaces=(SPACE,)),
    )
    read, write = keys.headers("knowledge:read"), keys.headers("knowledge:write")
    payload = body({"content": "x"})
    assert api.handle("PUT", DOC, body=payload).status == 401
    assert api.handle("PUT", DOC, headers=read, body=payload).status == 403
    assert api.handle("DELETE", DOC, headers=read).status == 403
    assert api.handle("PUT", DOC, headers=write, body=payload).status == 201
    assert api.handle("GET", DOC, headers=write).status == 403
    assert api.handle("GET", DOC, headers=read).status == 200
    assert (
        api.handle("GET", f"/api/v1/store/documents?space={SPACE}", headers=read).status
        == 200
    )
    # The catalog keeps its own read scope.
    assert api.handle("GET", "/api/v1/knowledge", headers=write).status == 403


def test_store_readiness_is_public_under_gateway_enforcement(tmp_path: Path) -> None:
    keys = Keys()

    class Handler(KnowledgeRequestHandler):
        gateway = gateway.GatewayCheck("knowledge", "enforce", bytes(32))
        api = KnowledgeApi(
            tmp_path / "absent.json",
            environment="production",
            auth_policy=keys.policy("knowledge:read"),
            write_policy=keys.policy("knowledge:write"),
            store=MemoryStore(spaces=(SPACE,)),
        )

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            conn.request("GET", "/ready/store")
            response = conn.getresponse()
            assert response.status == 200
            assert response.getheader("Cache-Control") == "no-store"
            assert json.loads(response.read()) == {
                "status": "ready",
                "auth": "ready",
                "store": "available",
            }
            conn.request("GET", "/ready")
            response = conn.getresponse()
            assert response.status == 503
            response.read()
        finally:
            conn.close()
            server.shutdown()
            thread.join(2)


def test_store_readiness_requires_both_jwt_policies(catalog: Path) -> None:
    api = KnowledgeApi(
        catalog,
        environment="production",
        auth_policy=Keys().policy("knowledge:read"),
        write_policy=AuthPolicy("", "", "", frozenset(), "knowledge:write"),
        store=MemoryStore(spaces=(SPACE,)),
    )

    assert api.handle("GET", "/ready").status == 200
    result = api.handle("GET", "/ready/store")
    assert (result.status, result.payload["auth"]) == (503, "disabled")


def test_store_readiness_checks_migrations_and_runtime_grants(
    database_url: str, catalog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from store_migrate import apply_grants

    monkeypatch.setattr(knowledge_server, "STORE_PROBE_TTL", 0)
    keys = Keys()
    suffix = uuid.uuid4().hex[:12]
    schema, role = f"t_{suffix}", f"runtime_{suffix}"
    with psycopg.connect(database_url, autocommit=True) as owner:
        owner.execute(f"CREATE ROLE {role}")
        runtime = PostgresStore(
            make_conninfo(database_url, options=f"-c role={role}"),
            spaces=(SPACE,),
            schema=schema,
        )
        migrator = PostgresStore(database_url, spaces=(SPACE,), schema=schema)
        try:
            owner.execute(f"GRANT {role} TO CURRENT_USER")
            api = KnowledgeApi(
                catalog,
                environment="production",
                auth_policy=keys.policy("knowledge:read"),
                write_policy=keys.policy("knowledge:write"),
                store=runtime,
            )
            unhealthy = api.handle("GET", "/ready/store")
            assert (unhealthy.status, unhealthy.payload["store"]) == (
                503,
                "unavailable",
            )
            assert api.handle("GET", "/readyz").status == 503
            catalog_ready = api.handle("GET", "/ready")
            assert (catalog_ready.status, catalog_ready.payload["store"]) == (
                200,
                "unavailable",
            )
            assert api.handle("GET", "/health").status == 200

            migrator.migrate()
            apply_grants(owner, schema, role, None)
            assert api.handle("GET", "/ready/store").status == 200
            assert api.handle("GET", "/ready/store").status == 200

            with owner.transaction(), monkeypatch.context() as slow_probe:
                owner.execute(
                    f"LOCK TABLE {schema}.store_documents IN ACCESS EXCLUSIVE MODE"
                )
                slow_probe.setattr(knowledge_server, "STORE_PROBE_WAIT", 0.05)
                pending = api.handle("GET", "/ready/store")
                assert (pending.status, pending.payload["store"]) == (503, "checking")
                probe = api._probe
                catalog_ready = api.handle("GET", "/ready")
                assert (catalog_ready.status, catalog_ready.payload["store"]) == (
                    200,
                    "checking",
                )
                assert api._probe is probe
                assert api.handle("GET", "/health").status == 200
            assert probe is not None
            probe.join(2)
            assert not probe.is_alive()
            assert api.handle("GET", "/ready/store").status == 200

            missing_constraint_statuses = []
            for table, constraint, definition in (
                (
                    "store_documents",
                    "store_documents_pkey",
                    "PRIMARY KEY (space, path)",
                ),
                ("store_outbox", "store_outbox_id_key", "UNIQUE (id)"),
            ):
                owner.execute(
                    f"ALTER TABLE {schema}.{table} DROP CONSTRAINT {constraint}"
                )
                with pytest.raises(psycopg.errors.InvalidColumnReference):
                    runtime.put(SPACE, "readiness-fixture.md", b"synthetic")
                result = api.handle("GET", "/ready/store")
                missing_constraint_statuses.append(
                    (result.status, result.payload["store"])
                )
                owner.execute(
                    f"ALTER TABLE {schema}.{table} ADD CONSTRAINT {constraint} {definition}"
                )
                assert api.handle("GET", "/ready/store").status == 200
            assert missing_constraint_statuses == [
                (503, "unavailable"),
                (503, "unavailable"),
            ]

            # Probe traffic never creates a document, a version, or an event.
            for table in ("store_documents", "store_versions", "store_outbox"):
                assert owner.execute(
                    f"SELECT count(*) FROM {schema}.{table}"
                ).fetchone() == (0,)
            assert owner.execute(
                f"SELECT is_called FROM {schema}.store_outbox_seq_seq"
            ).fetchone() == (False,)

            owner.execute(f"REVOKE SELECT (id) ON {schema}.store_outbox FROM {role}")
            assert api.handle("GET", "/ready/store").status == 503
            apply_grants(owner, schema, role, None)
            assert api.handle("GET", "/ready/store").status == 200

            read_only = PostgresStore(
                make_conninfo(
                    database_url,
                    options=f"-c role={role} -c default_transaction_read_only=on",
                ),
                spaces=(SPACE,),
                schema=schema,
            )
            try:
                with pytest.raises(PermissionError, match="not writable"):
                    read_only.ping()
            finally:
                read_only.close()

            owner.execute(f"ALTER TABLE {schema}.store_versions DROP COLUMN content")
            assert api.handle("GET", "/ready/store").status == 503
        finally:
            runtime.close()
            migrator.drop_schema()
            migrator.close()
            owner.execute(f"DROP ROLE {role}")


@pytest.fixture
def http_server(catalog: Path) -> Iterator[tuple[str, int]]:
    class Handler(KnowledgeRequestHandler):
        api = KnowledgeApi(
            catalog,
            token="test-only-token",
            environment="development",
            store=MemoryStore(spaces=(SPACE,)),
        )

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield str(host), int(port)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_http_transport_reads_the_request_body_within_limits(
    http_server: tuple[str, int],
) -> None:
    auth = {
        "Authorization": "Bearer test-only-token",
        "Content-Type": "application/json",
    }
    connection = HTTPConnection(*http_server, timeout=5)
    try:
        connection.request("PUT", DOC, body=body({"content": "สวัสดี"}), headers=auth)
        response = connection.getresponse()
        assert response.status == 201
        response.read()

        connection.request("GET", DOC, headers=auth)
        response = connection.getresponse()
        assert json.loads(response.read())["document"]["content"] == "สวัสดี"

        # A declared body over the limit is refused before it is read.
        connection.putrequest("PUT", DOC)
        for name, value in auth.items():
            connection.putheader(name, value)
        connection.putheader("Content-Length", str(MAX_REQUEST_BYTES + 1))
        connection.endheaders()
        response = connection.getresponse()
        assert response.status == 413
        assert json.loads(response.read())["error"]["code"] == "request_too_large"
    finally:
        connection.close()

    connection = HTTPConnection(*http_server, timeout=5)
    try:
        connection.request("OPTIONS", DOC, headers={"Origin": "http://localhost:3300"})
        response = connection.getresponse()
        response.read()
        methods = response.getheader("Access-Control-Allow-Methods") or ""
        assert "PUT" in methods
        assert "DELETE" in methods
    finally:
        connection.close()


def test_readiness_never_waits_on_a_slow_store(
    catalog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    release = threading.Event()
    monkeypatch.setattr(knowledge_server, "STORE_PROBE_WAIT", 0.05)

    class Slow(MemoryStore):
        def ping(self) -> None:
            release.wait(10)

    api = dev_api(catalog, Slow(spaces=(SPACE,)))
    started = time.monotonic()
    first = api.handle("GET", "/ready")
    assert time.monotonic() - started < 2
    assert first.payload["store"] == "checking"
    probe = api._probe
    pending = api.handle("GET", "/ready/store")
    assert (pending.status, pending.payload["store"]) == (503, "checking")
    assert api._probe is probe
    release.set()
    assert api._probe is not None
    api._probe.join(2)
    assert api.handle("GET", "/ready").payload["store"] == "available"


def test_store_readiness_does_not_serve_expired_success(
    catalog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from threading import Event

    now = 1.0
    monkeypatch.setattr(knowledge_server, "monotonic", lambda: now)
    monkeypatch.setattr(knowledge_server, "STORE_PROBE_WAIT", 0.05)
    release = Event()
    calls = 0

    class StoreLosesAccess(MemoryStore):
        def ping(self) -> None:
            nonlocal calls
            calls += 1
            if calls > 1:
                release.wait(2)
                raise PermissionError("private failure detail")

    keys = Keys()
    api = KnowledgeApi(
        catalog,
        environment="production",
        auth_policy=keys.policy("knowledge:read"),
        write_policy=keys.policy("knowledge:write"),
        store=StoreLosesAccess(spaces=(SPACE,)),
    )
    try:
        assert api.handle("GET", "/ready/store").status == 200
        assert api.handle("GET", "/ready/store").status == 200
        assert api.handle("GET", "/ready").payload["store"] == "available"
        assert calls == 1
        now += knowledge_server.STORE_PROBE_TTL
        pending = api.handle("GET", "/ready/store")
        assert (pending.status, pending.payload["store"]) == (503, "checking")
        assert calls == 2
    finally:
        release.set()
        if api._probe is not None:
            api._probe.join(2)

    failed = api.handle("GET", "/ready/store")
    assert (failed.status, failed.payload) == (
        503,
        {"status": "not_ready", "auth": "ready", "store": "unavailable"},
    )


def test_an_unauthorized_write_is_refused_before_the_body_is_read(
    catalog: Path,
) -> None:
    keys = Keys()

    class Handler(KnowledgeRequestHandler):
        api = KnowledgeApi(
            catalog,
            environment="production",
            auth_policy=keys.policy("knowledge:read"),
            write_policy=keys.policy("knowledge:write"),
            store=MemoryStore(spaces=(SPACE,)),
        )

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    connection = HTTPConnection(str(host), int(port), timeout=5)
    try:
        # Declares a body it never sends: the server must answer without waiting for it.
        connection.putrequest("PUT", DOC)
        connection.putheader("Content-Length", str(MAX_REQUEST_BYTES))
        connection.endheaders()
        response = connection.getresponse()
        assert response.status == 401
        response.read()
        # Routes without a body are answered without reading one either.
        for method, target in (("PUT", "/health"), ("POST", "/not-a-route")):
            other = HTTPConnection(str(host), int(port), timeout=5)
            try:
                other.putrequest(method, target)
                other.putheader("Content-Length", str(MAX_REQUEST_BYTES))
                other.endheaders()
                answer = other.getresponse()
                assert answer.status in {404, 405}
                answer.read()
            finally:
                other.close()
    finally:
        connection.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_each_extra_key_is_trusted_and_a_garbled_extra_key_disables_auth(
    catalog: Path,
) -> None:
    # The MCP and the Knowledge Hub reader each hold their own key; both are listed.
    solo, mcp, hub = Keys(), Keys(), Keys()
    policy = AuthPolicy(
        "https://solo.example",
        "knowledge-api",
        solo.public,
        frozenset({"fixture-owner"}),
        "knowledge:read",
        mcp.public + hub.public,
    )
    api = KnowledgeApi(
        catalog,
        environment="production",
        auth_policy=policy,
        store=MemoryStore(spaces=(SPACE,)),
    )
    path = f"/api/v1/store/documents?space={SPACE}"
    for keys in (solo, mcp, hub):
        assert (
            api.handle("GET", path, headers=keys.headers("knowledge:read")).status
            == 200
        )
    assert (
        api.handle("GET", path, headers=Keys().headers("knowledge:read")).status == 401
    )
    garbled = AuthPolicy(
        "https://solo.example",
        "knowledge-api",
        solo.public,
        frozenset({"fixture-owner"}),
        "knowledge:read",
        "not a key",
    )
    assert not garbled.ready


def test_an_rsa_public_key_block_still_works_as_an_extra_key(catalog: Path) -> None:
    solo, extra = Keys(), Keys()
    pkcs1 = (
        extra.key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.PKCS1)
        .decode()
    )
    assert pkcs1.startswith("-----BEGIN RSA PUBLIC KEY-----")
    policy = AuthPolicy(
        "https://solo.example",
        "knowledge-api",
        solo.public,
        frozenset({"fixture-owner"}),
        "knowledge:read",
        pkcs1,
    )
    assert policy.ready
    policy.authenticate(extra.headers("knowledge:read"))


def test_a_blank_if_version_is_refused_not_ignored(catalog: Path) -> None:
    api = dev_api(catalog, MemoryStore(spaces=(SPACE,)))
    assert api.handle("PUT", DOC, body=body({"content": "x"})).status == 201
    for blank in ("if_version=", "if_version"):
        response = api.handle("DELETE", f"{DOC}&{blank}")
        assert (response.status, response.payload["error"]["code"]) == (
            400,
            "invalid_if_version",
        )
    assert api.handle("GET", DOC).status == 200
    assert (
        api.handle("GET", f"/api/v1/store/documents?space={SPACE}&prefix=").status
        == 200
    )


def configure_keys(
    monkeypatch: pytest.MonkeyPatch, solo: Keys, readers: list[Keys], writers: str
) -> None:
    monkeypatch.setenv("KNOWLEDGE_API_AUTH_ISSUER", "https://solo.example")
    monkeypatch.setenv("KNOWLEDGE_API_AUTH_SUBJECTS", "fixture-owner")
    monkeypatch.setenv("KNOWLEDGE_API_AUTH_PUBLIC_KEY", solo.public)
    monkeypatch.setenv(
        "KNOWLEDGE_API_AUTH_EXTRA_PUBLIC_KEY", "".join(k.public for k in readers)
    )
    monkeypatch.setenv("KNOWLEDGE_API_AUTH_WRITE_KEYS", writers)


def test_a_reader_key_cannot_sign_a_write(
    catalog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The Hub reader's key is trusted for reads; a write token it signs must not pass.
    solo, hub, mcp = Keys(), Keys(), Keys()
    configure_keys(monkeypatch, solo, [hub, mcp], f"spaces=*\n{mcp.public}")
    api = KnowledgeApi(
        catalog, environment="production", store=MemoryStore(spaces=(SPACE,))
    )
    payload = body({"content": "x"})
    for reader in (solo, hub):
        assert (
            api.handle(
                "PUT", DOC, headers=reader.headers("knowledge:write"), body=payload
            ).status
            == 401
        )
        assert (
            api.handle("DELETE", DOC, headers=reader.headers("knowledge:write")).status
            == 401
        )
        assert (
            api.preauthorize("PUT", DOC, reader.headers("knowledge:write")) is not None
        )
        assert (
            api.handle(
                "GET",
                f"/api/v1/store/documents?space={SPACE}",
                headers=reader.headers("knowledge:read"),
            ).status
            == 200
        )
    write = mcp.headers("knowledge:write")
    assert api.preauthorize("PUT", DOC, write) is None
    assert api.handle("PUT", DOC, headers=write, body=payload).status == 201


def test_a_writer_key_writes_only_its_spaces(
    catalog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    solo, mirror = Keys(), Keys()
    configure_keys(
        monkeypatch, solo, [mirror], f"spaces=architecture-docs\n{mirror.public}"
    )
    api = KnowledgeApi(
        catalog,
        environment="production",
        store=MemoryStore(spaces=(SPACE, "architecture-docs")),
    )
    payload = body({"content": "x"})
    other = mirror.headers("knowledge:write")
    refused = api.handle("PUT", DOC, headers=other, body=payload)
    assert (refused.status, refused.payload["error"]["code"]) == (403, "forbidden")
    assert api.handle("DELETE", DOC, headers=other).status == 403
    early = api.preauthorize("PUT", DOC, other)
    assert early is not None
    assert early.status == 403
    own = "/api/v1/store/document?space=architecture-docs&path=a.md"
    assert api.handle("PUT", own, headers=other, body=payload).status == 201


@pytest.mark.parametrize(
    "writers",
    [
        "",
        "-----BEGIN PUBLIC KEY-----\nnot a key\n-----END PUBLIC KEY-----",
        "spaces=*\n-----BEGIN PUBLIC KEY-----\nnot a key\n-----END PUBLIC KEY-----",
        "spaces=\n{key}",
        "spaces=*,knowledge-base\n{key}",
        "{key}",
        "spaces=*\n{key}\ntrailing",
    ],
)
def test_missing_or_invalid_writer_keys_fail_closed(
    catalog: Path, monkeypatch: pytest.MonkeyPatch, writers: str
) -> None:
    solo = Keys()
    configure_keys(monkeypatch, solo, [], writers.format(key=solo.public))
    api = KnowledgeApi(
        catalog, environment="production", store=MemoryStore(spaces=(SPACE,))
    )
    response = api.handle(
        "PUT", DOC, headers=solo.headers("knowledge:write"), body=body({"content": "x"})
    )
    assert (response.status, response.payload["error"]["code"]) == (
        503,
        "writes_disabled",
    )
    # Reads keep working.
    assert (
        api.handle(
            "GET",
            f"/api/v1/store/documents?space={SPACE}",
            headers=solo.headers("knowledge:read"),
        ).status
        == 200
    )
