"""chat_import.py: made-up ChatGPT and Claude.ai exports against the real API handler."""

from __future__ import annotations

import json
import sys
import time
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import chat_import  # noqa: E402 - after scripts/ is on sys.path
import store_sync  # noqa: E402

from document_store import MemoryStore  # noqa: E402
from server import CATALOG_SCHEMA_VERSION, KnowledgeApi  # noqa: E402

SPACE = "knowledge-base"
FAKE_KEY = "sk-" + "a1b2c3d4e5f6g7h8i9j0"  # made up, shaped like a key


def node(
    node_id: str,
    parent: str | None,
    children: list[str],
    role: str | None = None,
    text: str = "",
    **extra: Any,
) -> dict[str, Any]:
    message = None
    if role:
        message = {
            "id": node_id,
            "author": {"role": role, "name": extra.pop("name", None)},
            "create_time": extra.pop("create_time", 1735787045.5),
            "content": extra.pop("content", {"content_type": "text", "parts": [text]}),
            "metadata": extra.pop("metadata", {}),
            "recipient": extra.pop("recipient", "all"),
        }
    return {"id": node_id, "message": message, "parent": parent, "children": children}


def chatgpt_conversation(**changes: Any) -> dict[str, Any]:
    """A thread with a hidden system message, an abandoned branch and tool plumbing."""
    mapping = {
        "root": node("root", None, ["sys"]),
        "sys": node(
            "sys",
            "root",
            ["u1"],
            "system",
            "",
            metadata={"is_visually_hidden_from_conversation": True},
        ),
        "u1": node("u1", "sys", ["a-old", "a-call"], "user", "วิธีตั้งราคางานฟรีแลนซ์"),
        "a-old": node(
            "a-old", "u1", [], "assistant", "An answer that was regenerated."
        ),
        "a-call": node(
            "a-call",
            "u1",
            ["tool"],
            "assistant",
            content={"content_type": "code", "text": "search('pricing')"},
            recipient="web",
        ),
        "tool": node("tool", "a-call", ["a1"], "tool", "raw search output", name="web"),
        "a1": node(
            "a1",
            "tool",
            ["u2"],
            "assistant",
            content={
                "content_type": "multimodal_text",
                "parts": [
                    "Charge by value.",
                    {
                        "content_type": "image_asset_pointer",
                        "asset_pointer": "file://x",
                    },
                ],
            },
        ),
        "u2": node("u2", "a1", [], "user", f"My key is {FAKE_KEY} thanks"),
    }
    conversation = {
        "id": "11111111-2222-3333-4444-555555555555",
        "title": "Freelance pricing: ตั้งราคา",
        "create_time": 1735787045.5,  # 2025-01-02T03:04:05Z
        "update_time": 1735790000.0,
        "mapping": mapping,
        "current_node": "u2",
    }
    conversation.update(changes)
    return conversation


def claude_conversation(**changes: Any) -> dict[str, Any]:
    conversation = {
        "uuid": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "name": "Weekly plan",
        "summary": "",
        "created_at": "2025-03-04T05:06:07.123456Z",
        "updated_at": "2025-03-04T06:00:00.000000Z",
        "account": {"uuid": "acc"},
        "chat_messages": [
            {
                "uuid": "m1",
                "text": "Plan my week",
                "content": [{"type": "text", "text": "Plan my week"}],
                "sender": "human",
                "created_at": "2025-03-04T05:06:07.123456Z",
                "attachments": [{"file_name": "goals.md", "extracted_content": "x"}],
                "files": [],
            },
            {
                "uuid": "m2",
                "text": "",
                "content": [
                    {"type": "thinking", "thinking": "private reasoning"},
                    {"type": "tool_use", "name": "calendar", "input": {}},
                    {"type": "text", "text": "Monday: write."},
                ],
                "sender": "assistant",
                "created_at": "2025-03-04T05:06:30.000000Z",
            },
            {
                "uuid": "m3",
                "text": "Legacy text only",
                "content": [],
                "sender": "human",
                "created_at": "2025-03-04T05:07:00.000000Z",
            },
        ],
    }
    conversation.update(changes)
    return conversation


def write_zip(path: Path, files: dict[str, Any]) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, json.dumps(data, ensure_ascii=False))
    return path


@pytest.fixture
def api(tmp_path: Path) -> KnowledgeApi:
    catalog = tmp_path / "catalog.json"
    catalog.write_text(
        json.dumps({"schema_version": CATALOG_SCHEMA_VERSION, "documents": []}),
        encoding="utf-8",
    )
    return KnowledgeApi(
        catalog, token="", environment="development", store=MemoryStore(spaces=(SPACE,))
    )


@pytest.fixture
def client(api: KnowledgeApi) -> store_sync.StoreClient:
    def handle(request: httpx.Request) -> httpx.Response:
        response = api.handle(
            request.method,
            str(request.url.raw_path, "ascii"),
            headers=dict(request.headers),
            body=request.content,
        )
        return httpx.Response(response.status, json=response.payload)

    http = httpx.Client(
        transport=httpx.MockTransport(handle), base_url="https://api.test"
    )
    return store_sync.StoreClient(
        http, read_token=lambda: "r", write_token=lambda: "w", page=2
    )


def load(path: Path, **options: Any) -> list[chat_import.Conversation]:
    return chat_import.conversations(chat_import.read_sources(path), **options)


def stored(client: store_sync.StoreClient) -> dict[str, dict[str, Any]]:
    return client.list_all(SPACE, "sessions/imported/")


def test_chatgpt_thread_follows_the_shown_branch(tmp_path: Path) -> None:
    export = write_zip(
        tmp_path / "chatgpt.zip",
        {"user.json": {"id": "u"}, "conversations.json": [chatgpt_conversation()]},
    )
    (conversation,) = load(export)

    assert conversation.provider == "chatgpt"
    assert conversation.id == "11111111-2222-3333-4444-555555555555"
    assert [m.role for m in conversation.messages] == ["user", "assistant", "user"]
    assert conversation.messages[0].text == "วิธีตั้งราคางานฟรีแลนซ์"
    assert conversation.messages[1].text == "Charge by value.\n\n[image_asset_pointer]"
    body = chat_import.render(conversation).decode()
    assert "regenerated" not in body  # the abandoned branch
    assert "raw search output" not in body  # tool plumbing
    assert "created: 2025-01-02T03:04:05Z" in body
    assert "message_count: 3" in body
    assert 'conversation_id: "11111111-2222-3333-4444-555555555555"' in body
    assert f"source_sha256: {conversation.source_sha256}" in body
    assert len(conversation.source_sha256) == 64


def test_chatgpt_with_tools_and_without_current_node(tmp_path: Path) -> None:
    record = chatgpt_conversation()
    del record["current_node"]
    export = tmp_path / "conversations.json"
    export.write_text(json.dumps([record]), encoding="utf-8")

    (conversation,) = load(export, with_tools=True)

    # Without current_node the last child is followed at each fork.
    assert [m.role for m in conversation.messages] == [
        "user",
        "tool",
        "tool",
        "assistant",
        "user",
    ]
    assert conversation.messages[1].name == "web"
    assert "## Tool: web" in chat_import.render(conversation).decode()


def test_chatgpt_shards_are_all_read_and_the_latest_copy_wins(tmp_path: Path) -> None:
    older = chatgpt_conversation(update_time=1.0, title="Old title")
    other = chatgpt_conversation(id="99999999-0000-0000-0000-000000000000")
    export = write_zip(
        tmp_path / "chatgpt.zip",
        {
            "export/conversations-000.json": [chatgpt_conversation(), other],
            "export/conversations-001.json": [older],
            "export/message_feedback.json": [],
        },
    )

    found = load(export)

    assert len(found) == 2
    assert {c.title for c in found} == {"Freelance pricing: ตั้งราคา"}
    assert {c.source_name for c in found} == {"conversations-000.json"}


def test_claude_messages_attachments_and_legacy_text(tmp_path: Path) -> None:
    export = write_zip(
        tmp_path / "claude.zip",
        {
            "users.json": [],
            "projects.json": [],
            "conversations.json": [claude_conversation()],
        },
    )
    (conversation,) = load(export)

    assert conversation.provider == "claude"
    assert [(m.role, m.text) for m in conversation.messages] == [
        ("user", "Plan my week\n\nAttached: goals.md"),
        ("assistant", "Monday: write."),
        ("user", "Legacy text only"),
    ]
    body = chat_import.render(conversation).decode()
    assert "private reasoning" not in body
    assert "created: 2025-03-04T05:06:07Z" in body
    assert "## Assistant (2025-03-04 05:06 UTC)" in body
    (with_tools,) = load(export, with_tools=True)
    assert with_tools.messages[1].text == "[tool_use: calendar]\n\nMonday: write."


def test_provider_filter_and_unknown_records(tmp_path: Path) -> None:
    export = tmp_path / "conversations.json"
    export.write_text(
        json.dumps([chatgpt_conversation(), claude_conversation(), {"x": 1}, "junk"]),
        encoding="utf-8",
    )

    assert [c.provider for c in load(export, provider="claude")] == ["claude"]
    assert len(load(export)) == 2


def test_keys_are_hidden_everywhere(tmp_path: Path) -> None:
    record = chatgpt_conversation(
        title=f"deploy with password=hunter2secret {FAKE_KEY}"
    )
    export = tmp_path / "conversations.json"
    export.write_text(json.dumps([record]), encoding="utf-8")
    (conversation,) = load(export)

    body = chat_import.render(conversation).decode()
    path = chat_import.document_path(conversation, "sessions/imported")

    for leak in (FAKE_KEY, "hunter2secret"):
        assert leak not in body
        assert leak.lower() not in path
    assert "<hidden>" in body
    # Ids and the export hash are not text and stay whole.
    assert record["id"] in body


@pytest.mark.parametrize(
    "text",
    [
        "Bearer abcdefgh12345678",
        # A made-up JWT, joined here so no scanner reads it as a real one.
        ".".join(
            ("eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiIxMjM0NTY3ODkwIn0", "c2lnbmF0dXJlMTIz")
        ),
        "ghp_" + "0123456789abcdefghij0123456789abcdef",
        "https://x.test/cb?code=abc123&state=ok",
        "AKIA" + "ABCDEFGHIJKLMNOP",
    ],
)
def test_scrub_hides_key_shapes(text: str) -> None:
    cleaned = chat_import.scrub(f"before {text} after")
    assert "<hidden>" in cleaned
    assert cleaned.startswith("before ")
    assert cleaned.endswith((" after", "&state=ok after"))


def test_scrub_leaves_plain_text_and_urls_alone() -> None:
    text = "อ่านที่ https://example.com/docs/getting-started แล้วสรุป 3 ข้อ ภายใน 2025-01-02"
    assert chat_import.scrub(text) == text


@pytest.mark.parametrize(
    "where",
    ["title", "message", "attachment"],
)
def test_company_conversations_are_skipped_and_counted(
    tmp_path: Path, client: store_sync.StoreClient, where: str
) -> None:
    record = claude_conversation()
    if where == "title":
        record["name"] = "NexaTech sprint notes"
    elif where == "message":
        record["chat_messages"][1]["content"][2]["text"] = "see booknexatech repo"
    else:
        record["chat_messages"][0]["attachments"][0]["extracted_content"] = "CuteERP"
    export = write_zip(
        tmp_path / "claude.zip",
        {"conversations.json": [record, claude_conversation(uuid="other", name="Ok")]},
    )

    report = chat_import.run_import(client, SPACE, load(export))

    assert report.company == 1
    assert len(report.new) == 1
    assert all("nexatech" not in path for path in stored(client))
    assert len(stored(client)) == 1


def test_skip_pattern_leaves_more_out(tmp_path: Path) -> None:
    export = tmp_path / "conversations.json"
    export.write_text(json.dumps([claude_conversation()]), encoding="utf-8")
    import re

    (conversation,) = load(export, skip=re.compile("weekly plan", re.IGNORECASE))
    assert conversation.company is True


def test_import_writes_once_and_a_second_run_writes_nothing(
    tmp_path: Path, client: store_sync.StoreClient
) -> None:
    export = tmp_path / "conversations.json"
    export.write_text(
        json.dumps([chatgpt_conversation(), claude_conversation()], ensure_ascii=False),
        encoding="utf-8",
    )

    first = chat_import.run_import(client, SPACE, load(export))
    second = chat_import.run_import(client, SPACE, load(export))

    key = chat_import.conversation_key(load(export)[0])
    assert sorted(first.new) == [
        f"sessions/imported/chatgpt/2025/2025-01-02-freelance-pricing-ตั้งราคา-{key}.md",
        sorted(first.new)[1],
    ]
    assert sorted(first.new)[1].startswith(
        "sessions/imported/claude/2025/2025-03-04-weekly-plan-"
    )
    assert (second.new, second.changed, second.unchanged) == ([], [], 2)
    assert {meta["version"] for meta in stored(client).values()} == {1}
    document = client.get(SPACE, sorted(first.new)[1]).decode()
    assert document.startswith('---\ntitle: "Weekly plan"\n')


def test_a_new_export_of_the_same_conversation_is_not_a_change(
    tmp_path: Path, client: store_sync.StoreClient
) -> None:
    first = tmp_path / "a" / "conversations.json"
    second = tmp_path / "b" / "conversations.json"
    for path, extra in ((first, []), (second, [claude_conversation(uuid="new-one")])):
        path.parent.mkdir()
        path.write_text(json.dumps([claude_conversation(), *extra]), encoding="utf-8")

    chat_import.run_import(client, SPACE, load(first))
    report = chat_import.run_import(client, SPACE, load(second))

    assert (len(report.new), report.changed, report.unchanged) == (1, [], 1)


def test_a_changed_or_renamed_conversation_updates_its_own_document(
    tmp_path: Path, client: store_sync.StoreClient
) -> None:
    export = tmp_path / "conversations.json"
    export.write_text(json.dumps([claude_conversation()]), encoding="utf-8")
    (path,) = chat_import.run_import(client, SPACE, load(export)).new

    record = claude_conversation(name="Renamed plan")
    record["chat_messages"].append(
        {
            "uuid": "m4",
            "content": [{"type": "text", "text": "One more thing"}],
            "sender": "human",
            "created_at": "2025-03-05T00:00:00Z",
        }
    )
    export.write_text(json.dumps([record]), encoding="utf-8")
    report = chat_import.run_import(client, SPACE, load(export))

    assert (report.new, report.changed) == ([], [path])
    listing = stored(client)
    assert list(listing) == [path]  # no duplicate under the new title
    assert listing[path]["version"] == 2
    body = client.get(SPACE, path).decode()
    assert "One more thing" in body
    assert 'title: "Renamed plan"' in body


def test_a_document_changed_meanwhile_is_refused_not_overwritten(
    tmp_path: Path, client: store_sync.StoreClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    export = tmp_path / "conversations.json"
    export.write_text(json.dumps([claude_conversation()]), encoding="utf-8")
    (path,) = chat_import.run_import(client, SPACE, load(export)).new
    export.write_text(json.dumps([claude_conversation(name="Mine")]), encoding="utf-8")

    real_get = client.get

    def get_then_edit(space: str, doc: str, **kwargs: Any) -> bytes:
        content = real_get(space, doc, **kwargs)
        client.put(space, doc, b"edited by hand", if_version=1)
        return content

    monkeypatch.setattr(client, "get", get_then_edit)
    report = chat_import.run_import(client, SPACE, load(export))

    assert report.changed == []
    assert len(report.failed) == 1
    assert "409" in report.failed[0]
    assert real_get(SPACE, path) == b"edited by hand"


def test_dry_run_plans_and_writes_nothing(
    tmp_path: Path,
    client: store_sync.StoreClient,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    export = write_zip(
        tmp_path / "export.zip",
        {
            "conversations.json": [
                chatgpt_conversation(),
                claude_conversation(),
                claude_conversation(uuid="c2", name="CuteERP rollout"),
                claude_conversation(uuid="c3", chat_messages=[]),
            ]
        },
    )
    monkeypatch.setattr(store_sync, "connect", lambda: client)

    assert chat_import.main([str(export), "--dry-run"]) == 0

    out = capsys.readouterr().out
    assert "Conversations found: 4" in out
    assert "New, would be written: 2" in out
    assert "Skipped, names the company: 1" in out
    assert "Skipped, no text: 1" in out
    assert "  new  sessions/imported/chatgpt/2025/2025-01-02-" in out
    assert "CuteERP" not in out
    assert "Plan my week" not in out
    assert stored(client) == {}

    assert chat_import.main([str(export)]) == 0
    assert len(stored(client)) == 2
    assert "New, written: 2" in capsys.readouterr().out


def test_dry_run_without_the_store_shows_everything_as_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    export = tmp_path / "conversations.json"
    export.write_text(json.dumps([claude_conversation()]), encoding="utf-8")

    def offline() -> store_sync.StoreClient:
        raise store_sync.SyncError("EMPIRE_KNOWLEDGE_API is not set")

    monkeypatch.setattr(store_sync, "connect", offline)

    assert chat_import.main([str(export), "--dry-run"]) == 0
    assert "The store was not read" in capsys.readouterr().out
    assert chat_import.main([str(export)]) == 1
    assert "EMPIRE_KNOWLEDGE_API" in capsys.readouterr().err


def test_bad_input_is_reported_without_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty_zip = write_zip(tmp_path / "empty.zip", {"user.json": {}})
    broken = tmp_path / "conversations.json"
    broken.write_text("{not json", encoding="utf-8")

    assert chat_import.main([str(empty_zip), "--dry-run"]) == 1
    assert chat_import.main([str(broken), "--dry-run"]) == 1
    assert chat_import.main([str(tmp_path / "missing.zip"), "--dry-run"]) == 1
    assert chat_import.main([str(broken), "--prefix", "../x", "--dry-run"]) == 1
    err = capsys.readouterr().err
    assert "no conversations.json in that zip" in err
    assert "not valid JSON" in err


def test_untitled_undated_and_idless_conversations_still_get_a_stable_path() -> None:
    source = chat_import.Source("conversations.json", "0" * 64, [])
    record = {
        "chat_messages": [
            {"sender": "human", "content": [{"type": "text", "text": "hi"}]}
        ]
    }
    first = chat_import.parse_conversation(record, source)
    again = chat_import.parse_conversation(record, source)
    assert first is not None
    assert again is not None

    path = chat_import.document_path(first, "sessions/imported")

    assert path.startswith("sessions/imported/claude/undated/undated-untitled-")
    assert path == chat_import.document_path(again, "sessions/imported")
    assert chat_import.slugify("  ราคา / Price?? 2025!  ") == "ราคา-price-2025"


def test_an_edit_of_a_source_line_inside_a_message_is_a_change() -> None:
    head = b"---\nsource_file: a.zip\n---\n\n## You\n\n"
    assert chat_import.same_text(
        head + b"hi\n", head.replace(b"a.zip", b"b.zip") + b"hi\n"
    )
    assert not chat_import.same_text(
        head + b"source_file: x\n", head + b"source_file: y\n"
    )


def test_claude_tool_calls_keep_arguments_and_answers() -> None:
    tool = chat_import._claude_tool
    call = {"name": "calendar", "input": {"day": "จันทร์"}}
    assert tool("tool_use", call) == '[tool_use: calendar] {"day": "จันทร์"}'
    answer = {"name": "calendar", "content": [{"type": "text", "text": "free"}]}
    assert tool("tool_result", answer) == "[tool_result: calendar] free"


def test_a_bearer_value_after_a_key_name_is_hidden() -> None:
    word = "opaque-" + "credential"
    assert word not in chat_import.scrub(f"access_token: Bearer {word}")


def test_skip_pattern_sees_the_lines_of_a_message(tmp_path: Path) -> None:
    import re

    record = claude_conversation()
    record["chat_messages"][0]["text"] = "first\nConfidential\nlast"
    export = tmp_path / "conversations.json"
    export.write_text(json.dumps([record]), encoding="utf-8")
    (conversation,) = load(export, skip=re.compile(r"(?m)^Confidential$"))
    assert conversation.company is True


def test_an_older_export_does_not_undo_a_newer_one(
    tmp_path: Path, client: store_sync.StoreClient
) -> None:
    export = tmp_path / "conversations.json"
    newer = claude_conversation(updated_at="2025-05-02T00:00:00Z", name="Newer")
    older = claude_conversation(updated_at="2025-05-01T00:00:00Z", name="Older")
    for record in (newer, older):
        export.write_text(json.dumps([record]), encoding="utf-8")
        report = chat_import.run_import(client, SPACE, load(export))
    assert report.unchanged == 1
    ((path, _),) = stored(client).items()
    assert b"# Newer" in client.get(SPACE, path)


def test_old_text_stays_beside_tool_blocks_and_bad_characters_do_not_stop_the_run(
    tmp_path: Path,
) -> None:
    record = claude_conversation()
    record["chat_messages"][1]["content"] = [{"type": "tool_use", "name": "calendar"}]
    record["chat_messages"][1]["text"] = "Old text \ud800"
    export = tmp_path / "conversations.json"
    export.write_text(json.dumps([record]), encoding="utf-8")
    (conversation,) = load(export, with_tools=True)
    body = chat_import.render(conversation).decode()
    assert "Old text ?\n\n[tool_use: calendar]" in body


def test_a_message_that_gives_a_password_is_withheld_whole() -> None:
    word = "plain" + "word"
    label = "pass" + "word"
    for name in (
        label,
        f"**{label}**",
        f'"{label}"',
        f'\\"{label}\\"',
        label.upper(),
        "SECRET" + "_KEY",
        "api" + "_key",
        "access" + "_token",
        f"db_{label}_main",
        f"Database {label} (temporary)",
        f"{label} for the shop, new one",
        "รหัสผ่าน",
    ):
        for value in (
            word,
            f'"two words {word}"',
            f"`{word}`",
            f"|2-  # note\r\n  first\r\n\r\n  {word}",
            f"\n```text\n{word}\n```",
            f"\n\n{word}",
        ):
            for sign in (":", " ="):
                text = f"before {name}{sign} {value} after"
                assert chat_import.scrub(text) == chat_import.WITHHELD, text
    assert word not in chat_import.scrub(f"the {label} is {word}")
    for name in (label, "pwd", "access" + "_token"):
        address = "see https://example.test/cb?" + name + "=" + word + "&state=ok"
        assert chat_import.scrub(address) == chat_import.WITHHELD
    assert word not in chat_import.scrub(f"รหัสผ่านคือ {word}")
    for command in (
        f"docker login --{label} {word}",
        f"sshpass -p {word} ssh host",
        f"<db><{label}>{word}</{label}></db>",
        f"machine host login me {label} {word}",
        f"mysql -u me -p{word} shop",
        f"CREATE USER me IDENTIFIED BY '{word}'",
    ):
        assert chat_import.scrub(command) == chat_import.WITHHELD, command
    for kept in (
        "How do I reset a forgotten password? Use the link on the sign-in page.",
        "max_tokens: 100 and a tokenizer: fast",
    ):
        assert chat_import.scrub(kept) == kept


def test_a_long_name_does_not_stall_the_import() -> None:
    started = time.monotonic()
    for name in ("secret", "api" + "_key", "token"):
        chat_import.scrub((name + "_a" * 20_000 + " ") * 3)
        chat_import.scrub((name + "_") * 20_000)
    chat_import.scrub("a-" * 40_000)
    assert time.monotonic() - started < 5


def test_reasoning_stays_out_and_half_an_emoji_is_no_problem(tmp_path: Path) -> None:
    record = chatgpt_conversation(title="half \ud83d")
    for key in ("id", "conversation_id"):
        record.pop(key, None)
    for node in record["mapping"].values():
        message = node.get("message")
        if message and message["author"]["role"] == "assistant":
            message["channel"] = "analysis"
    export = tmp_path / "conversations.json"
    export.write_text(json.dumps([record]), encoding="utf-8")
    (conversation,) = load(export)
    assert {m.role for m in conversation.messages} == {"user"}
    assert chat_import.render(conversation)


def test_passwords_in_addresses_are_hidden() -> None:
    word = "plain" + "word"
    for text in (
        f"postgresql://owner:{word}@db.example.test:5432/app",
        f"redis://:{word}@cache.example.test",
        f"mysql://owner:p@{word}@db.example.test/app",
    ):
        assert word not in chat_import.scrub(f"see {text} now"), text
        assert chat_import.scrub(f"see {text} now").endswith(" now")
    plain = "see https://example.test:8080/a and http://localhost:3000"
    assert chat_import.scrub(plain) == plain


def test_a_password_after_a_longer_phrase_is_withheld() -> None:
    word = "hunter" + "two"
    text = f"The {'pass' + 'word'} for the new staging database is {word}"
    assert chat_import.scrub(text) == chat_import.WITHHELD


def test_a_folder_is_searched_as_deep_as_a_zip(tmp_path: Path) -> None:
    inner = tmp_path / "export" / "data"
    inner.mkdir(parents=True)
    (inner / "conversations.json").write_text(
        json.dumps([claude_conversation()]), encoding="utf-8"
    )
    assert len(chat_import.read_sources(tmp_path / "export")) == 1


def test_a_copy_in_another_folder_is_not_overwritten() -> None:
    folder = "sessions/imported/claude"
    name = "2025-01-02-plan-0123456789ab.md"
    backup, ours = f"{folder}/a-backup/{name}", f"{folder}/2025/{name}"
    found = chat_import.existing_by_key({backup: {}, ours: {}}, folder)
    assert found == {"0123456789ab": ours}
    assert chat_import.existing_by_key({backup: {}}, folder) == {}
    other_year = f"{folder}/2024/{name}"
    assert chat_import.existing_by_key({other_year: {}}, folder) == {}


def test_idless_conversations_that_look_alike_are_reported_not_written(
    client: store_sync.StoreClient,
) -> None:
    def record(*texts: str) -> dict[str, Any]:
        return {
            "chat_messages": [
                {"sender": "human", "content": [{"type": "text", "text": text}]}
                for text in texts
            ]
        }

    def read(*records: dict[str, Any]) -> list[chat_import.Conversation]:
        source = chat_import.Source("conversations.json", "0" * 64, list(records))
        return chat_import.conversations([source])

    # The same conversation with more messages is one document.
    grown = read(record("hi"), record("hi", "one"))
    assert [len(c.messages) for c in grown] == [2]
    assert len(chat_import.run_import(client, SPACE, grown).new) == 1
    before = stored(client)

    one, two = record("hi", "one"), record("hi", "two")
    for records in ((one, two), (two, one), (one, two, one)):
        report = chat_import.run_import(client, SPACE, read(*records))
        assert len(report.failed) == 1
        assert (report.new, report.changed) == ([], [])
    assert stored(client) == before


def test_dry_run_plans_when_the_store_does_not_answer(
    tmp_path: Path,
    client: store_sync.StoreClient,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    export = tmp_path / "conversations.json"
    export.write_text(json.dumps([claude_conversation()]), encoding="utf-8")

    def down(*_: Any) -> dict[str, Any]:
        raise store_sync.SyncError("the store does not answer")

    monkeypatch.setattr(client, "list_all", down)
    monkeypatch.setattr(store_sync, "connect", lambda: client)

    assert chat_import.main([str(export), "--dry-run"]) == 1
    printed = capsys.readouterr()
    assert "The store was not read" in printed.out
    assert "New, would be written: 1" in printed.out
    assert "does not answer" in printed.err
    assert chat_import.main([str(export)]) == 1
