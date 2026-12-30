#!/usr/bin/env python3
"""Bring exported chat history (ChatGPT, Claude.ai) into the hosted document store.

    uv run python scripts/chat_import.py EXPORT --dry-run
    uv run python scripts/chat_import.py EXPORT [--provider auto|chatgpt|claude]
        [--space knowledge-base] [--prefix sessions/imported] [--with-tools]
        [--skip-pattern REGEX]

EXPORT is the zip either app sends (read in place, never unpacked), an unpacked export
folder, or one ``conversations.json``. ChatGPT exports hold ``conversations.json`` or
shards named ``conversations-NNN.json``; Claude.ai exports hold ``conversations.json``.

One Markdown document is written per conversation, as
``<prefix>/<provider>/<yyyy>/<yyyy-mm-dd>-<slug>-<key>.md``. ``<key>`` is a short hash of
the conversation id: it is what makes a second run find the same document again, so a
renamed conversation keeps its path and no duplicate is made. A document is written only
when its text differs from the store's, with the version just read as ``if_version``; a
document somebody changed in the meantime is refused, never overwritten.

Before anything is written, text that looks like a key or token is replaced by ``<hidden>``,
a message that names a secret and gives it ("password: ...", "api_key = ...") is withheld
whole, and a conversation that names the company (NexaTech and the names the owner's guard
blocks) is left out; only their number is printed. ``--dry-run`` prints the counts
and the paths, and writes nothing. No message text is printed in either mode.
Run one import at a time: two at once can write a renamed conversation twice.

Tokens are minted as in ``store_sync.py``.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import re
import sys
import unicodedata
import zipfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import store_sync  # noqa: E402 - after scripts/ is on sys.path

from document_store import (  # noqa: E402 - after the repo root is on sys.path
    MAX_DOCUMENT_BYTES,
    StoreError,
    check_path,
    check_prefix,
)

PROVIDERS = ("chatgpt", "claude")
DEFAULT_PREFIX = "sessions/imported"
# One conversations file is read into memory; a larger entry is refused, not half-read.
MAX_SOURCE_BYTES = 2 * 1024 * 1024 * 1024
SOURCE_NAME_RE = re.compile(r"^conversations(-\d+)?\.json$")
KEY_LENGTH = 12
KEY_RE = re.compile(rf"-([0-9a-f]{{{KEY_LENGTH}}})\.md$")
OWN_PATH_RE = re.compile(r"^(?:(\d{4})/\1-\d\d-\d\d|undated/undated)-[^/]+$")
SLUG_LENGTH = 60

# The company whose work and data never reach personal systems: the names the hub's
# agent_guards.py blocks (COMPANY, COMPANY_PATH), plus the plain company name.
COMPANY_RE = re.compile(
    r"(nexatech|booknexatech|hamuesoh|cocofriday|cuteerp)", re.IGNORECASE
)

# Redaction: the same rules as the hub's session diary (session_hooks.scrub). They are
# copied, not imported, because no repository may depend on the hub.
SECRET_LIKE = re.compile(
    r"(eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]+|sk-[\w-]{16,}|gh[pousr]_\w{20,}"
    r"|github_pat_\w{20,}|xox[abpr]-[\w-]{10,}|AKIA[0-9A-Z]{16}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(-----END [A-Z ]*PRIVATE KEY-----|$))",
    re.DOTALL,
)
# A password has no shape of its own, and people write it in too many ways to cut it out
# (quotes, YAML blocks, code fences, the next line, a command-line flag). So a message
# with the name of a secret and a value after it is withheld whole, even when it turns out
# to be harmless ("To reset your password: open Settings"): losing a message costs less
# than storing a password. An address with such a parameter counts too.
SECRET_NAME = (
    r"(?:pass(?:word|wd|phrase|code)|pwd|รหัสผ่าน|พาสเวิร์ด|secret|credential"
    r"|api[_ -]?key|access[_ -]?key|private[_ -]?key|token(?![a-rt-z]|s\b))"
)
GIVES_A_SECRET = re.compile(
    # The sign may come later on the line: "password (temporary): ...", "**Password** = ...".
    rf"(?i){SECRET_NAME}(?:[^\n:=|\uff1a]{{0,80}}[:=|\uff1a]|\s{{1,20}}[:=|\uff1a]|[^\n]{{0,80}}(?:\bis\b|คือ))"
    rf"|--[\w-]{{0,30}}{SECRET_NAME}[\w-]{{0,30}}\s+\S"
    r"|\b(?:mysql|mysqldump|mariadb|sshpass)\b[^\n]{0,200}\s-p\s?\S|\bidentified\s+by\b"
    # XML (<password>...) and .netrc (login me password ...).
    rf"|<[\w:.-]{{0,40}}{SECRET_NAME}[^<>\n]{{0,80}}>\s*[^\s<]"
    r"|\blogin\s+\S{1,200}\s+password\s+\S"
)
WITHHELD = "<hidden: a password or key was written here>"
AUTH = re.compile(r"(?i)\b(bearer|basic|token)\s+[\w.~+/=-]{8,}")
# The password in an address: postgresql://user:password@host (it may hold a bare "@").
USERINFO = re.compile(
    r"(\b[a-z][a-z0-9+.-]{0,30}://[^\s:/@]*:)[^\s/]+(?=@)", re.IGNORECASE
)
QUERY = re.compile(
    r"(?i)([?&#](?:code|token|access_token|id_token|key|apikey|api_key|sig|signature"
    r"|secret|auth|password|x-amz-[a-z-]+)=)[^&\s#]+"
)
B64 = re.compile(r"[A-Za-z0-9+/_-]{32,}={0,2}")
MIXED = re.compile(r"[\w.+=-]{20,}")  # no "/": URLs and paths stay readable
HIDDEN = "<hidden>"


def _mixed(run: str) -> bool:
    return bool(re.search(r"[A-Za-z]", run) and re.search(r"\d", run))


def scrub(text: str) -> str:
    """Hide what looks like a key; a text that names a secret and gives it goes whole.
    Else: known key shapes, ``Bearer ...``, secret URL parameters, and any long run of letters mixed with digits (a safety net)."""
    # A lone half of an emoji, which JSON can hold, cannot be stored.
    text = text.encode("utf-8", "replace").decode("utf-8")
    if GIVES_A_SECRET.search(text):
        return WITHHELD
    # "Bearer ..." first: hiding `token: Bearer` would leave the credential after it bare.
    text = SECRET_LIKE.sub(HIDDEN, AUTH.sub(lambda m: m.group(1) + " " + HIDDEN, text))
    text = USERINFO.sub(lambda m: m.group(1) + HIDDEN, text)
    text = QUERY.sub(lambda m: m.group(1) + HIDDEN, text)
    parts = re.split(r"(https?://\S+)", text)
    text = "".join(
        part
        if index % 2
        else B64.sub(lambda m: HIDDEN if _mixed(m.group()) else m.group(), part)
        for index, part in enumerate(parts)
    )
    return MIXED.sub(
        lambda m: (
            HIDDEN
            if _mixed(m.group()) and "." not in m.group()[:-1].strip(".")
            else m.group()
        ),
        text,
    )


class ImportError_(RuntimeError):
    """The export cannot be read; the message never holds conversation text."""


@dataclass(frozen=True)
class Message:
    role: str  # "user", "assistant" or "tool"
    text: str
    time: datetime | None = None
    name: str = ""


@dataclass(frozen=True)
class Conversation:
    provider: str
    id: str
    title: str
    created: datetime | None
    updated: datetime | None
    messages: tuple[Message, ...]
    source_name: str
    source_sha256: str
    company: bool
    ambiguous: bool = False


@dataclass(frozen=True)
class Source:
    name: str
    sha256: str
    records: list[Any]


@dataclass
class Report:
    found: int = 0
    new: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    unchanged: int = 0
    company: int = 0
    empty: int = 0
    too_large: int = 0
    failed: list[str] = field(default_factory=list)


# ---------- reading the export ----------


def _parse(name: str, raw: bytes) -> Source:
    try:
        data = json.loads(raw)
    except ValueError:
        raise ImportError_(f"{name} is not valid JSON") from None
    if isinstance(data, dict):
        # Tolerated wrappers: one conversation, or {"conversations": [...]}.
        inner = data.get("conversations")
        data = inner if isinstance(inner, list) else [data]
    if not isinstance(data, list):
        raise ImportError_(f"{name} does not hold a list of conversations")
    return Source(name, hashlib.sha256(raw).hexdigest(), data)


def read_sources(export: Path) -> list[Source]:
    """Every conversations file of a zip, a folder or one JSON file, in name order."""
    if export.is_dir():
        # Subfolders too, as in a zip: an unpacked export may keep them.
        files = sorted(
            p
            for p in export.rglob("conversations*.json")
            if p.is_file() and SOURCE_NAME_RE.match(p.name)
        )
        if not files:
            raise ImportError_("no conversations.json in that folder")
        return [_parse(p.name, _read_file(p)) for p in files]
    if not export.is_file():
        raise ImportError_("the export was not found")
    if zipfile.is_zipfile(export):
        sources = []
        with zipfile.ZipFile(export) as archive:
            entries = sorted(
                (
                    info
                    for info in archive.infolist()
                    if not info.is_dir()
                    and SOURCE_NAME_RE.match(info.filename.rsplit("/", 1)[-1])
                ),
                key=lambda info: info.filename,
            )
            if not entries:
                raise ImportError_("no conversations.json in that zip")
            for info in entries:
                name = info.filename.rsplit("/", 1)[-1]
                if info.file_size > MAX_SOURCE_BYTES:
                    raise ImportError_(f"{name} is too large to read")
                sources.append(_parse(name, archive.read(info)))
        return sources
    return [_parse(export.name, _read_file(export))]


def _read_file(path: Path) -> bytes:
    if path.stat().st_size > MAX_SOURCE_BYTES:
        raise ImportError_(f"{path.name} is too large to read")
    return path.read_bytes()


def detect(record: Any) -> str | None:
    if not isinstance(record, dict):
        return None
    if isinstance(record.get("mapping"), dict):
        return "chatgpt"
    if isinstance(record.get("chat_messages"), list):
        return "claude"
    return None


def _time(value: Any) -> datetime | None:
    """ChatGPT writes Unix seconds, Claude.ai ISO 8601; anything else is no time."""
    try:
        if isinstance(value, bool):
            return None
        if isinstance(value, int | float):
            return datetime.fromtimestamp(float(value), UTC)
        if isinstance(value, str) and value.strip():
            parsed = datetime.fromisoformat(value.strip())
            return (
                parsed.replace(tzinfo=UTC)
                if parsed.tzinfo is None
                else parsed.astimezone(UTC)
            )
    except (ValueError, OverflowError, OSError):
        return None
    return None


def _text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.encode("utf-8", "replace").decode("utf-8").strip()


# ChatGPT content types that are not part of what was said: the user's custom
# instructions, the model's memory and its private reasoning.
CHATGPT_SKIPPED = frozenset(
    {
        "user_editable_context",
        "model_editable_context",
        "thoughts",
        "reasoning_recap",
    }
)


def _chatgpt_text(content: Any) -> str:
    if not isinstance(content, dict) or content.get("content_type") in CHATGPT_SKIPPED:
        return ""
    parts = content.get("parts")
    if isinstance(parts, list):
        found = []
        for part in parts:
            if isinstance(part, str):
                found.append(part)
            elif isinstance(part, dict):
                # Spoken turns carry their words in "text"; pictures and sound have
                # no text and leave a marker.
                found.append(
                    _text(part.get("text"))
                    or f"[{_text(part.get('content_type')) or 'attachment'}]"
                )
        return "\n\n".join(p for p in (x.strip() for x in found) if p)
    return _text(content.get("text")) or _text(content.get("result"))


def _chatgpt_thread(record: dict[str, Any]) -> list[dict[str, Any]]:
    """The thread the app shows: from ``current_node`` up to the root, oldest first.
    Edited and regenerated side branches stay out. Without ``current_node`` the last
    child is followed down from the root."""
    mapping: dict[str, Any] = record["mapping"]
    node_id = record.get("current_node")
    chain: list[dict[str, Any]] = []
    seen: set[str] = set()
    if isinstance(node_id, str) and node_id in mapping:
        while isinstance(node_id, str) and node_id in mapping and node_id not in seen:
            seen.add(node_id)
            node = mapping[node_id]
            if not isinstance(node, dict):
                break
            chain.append(node)
            node_id = node.get("parent")
        chain.reverse()
        return chain
    roots = [
        key
        for key, node in mapping.items()
        if isinstance(node, dict) and node.get("parent") not in mapping
    ]
    node_id = roots[0] if roots else None
    while isinstance(node_id, str) and node_id in mapping and node_id not in seen:
        seen.add(node_id)
        node = mapping[node_id]
        if not isinstance(node, dict):
            break
        chain.append(node)
        children = node.get("children")
        node_id = children[-1] if isinstance(children, list) and children else None
    return chain


def _chatgpt_messages(record: dict[str, Any], *, with_tools: bool) -> list[Message]:
    messages = []
    for node in _chatgpt_thread(record):
        message = node.get("message")
        if not isinstance(message, dict):
            continue
        author = message.get("author")
        author = author if isinstance(author, dict) else {}
        role = _text(author.get("role"))
        metadata = message.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        if role not in {"user", "assistant", "tool"}:
            continue
        # A tool's output, and the assistant's call that asked for it, are plumbing.
        plumbing = role == "tool" or (
            role == "assistant" and _text(message.get("recipient")) not in {"", "all"}
        )
        if plumbing and not with_tools:
            continue
        # Private reasoning has a channel of its own; what the app shows has none, or these.
        shown = _text(message.get("channel")) in {"", "final", "commentary"}
        if not plumbing and (
            not shown or metadata.get("is_visually_hidden_from_conversation")
        ):
            continue
        text = _chatgpt_text(message.get("content"))
        if text:
            messages.append(
                Message(
                    "tool" if plumbing else role,
                    text,
                    _time(message.get("create_time")),
                    _text(author.get("name")) or _text(message.get("recipient"))
                    if plumbing
                    else "",
                )
            )
    return messages


def _claude_tool(kind: str, block: dict[str, Any]) -> str:
    """A tool call with its arguments, or a tool's answer with its text."""
    body = block.get("input") if kind == "tool_use" else block.get("content")
    if kind == "tool_result" and isinstance(body, list):
        texts = [_text(b.get("text")) for b in body if isinstance(b, dict)]
        body = "\n".join(t for t in texts if t)
    if body and not isinstance(body, str):
        body = json.dumps(body, ensure_ascii=False)
    mark = f"[{kind}: {_text(block.get('name')) or 'tool'}]"
    return f"{mark} {body}" if body else mark


def _claude_messages(record: dict[str, Any], *, with_tools: bool) -> list[Message]:
    messages = []
    for message in record["chat_messages"]:
        if not isinstance(message, dict):
            continue
        sender = _text(message.get("sender"))
        role = {"human": "user", "assistant": "assistant"}.get(sender)
        if role is None:
            continue
        parts: list[str] = []  # in the order they were said and done
        said = False
        blocks = message.get("content")
        for block in blocks if isinstance(blocks, list) else []:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text":
                parts.append(_text(block.get("text")))
                said = said or bool(parts[-1])
            elif kind in {"tool_use", "tool_result"} and with_tools:
                parts.append(_claude_tool(kind, block))
            # "thinking" (private reasoning) and unknown block types are left out.
        text = "\n\n".join(p for p in parts if p)
        if not said:
            # Older exports carry the text only as a string on the message itself.
            text = "\n\n".join(p for p in [_text(message.get("text")), text] if p)
        names: list[str] = []
        for key in ("attachments", "files"):
            listed = message.get(key)
            names.extend(
                name
                for item in (listed if isinstance(listed, list) else [])
                if isinstance(item, dict) and (name := _text(item.get("file_name")))
            )
        if names:
            text = "\n\n".join(
                p for p in [text, "Attached: " + ", ".join(dict.fromkeys(names))] if p
            )
        if text:
            messages.append(Message(role, text, _time(message.get("created_at"))))
    return messages


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        for item in value.values() if isinstance(value, dict) else value:
            yield from _strings(item)


def parse_conversation(
    record: Any,
    source: Source,
    *,
    provider: str = "auto",
    with_tools: bool = False,
    skip: re.Pattern[str] | None = None,
) -> Conversation | None:
    """One conversation, redacted; None when the record is not a conversation of the
    wanted provider."""
    kind = detect(record)
    if kind is None or provider not in {"auto", kind}:
        return None
    if kind == "chatgpt":
        raw_id = _text(record.get("conversation_id")) or _text(record.get("id"))
        title = _text(record.get("title"))
        created, updated = (
            _time(record.get("create_time")),
            _time(record.get("update_time")),
        )
        messages = _chatgpt_messages(record, with_tools=with_tools)
    else:
        raw_id = _text(record.get("uuid"))
        title = _text(record.get("name"))
        created, updated = (
            _time(record.get("created_at")),
            _time(record.get("updated_at")),
        )
        messages = _claude_messages(record, with_tools=with_tools)
    times = [m.time for m in messages if m.time]
    created = created or (min(times) if times else None)
    if not raw_id:
        # No id in the record: the title, start time and first message stand in, so a
        # second run still finds the same document.
        stamp = created.isoformat() if created else ""
        first = messages[0].text if messages else ""
        raw_id = (
            "noid-"
            + hashlib.sha256(
                f"{title}\n{stamp}\n{first}".encode("utf-8", "replace")
            ).hexdigest()[:24]
        )
    # The company check reads the whole record (titles, text, attachments, tool
    # output), before any redaction and whatever is left out of the document.
    haystack = json.dumps(record, ensure_ascii=False)
    company = bool(COMPANY_RE.search(haystack)) or bool(
        # The owner's pattern sees the raw texts too: in JSON a line break is `\\n`.
        skip and (skip.search(haystack) or any(map(skip.search, _strings(record))))
    )
    return Conversation(
        kind,
        raw_id,
        " ".join(scrub(title).split()),
        created,
        updated,
        tuple(Message(m.role, scrub(m.text), m.time, m.name) for m in messages),
        source.name,
        source.sha256,
        company,
    )


def _continues(one: Conversation, other: Conversation) -> bool:
    """One is the other, or the other with more messages after it."""
    return all(
        (a.role, a.text) == (b.role, b.text)
        for a, b in zip(one.messages, other.messages, strict=False)
    )


def conversations(
    sources: Iterable[Source],
    *,
    provider: str = "auto",
    with_tools: bool = False,
    skip: re.Pattern[str] | None = None,
) -> list[Conversation]:
    """Every conversation once: when shards repeat an id, the latest update wins."""
    latest: dict[tuple[str, str], Conversation] = {}
    for source in sources:
        for record in source.records:
            found = parse_conversation(
                record, source, provider=provider, with_tools=with_tools, skip=skip
            )
            if found is None:
                continue
            key = (found.provider, found.id)
            old = latest.get(key)
            if old and found.id.startswith("noid-") and not _continues(old, found):
                # Same title, start and first message, but another conversation: nothing
                # tells them apart in a later export, so neither is written.
                old = latest[key] = dataclasses.replace(old, ambiguous=True)
            if old and old.ambiguous:
                continue
            floor = datetime.min.replace(tzinfo=UTC)
            if old is None or (found.updated or floor) >= (old.updated or floor):
                latest[key] = found
    return list(latest.values())


# ---------- rendering ----------


def conversation_key(conversation: Conversation) -> str:
    seed = f"{conversation.provider}:{conversation.id}".encode()
    return hashlib.sha256(seed).hexdigest()[:KEY_LENGTH]


def slugify(title: str) -> str:
    """Letters, marks and digits of any script (Thai keeps its vowels and tone marks),
    lower-cased, everything else a hyphen."""
    kept = "".join(
        ch.lower() if unicodedata.category(ch)[0] in "LMN" else "-"
        for ch in unicodedata.normalize("NFC", title)
    )
    slug = re.sub(r"-+", "-", kept).strip("-")[:SLUG_LENGTH].strip("-")
    return slug or "untitled"


def document_path(conversation: Conversation, prefix: str) -> str:
    day = conversation.created.strftime("%Y-%m-%d") if conversation.created else ""
    year = day[:4] or "undated"
    name = f"{day or 'undated'}-{slugify(conversation.title)}"
    key = conversation_key(conversation)
    return check_path(f"{prefix}/{conversation.provider}/{year}/{name}-{key}.md")


def _stamp(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ") if value else ""


def _exact(value: datetime | None) -> list[str]:
    """The part of a second, when there is one: two exports can differ by less than that."""
    return [f"updated_us: {value.microsecond}"] if value and value.microsecond else []


SOURCE_LINE_RE = re.compile(rb"^source_(file|sha256): .*\n", re.MULTILINE)
ROLE_TITLES = {"user": "User", "assistant": "Assistant", "tool": "Tool"}
PROVIDER_TITLES = {"chatgpt": "ChatGPT", "claude": "Claude.ai"}


def render(conversation: Conversation) -> bytes:
    title = conversation.title or "Untitled conversation"
    lines = [
        "---",
        f"title: {json.dumps(title, ensure_ascii=False)}",
        f"tags: [session, imported, {conversation.provider}]",
        f"provider: {conversation.provider}",
        f"conversation_id: {json.dumps(conversation.id, ensure_ascii=False)}",
        f"created: {_stamp(conversation.created)}",
        f"updated: {_stamp(conversation.updated)}",
        *_exact(conversation.updated),
        f"message_count: {len(conversation.messages)}",
        f"source_file: {json.dumps(conversation.source_name, ensure_ascii=False)}",
        f"source_sha256: {conversation.source_sha256}",
        "---",
        "",
        f"# {title}",
        "",
        (
            f"Imported from a {PROVIDER_TITLES[conversation.provider]} data export. "
            "Text that looked like a key or password was replaced by `<hidden>`."
        ),
        "",
    ]
    for message in conversation.messages:
        heading = ROLE_TITLES[message.role]
        if message.name:
            heading += f": {' '.join(scrub(message.name).split())}"
        if message.time:
            heading += f" ({message.time.strftime('%Y-%m-%d %H:%M')} UTC)"
        lines += [f"## {heading}", "", message.text, ""]
    return "\n".join(lines).encode("utf-8", "replace")


def is_older(conversation: Conversation, theirs: bytes) -> bool:
    """The store already holds a later state: an old export must not undo it."""
    head = theirs.partition(b"\n# ")[0]
    found = re.search(rb"^updated: (\S+)$", head, re.MULTILINE)
    exact = re.search(rb"^updated_us: (\d+)$", head, re.MULTILINE)
    if not found:
        return False
    if conversation.updated is None:  # nothing says this copy is newer
        return True
    ours = (_stamp(conversation.updated).encode(), conversation.updated.microsecond)
    return ours < (found.group(1), int(exact.group(1)) if exact else 0)


def same_text(ours: bytes, theirs: bytes) -> bool:
    """Equal but for the lines that name the export file: a new export of a conversation
    nobody touched is not a change."""

    def without_source(text: bytes) -> tuple[bytes, bytes]:
        head, _, messages = text.partition(b"\n## ")
        return SOURCE_LINE_RE.sub(b"", head), messages

    return without_source(ours) == without_source(theirs)


# ---------- writing ----------


def existing_by_key(listing: dict[str, dict[str, Any]], folder: str) -> dict[str, str]:
    """key -> path of the documents already imported (the first path wins). Only paths
    as ``document_path`` makes them: a copy kept in another folder is not ours to change."""
    found: dict[str, str] = {}
    for path in sorted(listing):
        match = KEY_RE.search(path)
        if match and OWN_PATH_RE.match(path.removeprefix(f"{folder}/")):
            found.setdefault(match.group(1), path)
    return found


def _batches(items: list[Conversation]) -> Iterator[tuple[str, list[Conversation]]]:
    for provider in PROVIDERS:
        batch = [c for c in items if c.provider == provider]
        if batch:
            yield provider, batch


def run_import(
    client: store_sync.StoreClient | None,
    space: str,
    items: list[Conversation],
    *,
    prefix: str = DEFAULT_PREFIX,
    dry_run: bool = False,
) -> Report:
    """Write what is new or changed. ``client`` None (dry run without the store) shows
    every conversation as new."""
    report = Report(found=len(items))
    for provider, batch in _batches(items):
        listing = (
            client.list_all(space, f"{prefix}/{provider}/")
            if client is not None
            else {}
        )
        known = existing_by_key(listing, f"{prefix}/{provider}")
        claimed: dict[str, str] = {}
        for conversation in sorted(
            batch, key=lambda c: (_stamp(c.created), conversation_key(c))
        ):
            if conversation.company:
                report.company += 1
                continue
            if not conversation.messages:
                report.empty += 1
                continue
            key = conversation_key(conversation)
            if conversation.ambiguous:
                report.failed.append(
                    f"conversations without an id look alike, key {key}"
                )
                continue
            if claimed.setdefault(key, conversation.id) != conversation.id:
                report.failed.append(f"two conversations share the key {key}")
                continue
            try:
                path = known.get(key) or document_path(conversation, prefix)
            except StoreError:
                report.failed.append(f"refused path for conversation key {key}")
                continue
            content = render(conversation)
            if len(content) > MAX_DOCUMENT_BYTES:
                report.too_large += 1
                continue
            current = listing.get(path)
            if current is not None and current["sha256"] == _sha(content):
                report.unchanged += 1
                continue
            try:
                if current is not None and client is not None:
                    theirs = client.get(space, path)
                    if same_text(content, theirs) or is_older(conversation, theirs):
                        report.unchanged += 1
                        continue
                if not dry_run and client is not None:
                    client.put(
                        space,
                        path,
                        content,
                        if_version=int(current["version"]) if current else 0,
                        media_type="text/markdown",
                    )
            except store_sync.SyncError as exc:
                report.failed.append(f"{path}: {exc}")
                continue
            (report.changed if current is not None else report.new).append(path)
    return report


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def print_report(report: Report, *, dry_run: bool, offline: bool = False) -> None:
    will = "would be " if dry_run else ""
    if offline:
        print("The store was not read: every conversation is shown as new.")
    print(f"Conversations found: {report.found}")
    print(f"New, {will}written: {len(report.new)}")
    print(f"Changed, {will}updated: {len(report.changed)}")
    print(f"Unchanged, left alone: {report.unchanged}")
    print(f"Skipped, names the company: {report.company}")
    print(f"Skipped, no text: {report.empty}")
    if report.too_large:
        print(f"Skipped, larger than 10 MiB: {report.too_large}")
    for label, paths in (("new", report.new), ("update", report.changed)):
        for path in paths:
            print(f"  {label}  {path}")
    for line in report.failed:
        print(f"  FAILED  {line}", file=sys.stderr)
    if report.failed:
        print(f"Failed: {len(report.failed)}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Import a ChatGPT or Claude.ai data export into the document store"
    )
    parser.add_argument(
        "export", type=Path, help="the export zip, its folder, or conversations.json"
    )
    parser.add_argument("--provider", choices=("auto", *PROVIDERS), default="auto")
    parser.add_argument("--space", default="knowledge-base")
    parser.add_argument("--prefix", default=DEFAULT_PREFIX)
    parser.add_argument(
        "--with-tools",
        action="store_true",
        help="also keep tool calls and tool output (left out by default)",
    )
    parser.add_argument(
        "--skip-pattern",
        help="also leave out conversations that match this regular expression",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print the plan, write nothing"
    )
    args = parser.parse_args(argv)
    prefix = args.prefix.strip("/")
    try:
        check_prefix(prefix)
        skip = (
            re.compile(args.skip_pattern, re.IGNORECASE) if args.skip_pattern else None
        )
        items = conversations(
            read_sources(args.export),
            provider=args.provider,
            with_tools=args.with_tools,
            skip=skip,
        )
    except (ImportError_, StoreError, re.error, OSError, zipfile.BadZipFile) as exc:
        message = exc.message if isinstance(exc, StoreError) else str(exc)
        print(f"chat_import: {message}", file=sys.stderr)
        return 1
    client: store_sync.StoreClient | None = None
    refused = False
    try:
        client = store_sync.connect()
    except store_sync.SyncError as exc:
        if not args.dry_run:
            print(f"chat_import: {exc}", file=sys.stderr)
            return 1
    try:
        report = run_import(
            client, args.space, items, prefix=prefix, dry_run=args.dry_run
        )
    except store_sync.SyncError as exc:
        print(f"chat_import: {exc}", file=sys.stderr)
        if not args.dry_run:
            return 1
        client, refused = None, True  # still show the plan, without the store
        report = run_import(None, args.space, items, prefix=prefix, dry_run=True)
    print_report(report, dry_run=args.dry_run, offline=client is None)
    if refused:
        return 1  # the plan is shown, but the store did not take the request
    return 3 if report.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
