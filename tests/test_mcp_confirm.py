"""knowledge.store.delete asks the person first (form elicitation, platform-cellkit SPEC-003)."""

from __future__ import annotations

from typing import Any

import anyio
import httpx
import pytest
from mcp.client import Client
from mcp.types import ElicitResult

from knowledge_mcp import build_server

ARGS = {"path": "notes/a.md", "if_version": 2}
QUESTION = (
    'Delete "knowledge-base/notes/a.md" at version 2? '
    "Its history is kept and it can be written again."
)
Callback = Any  # an mcp elicitation callback, or None for a client without forms


@pytest.fixture(autouse=True)
def ask_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMPIRE_MCP_CONFIRM", raising=False)


def answer(action: str, content: dict[str, Any] | None, asked: list[str]) -> Callback:
    async def callback(ctx: Any, params: Any) -> ElicitResult:
        asked.append(params.message)
        return ElicitResult(action=action, content=content)  # type: ignore[arg-type]

    return callback


def run(tool: str, args: dict, callback: Callback) -> tuple[str, list[str]]:
    """Call one tool through a real MCP client; return (reply text, 'METHOD path?query' sent)."""
    sent: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(f"{request.method} {request.url.path}?{request.url.query.decode()}")
        return httpx.Response(200, json={"path": "notes/a.md", "version": 3})

    client = httpx.Client(
        transport=httpx.MockTransport(handle), base_url="https://api.test"
    )
    srv = build_server(
        client, lambda: "read-tok", write_token=lambda: "write-tok", read_only=False
    ).server

    async def go() -> str:
        async with Client(srv, elicitation_callback=callback) as c:
            result = await c.call_tool(tool, args)
            return " ".join(getattr(part, "text", "") for part in result.content)

    return anyio.run(go), sent


DELETE = (
    "DELETE /api/v1/store/document?space=knowledge-base&path=notes%2Fa.md&if_version=2"
)


def test_yes_deletes_the_version_the_question_named() -> None:
    asked: list[str] = []
    text, sent = run(
        "knowledge.store.delete", ARGS, answer("accept", {"confirm": True}, asked)
    )
    assert asked == [QUESTION]
    assert sent == [DELETE]
    assert "cancelled" not in text


@pytest.mark.parametrize(
    ("action", "content"),
    [("accept", {"confirm": False}), ("decline", None), ("cancel", None)],
)
def test_anything_but_a_tick_sends_nothing(action: str, content: Any) -> None:
    asked: list[str] = []
    text, sent = run("knowledge.store.delete", ARGS, answer(action, content, asked))
    assert asked == [QUESTION]
    assert sent == []
    assert "cancelled: not confirmed" in text


def test_a_client_without_forms_deletes_as_before() -> None:
    _, sent = run("knowledge.store.delete", ARGS, None)
    assert sent == [DELETE]


def test_require_refuses_a_client_without_forms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EMPIRE_MCP_CONFIRM", "require")
    text, sent = run("knowledge.store.delete", ARGS, None)
    assert sent == []
    assert "cancelled: confirmation unavailable" in text


def test_off_never_asks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMPIRE_MCP_CONFIRM", "off")
    asked: list[str] = []
    _, sent = run("knowledge.store.delete", ARGS, answer("decline", None, asked))
    assert asked == []
    assert sent == [DELETE]


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("knowledge.store.get", {"path": "notes/a.md"}),
        (
            "knowledge.store.put",
            {"path": "notes/a.md", "content": "x", "if_version": 3},
        ),
    ],
)
def test_reads_and_puts_never_ask(tool: str, args: dict) -> None:
    asked: list[str] = []
    _, sent = run(tool, args, answer("decline", None, asked))
    assert asked == []
    assert len(sent) == 1


def test_the_delete_schema_has_no_confirmation_argument() -> None:
    srv = build_server(httpx.Client(), lambda: "t", read_only=False).server

    async def go() -> dict:
        tools = {t.name: t for t in await srv.list_tools()}
        return tools["knowledge.store.delete"].input_schema

    schema = anyio.run(go)
    assert "confirmation" not in schema["properties"]
    assert schema["additionalProperties"] is False


def test_a_path_cannot_fake_lines_or_reorder_the_question() -> None:
    from knowledge_mcp import shown

    # A newline would add a fake line; U+202E (RLO) would reorder what the person reads.
    assert shown("notes/a.md\nVersion 1") == '"notes/a.md\\u000aVersion 1"'
    assert shown("x‮gnp.md") == '"x\\u202egnp.md"'
    assert shown("บันทึก/ก.md") == '"บันทึก/ก.md"'  # ordinary letters stay readable


def test_a_path_cannot_close_its_quotes_or_hide_in_odd_spaces() -> None:
    from knowledge_mcp import shown

    assert shown('a.md" at version 9? "x') == '"a.md\\" at version 9? \\"x"'
    assert shown("a\\b") == '"a\\\\b"'
    assert (
        shown("a\u2028b\u00a0c d") == '"a\\u2028b\\u00a0c d"'
    )  # line sep, nbsp; a space stays
    assert shown("x" * 500) == '"' + "x" * 500 + '"'  # the full target, never cut


def _modern_rounds(codes: list[int], rounds: int) -> tuple[list[str], list[str]]:
    """Ask once in the 2026-07-28 era, then send the same confirmed answer ``rounds`` times."""
    from mcp.types import InputRequiredResult

    sent: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request.method)
        return httpx.Response(codes.pop(0) if codes else 200, json={"ok": True})

    srv = build_server(
        httpx.Client(
            transport=httpx.MockTransport(handle), base_url="https://api.test"
        ),
        lambda: "r",
        write_token=lambda: "w",
        read_only=False,
    ).server
    replies: list[str] = []

    async def go() -> None:
        forms = answer("accept", {"confirm": True}, [])  # advertises form support
        async with Client(srv, mode="2026-07-28", elicitation_callback=forms) as c:
            first = await c.session.call_tool(
                "knowledge.store.delete", ARGS, allow_input_required=True
            )
            assert isinstance(first, InputRequiredResult)
            assert first.input_requests
            key = next(iter(first.input_requests))
            yes = {key: ElicitResult(action="accept", content={"confirm": True})}
            for _ in range(rounds):
                result = await c.session.call_tool(
                    "knowledge.store.delete",
                    ARGS,
                    input_responses=yes,  # type: ignore[arg-type]
                    request_state=first.request_state,
                    allow_input_required=True,
                )
                replies.append(
                    " ".join(getattr(p, "text", "") for p in result.content)  # type: ignore[union-attr]
                )

    anyio.run(go)
    return replies, sent


def test_a_confirmed_answer_cannot_be_replayed_after_a_failure() -> None:
    replies, sent = _modern_rounds([503, 200], rounds=2)
    assert sent == ["DELETE"]  # the echoed answer never reaches the API again
    assert "503" in replies[0]
    assert "cancelled: confirmation already used" in replies[1]


def test_a_fresh_question_can_be_answered_again() -> None:
    replies, sent = _modern_rounds([503], rounds=1)
    assert sent == ["DELETE"]
    replies, sent = _modern_rounds([200], rounds=1)  # asked again, answered once
    assert sent == ["DELETE"]
    assert "cancelled" not in replies[0]


def test_a_path_the_store_refuses_is_rejected_before_asking() -> None:
    for path in ("notes//a.md", ".env", "keys/id.pem"):
        asked: list[str] = []
        text, sent = run(
            "knowledge.store.delete",
            {"path": path, "if_version": 1},
            answer("accept", {"confirm": True}, asked),
        )
        assert asked == []
        assert sent == []
        assert "invalid_arguments" in text


def test_the_question_escapes_are_fixed_width_and_cover_rtl_and_selectors() -> None:
    from knowledge_mcp import shown

    # U+E0001 must not read like U+E000 followed by "1".
    assert shown("a\U000e0001") == '"a\\U000e0001"'
    assert shown("a1") == '"a\\ue0001"'
    assert shown("a\U000e0001") != shown("a1")
    assert shown("x️y") == '"x\\ufe0fy"'  # variation selector
    assert (
        shown("שלום/a.md") == '"\\u05e9\\u05dc\\u05d5\\u05dd/a.md"'
    )  # RTL stays in order
    assert shown("บันทึก/ก.md") == '"บันทึก/ก.md"'  # Thai marks stay readable


def test_one_time_confirmations_expire_and_are_capped() -> None:
    from knowledge_mcp import OneTimeConfirmations

    now = [0.0]
    guard = OneTimeConfirmations(ttl=10, clock=lambda: now[0], limit=2)
    assert guard.use("t") == "ok"
    assert guard.use("t") == "used"
    assert guard.use("u") == "ok"
    assert guard.use("v") == "busy"  # full: never evicts a token that is still valid
    now[0] = 11
    assert guard.use("v") == "ok"  # expired ones are dropped first


def test_confirmations_work_with_request_state_keys_passed_in() -> None:
    from mcp.server.request_state import RequestStateSecurity

    from knowledge_mcp import RecordingCodec, StrictMCPServer

    srv = StrictMCPServer(
        "knowledge", request_state_security=RequestStateSecurity(keys=[b"k" * 32])
    )
    from mcp.server.request_state import RequestStateBoundary

    boundaries = [
        m
        for m in srv._lowlevel_server.middleware
        if isinstance(m, RequestStateBoundary)
    ]
    assert len(boundaries) == 1
    assert isinstance(boundaries[0]._security.codec, RecordingCodec)


def test_an_old_form_answer_cannot_stand_in_for_a_new_form() -> None:
    from mcp.types import InputRequiredResult

    codes = [503, 200]
    sent: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request.method)
        return httpx.Response(codes.pop(0) if codes else 200, json={"ok": True})

    srv = build_server(
        httpx.Client(
            transport=httpx.MockTransport(handle), base_url="https://api.test"
        ),
        lambda: "r",
        write_token=lambda: "w",
        read_only=False,
    ).server
    replies: list[str] = []

    async def go() -> None:
        forms = answer("accept", {"confirm": True}, [])
        async with Client(srv, mode="2026-07-28", elicitation_callback=forms) as c:

            async def ask() -> tuple[str | None, dict]:
                first = await c.session.call_tool(
                    "knowledge.store.delete", ARGS, allow_input_required=True
                )
                assert isinstance(first, InputRequiredResult)
                assert first.input_requests
                key = next(iter(first.input_requests))
                yes = {key: ElicitResult(action="accept", content={"confirm": True})}
                return first.request_state, yes

            async def send(state: str | None, yes: dict) -> None:
                result = await c.session.call_tool(
                    "knowledge.store.delete",
                    ARGS,
                    input_responses=yes,
                    request_state=state,
                    allow_input_required=True,
                )
                replies.append(
                    " ".join(getattr(p, "text", "") for p in result.content)  # type: ignore[union-attr]
                )

            old_state, old_yes = await ask()
            await send(old_state, old_yes)  # 503
            new_state, new_yes = await ask()  # the same document is asked about again
            assert new_state != old_state
            await send(old_state, old_yes)  # the first form's answer: refused
            await send(new_state, new_yes)  # the new form's answer: deletes

    anyio.run(go)
    assert sent == ["DELETE", "DELETE"]
    assert "503" in replies[0]
    assert "cancelled: confirmation already used" in replies[1]
    assert "cancelled" not in replies[2]


def test_default_ignorable_characters_are_shown() -> None:
    from knowledge_mcp import shown

    assert shown("a\u034fb.md") == '"a\\u034fb.md"'  # combining grapheme joiner
    assert shown("a\u3164b") == '"a\\u3164b"'  # hangul filler
    assert shown("a\U000e0100b") == '"a\\U000e0100b"'
