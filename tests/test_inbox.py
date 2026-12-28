"""Inbox route (POST /api/v1/store/inbox): create-only private notes, own key list and scope."""

from __future__ import annotations

import json
import re
import secrets
import time
import uuid
from datetime import UTC, datetime
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from service_auth import AuthPolicy

import server as knowledge_server
from document_store import MemoryStore
from server import (
    CATALOG_SCHEMA_VERSION,
    KnowledgeApi,
    KnowledgeRequestHandler,
    WriteGrant,
)

SPACE = "knowledge-base"
INBOX = "/api/v1/store/inbox"
DOC = f"/api/v1/store/document?space={SPACE}&path=notes/a.md"
KNOWLEDGE = "/api/v1/knowledge"
PATH_RE = re.compile(
    r"inbox/(chatgpt|claude|codex|other)/\d{4}-\d{2}-\d{2}/\d{6}-[0-9a-f]{8}\.md"
)
NOTE = {"source": "chatgpt", "title": "Idea", "content": "# Hi\n\nbody"}


@pytest.fixture
def catalog(tmp_path: Path) -> Path:
    path = tmp_path / "document-catalog.json"
    path.write_text(
        json.dumps({"schema_version": CATALOG_SCHEMA_VERSION, "documents": []}),
        encoding="utf-8",
    )
    return path


class Keys:
    """One RSA signing key; tokens are minted per scope, as Solo Web or a writer would."""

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
            "jti": uuid.uuid4().hex,
        }
        return {
            "Authorization": "Bearer " + jwt.encode(claims, self.key, algorithm="RS256")
        }


def body(payload: Any) -> bytes:
    return json.dumps(payload).encode()


def make_api(
    catalog: Path,
    *,
    read: Keys | None = None,
    write: Keys | None = None,
    inbox: Keys | None = None,
    inbox_spaces: frozenset[str] | None = None,
    store: MemoryStore | None = None,
    environment: str = "production",
) -> KnowledgeApi:
    """Explicit policies only: an unset policy never reads the environment."""
    return KnowledgeApi(
        catalog,
        token="",
        environment=environment,
        auth_policy=read.policy("knowledge:read")
        if read
        else AuthPolicy("", "", "", frozenset(), "knowledge:read"),
        write_grants=(WriteGrant(write.policy("knowledge:write"), None),)
        if write
        else (),
        inbox_grants=(WriteGrant(inbox.policy("knowledge:inbox"), inbox_spaces),)
        if inbox
        else (),
        store=store if store is not None else MemoryStore(spaces=(SPACE,)),
    )


def inbox_headers(keys: Keys) -> dict[str, str]:
    return keys.headers("knowledge:inbox")


def post(api: KnowledgeApi, headers: dict[str, str], payload: Any) -> Any:
    raw = payload if isinstance(payload, bytes) else body(payload)
    return api.handle("POST", INBOX, headers=headers, body=raw)


def error_code(response: Any) -> str:
    return response.payload["error"]["code"]


# --- happy path -------------------------------------------------------------------------


def test_happy_path_stores_one_private_note_and_answers_only_space_path_version(
    catalog: Path,
) -> None:
    inbox = Keys()
    store = MemoryStore(spaces=(SPACE,))
    api = make_api(catalog, inbox=inbox, store=store)
    response = post(
        api,
        inbox_headers(inbox),
        {**NOTE, "tags": ["ai-idea", "ai-idea", "x-1"]},
    )
    assert response.status == 201
    assert set(response.payload) == {"space", "path", "version"}
    assert response.payload["space"] == SPACE
    assert response.payload["version"] == 1
    path = response.payload["path"]
    assert PATH_RE.fullmatch(path), path

    stored = store.get(SPACE, path)
    assert stored.meta.visibility == "private"
    assert stored.meta.media_type == "text/markdown"
    assert stored.meta.version == 1
    text = stored.content.decode("utf-8")
    head, _, rest = text.partition("\n---\n\n")
    assert head.startswith('---\ntitle: "Idea"\nsource: chatgpt\n')
    assert 'tags: ["ai-idea", "x-1"]\n' in head  # duplicate tag kept once
    assert re.search(r'received_at: "\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z"', head)
    assert "\nstatus: inbox" in head
    assert rest == "# Hi\n\nbody"  # content verbatim after the frontmatter
    assert store.list(SPACE).total == 1


def test_the_stored_document_is_the_caller_content_byte_for_byte(catalog: Path) -> None:
    inbox = Keys()
    store = MemoryStore(spaces=(SPACE,))
    api = make_api(catalog, inbox=inbox, store=store)
    content = "line one\r\n---\n  indented\téไทย end"
    response = post(api, inbox_headers(inbox), {**NOTE, "content": content})
    assert response.status == 201
    stored = store.get(SPACE, response.payload["path"]).content.decode("utf-8")
    assert stored.endswith("\n\n" + content)


@pytest.mark.parametrize("source", ["chatgpt", "claude", "codex", "other"])
def test_each_source_has_its_own_folder(catalog: Path, source: str) -> None:
    inbox = Keys()
    api = make_api(catalog, inbox=inbox)
    response = post(api, inbox_headers(inbox), {**NOTE, "source": source})
    assert response.status == 201
    assert response.payload["path"].startswith(f"inbox/{source}/")


def test_the_path_never_comes_from_the_caller(catalog: Path) -> None:
    inbox = Keys()
    api = make_api(catalog, inbox=inbox)
    hostile = {**NOTE, "title": '../../.env "quoted" \\ ok'}
    response = post(api, inbox_headers(inbox), hostile)
    assert response.status == 201
    assert PATH_RE.fullmatch(response.payload["path"])
    # A path field is an unknown field, so it is refused rather than honoured.
    refused = post(api, inbox_headers(inbox), {**NOTE, "path": "notes/x.md"})
    assert (refused.status, error_code(refused)) == (400, "invalid_body")


def test_the_same_second_with_the_same_random_bytes_is_a_409_not_an_overwrite(
    catalog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = datetime(2026, 12, 17, 1, 2, 3, tzinfo=UTC)

    class FixedClock:
        @staticmethod
        def now(tz: object = None) -> datetime:
            return fixed

    monkeypatch.setattr(knowledge_server, "datetime", FixedClock)
    monkeypatch.setattr(secrets, "token_hex", lambda n: "0" * 8)
    inbox = Keys()
    store = MemoryStore(spaces=(SPACE,))
    api = make_api(catalog, inbox=inbox, store=store)
    first = post(api, inbox_headers(inbox), {**NOTE, "content": "first"})
    assert first.status == 201
    assert first.payload["path"] == "inbox/chatgpt/2026-12-17/010203-00000000.md"
    second = post(api, inbox_headers(inbox), {**NOTE, "content": "second"})
    assert (second.status, error_code(second)) == (409, "version_conflict")
    kept = store.get(SPACE, first.payload["path"]).content.decode("utf-8")
    assert kept.endswith("first")
    assert store.list(SPACE).total == 1


def test_title_is_escaped_in_the_frontmatter(catalog: Path) -> None:
    inbox = Keys()
    store = MemoryStore(spaces=(SPACE,))
    api = make_api(catalog, inbox=inbox, store=store)
    title = 'He said "hi": status: published # \\ é ไทย'
    response = post(api, inbox_headers(inbox), {**NOTE, "title": title})
    assert response.status == 201
    text = store.get(SPACE, response.payload["path"]).content.decode("utf-8")
    frontmatter = text.split("\n---\n", 1)[0].splitlines()
    assert frontmatter[1] == "title: " + json.dumps(title)
    assert json.loads(frontmatter[1].removeprefix("title: ")) == title
    assert [line for line in frontmatter if line.startswith("status:")] == [
        "status: inbox"
    ]


# --- who may call it -------------------------------------------------------------------


def test_a_read_or_write_token_from_the_inbox_key_is_refused_everywhere(
    catalog: Path,
) -> None:
    read, write, inbox = Keys(), Keys(), Keys()
    api = make_api(catalog, read=read, write=write, inbox=inbox)
    # The inbox key is only in the inbox list: it signs nothing the read or write routes accept.
    assert api.handle("GET", DOC, headers=inbox.headers("knowledge:read")).status == 401
    assert (
        api.handle(
            "PUT",
            DOC,
            headers=inbox.headers("knowledge:write"),
            body=body({"content": "x"}),
        ).status
        == 401
    )
    assert (
        api.handle("GET", KNOWLEDGE, headers=inbox.headers("knowledge:read")).status
        == 401
    )


def test_inbox_token_is_refused_on_every_other_route_even_with_a_shared_key(
    catalog: Path,
) -> None:
    shared = Keys()
    api = make_api(catalog, read=shared, write=shared, inbox=shared)
    headers = shared.headers("knowledge:inbox")
    assert api.handle("GET", DOC, headers=headers).status == 403
    assert (
        api.handle("PUT", DOC, headers=headers, body=body({"content": "x"})).status
        == 403
    )
    assert api.handle("DELETE", DOC, headers=headers).status == 403
    assert api.handle("GET", KNOWLEDGE, headers=headers).status == 403
    assert post(api, headers, NOTE).status == 201  # and it still works on its own route


def test_read_and_write_keys_do_not_get_the_inbox(catalog: Path) -> None:
    read, write, inbox = Keys(), Keys(), Keys()
    api = make_api(catalog, read=read, write=write, inbox=inbox)
    assert post(api, read.headers("knowledge:inbox"), NOTE).status == 401
    assert post(api, write.headers("knowledge:inbox"), NOTE).status == 401
    # Read and write tokens still get their own scope on their own routes.
    assert api.handle("GET", DOC, headers=read.headers("knowledge:read")).status == 404
    assert (
        api.handle(
            "PUT",
            DOC,
            headers=write.headers("knowledge:write"),
            body=body({"content": "x"}),
        ).status
        == 201
    )


def test_a_write_key_listed_with_the_inbox_key_still_needs_the_inbox_scope(
    catalog: Path,
) -> None:
    write, inbox = Keys(), Keys()
    store = MemoryStore(spaces=(SPACE,))
    api = KnowledgeApi(
        catalog,
        token="",
        environment="production",
        auth_policy=AuthPolicy("", "", "", frozenset(), "knowledge:read"),
        write_grants=(WriteGrant(write.policy("knowledge:write"), None),),
        inbox_grants=(WriteGrant(inbox.policy("knowledge:inbox"), None),),
        store=store,
    )
    # A knowledge:write token from the write key is not an inbox token.
    assert post(api, write.headers("knowledge:write"), NOTE).status == 401
    assert post(api, inbox.headers("knowledge:write"), NOTE).status == 403


def test_the_inbox_key_must_be_allowed_the_inbox_space(catalog: Path) -> None:
    inbox = Keys()
    api = make_api(catalog, inbox=inbox, inbox_spaces=frozenset({"other-space"}))
    response = post(api, inbox_headers(inbox), NOTE)
    assert (response.status, error_code(response)) == (403, "forbidden")


def test_missing_or_bad_token_is_refused_before_the_body_is_read(catalog: Path) -> None:
    inbox = Keys()
    api = make_api(catalog, inbox=inbox)
    anonymous = api.preauthorize("POST", INBOX, {})
    assert anonymous is not None
    assert anonymous.status == 401
    assert api.preauthorize("POST", INBOX, inbox_headers(inbox)) is None
    wrong = api.preauthorize("POST", INBOX, Keys().headers("knowledge:inbox"))
    assert wrong is not None
    assert wrong.status == 401


def test_without_inbox_keys_the_inbox_is_a_503_and_never_uses_the_dev_token(
    catalog: Path,
) -> None:
    api = KnowledgeApi(
        catalog,
        token="dev-only-token",
        environment="development",
        inbox_grants=(),
        store=MemoryStore(spaces=(SPACE,)),
    )
    response = api.handle(
        "POST",
        INBOX,
        headers={"Authorization": "Bearer dev-only-token"},
        body=body(NOTE),
    )
    assert (response.status, error_code(response)) == (503, "inbox_disabled")


def test_an_invalid_inbox_key_list_fails_closed(
    catalog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KNOWLEDGE_API_AUTH_INBOX_KEYS", "not a key block")
    api = KnowledgeApi(catalog, token="", environment="production")
    assert api.inbox_grants is None
    response = post(api, Keys().headers("knowledge:inbox"), NOTE)
    assert (response.status, error_code(response)) == (503, "inbox_disabled")


def test_inbox_keys_from_the_environment_are_parsed_as_write_keys_are(
    catalog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inbox = Keys()
    monkeypatch.setenv("KNOWLEDGE_API_AUTH_ISSUER", "https://solo.example")
    monkeypatch.setenv("KNOWLEDGE_API_AUTH_SUBJECTS", "fixture-owner")
    monkeypatch.setenv(
        "KNOWLEDGE_API_AUTH_INBOX_KEYS",
        "spaces=knowledge-base\n" + inbox.public.strip().replace("\n", "\\n"),
    )
    store = MemoryStore(spaces=(SPACE,))
    api = KnowledgeApi(catalog, token="", environment="production", store=store)
    assert api.inbox_grants is not None
    assert len(api.inbox_grants) == 1
    assert post(api, inbox_headers(inbox), NOTE).status == 201
    # Unset, the inbox list grants nothing (an empty tuple, not a fallback).
    monkeypatch.delenv("KNOWLEDGE_API_AUTH_INBOX_KEYS")
    unset = KnowledgeApi(catalog, token="", environment="production", store=store)
    assert unset.inbox_grants == ()
    assert post(unset, inbox_headers(inbox), NOTE).status == 503


def test_without_a_database_the_inbox_is_a_503(
    catalog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KNOWLEDGE_STORE_DATABASE_URL", raising=False)
    inbox = Keys()
    api = KnowledgeApi(
        catalog,
        token="",
        environment="production",
        inbox_grants=(WriteGrant(inbox.policy("knowledge:inbox"), None),),
    )
    response = post(api, inbox_headers(inbox), NOTE)
    assert (response.status, error_code(response)) == (503, "store_unavailable")


def test_only_post_is_allowed_on_the_inbox(catalog: Path) -> None:
    inbox = Keys()
    api = make_api(catalog, inbox=inbox)
    response = api.handle("GET", INBOX, headers=inbox_headers(inbox))
    assert (response.status, error_code(response)) == (405, "method_not_allowed")
    # A wrong method with no token is still a 401, never a method answer.
    assert api.handle("GET", INBOX).status == 401


# --- the body ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "status", "code"),
    [
        (b"not json", 400, "invalid_json"),
        (b"", 400, "invalid_json"),
        (b"[]", 400, "invalid_body"),
        (body({**NOTE, "extra": 1}), 400, "invalid_body"),
        (body({"source": "chatgpt", "title": "t"}), 400, "invalid_body"),
        (body({**NOTE, "source": "gpt"}), 400, "invalid_body"),
        (body({**NOTE, "source": None}), 400, "invalid_body"),
        (body({**NOTE, "title": ""}), 400, "invalid_body"),
        (body({**NOTE, "title": "   "}), 400, "invalid_body"),
        (body({**NOTE, "title": "a" * 201}), 400, "invalid_body"),
        (body({**NOTE, "title": "two\nlines"}), 400, "invalid_body"),
        (body({**NOTE, "title": 7}), 400, "invalid_body"),
        (body({**NOTE, "content": ""}), 400, "invalid_body"),
        (body({**NOTE, "content": "a" * (64 * 1024 + 1)}), 400, "invalid_body"),
        # 21846 euro signs are 65538 UTF-8 bytes: over the limit though short in characters.
        (body({**NOTE, "content": "€" * 21846}), 400, "invalid_body"),
        (b'{"source":"chatgpt","title":"t","content":"\\ud800"}', 400, "invalid_body"),
        (body({**NOTE, "tags": "ai"}), 400, "invalid_body"),
        (body({**NOTE, "tags": [f"t{i}" for i in range(11)]}), 400, "invalid_body"),
        (body({**NOTE, "tags": ["Upper"]}), 400, "invalid_body"),
        (body({**NOTE, "tags": ["a_b"]}), 400, "invalid_body"),
        (body({**NOTE, "tags": ["-a"]}), 400, "invalid_body"),
        (body({**NOTE, "tags": ["a--b"]}), 400, "invalid_body"),
        (body({**NOTE, "tags": ["a" * 41]}), 400, "invalid_body"),
        (body({**NOTE, "tags": [""]}), 400, "invalid_body"),
        (body({**NOTE, "tags": [1]}), 400, "invalid_body"),
        (body({**NOTE, "tags": None}), 400, "invalid_body"),
    ],
)
def test_bad_notes_are_refused_with_stable_codes(
    catalog: Path, raw: bytes, status: int, code: str
) -> None:
    inbox = Keys()
    store = MemoryStore(spaces=(SPACE,))
    api = make_api(catalog, inbox=inbox, store=store)
    response = post(api, inbox_headers(inbox), raw)
    assert (response.status, error_code(response)) == (status, code)
    assert store.list(SPACE).total == 0


def test_the_exact_limits_are_accepted(catalog: Path) -> None:
    inbox = Keys()
    api = make_api(catalog, inbox=inbox)
    largest = post(
        api,
        inbox_headers(inbox),
        {
            "source": "claude",
            "title": "t" * 200,
            "content": "a" * (64 * 1024),
            "tags": [f"t{i}" for i in range(9)] + ["x" * 40],
        },
    )
    assert largest.status == 201, largest.payload


def test_the_http_transport_reads_the_inbox_body_and_answers_201(catalog: Path) -> None:
    inbox = Keys()
    api = make_api(catalog, inbox=inbox)

    class Handler(KnowledgeRequestHandler):
        pass

    Handler.api = api
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            payload = body(NOTE)
            conn.request(
                "POST",
                INBOX,
                body=payload,
                headers={
                    **inbox_headers(inbox),
                    "Content-Type": "application/json",
                    "Content-Length": str(len(payload)),
                },
            )
            response = conn.getresponse()
            data = json.loads(response.read())
            assert response.status == 201
            assert PATH_RE.fullmatch(data["path"])
            conn.request("POST", INBOX, body=b"{}", headers={"Content-Length": "2"})
            anonymous = conn.getresponse()
            assert anonymous.status == 401
            anonymous.read()
        finally:
            conn.close()
            server.shutdown()
            thread.join(2)
