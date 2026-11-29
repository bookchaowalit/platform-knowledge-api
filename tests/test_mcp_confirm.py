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
