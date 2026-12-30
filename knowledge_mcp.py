"""MCP server for the knowledge catalog and document store, over its authenticated HTTP API.

The backend trusts only short-lived RS256 service JWTs from Solo Web (``aud=knowledge-api``, ``scope=knowledge:read``,
``tenant_id=owner``, an allowlisted owner ``sub``). Backend auth is not relaxed. This process mints that same token
for itself, as the BFF does, instead of holding a long-lived credential. Store writes
(``knowledge.store.put``/``.delete``) mint a separate ``scope=knowledge:write`` token::

    EMPIRE_KNOWLEDGE_API=https://...        env, else the owner-only ~/.config/empire-platform/client.env
    SOLO_WEB_PUBLIC_ORIGIN=https://...   the JWT issuer (Solo Web's public origin; not a secret)
    SOLO_WEB_SERVICE_KEY_FILE=...        signing key, default ~/.config/solo-web/service-private.pem (mode 600)
    SOLO_WEB_OWNER_SUBJECTS_FILE=...     default ~/.config/solo-web/owner-subjects.txt (mode 600); the first subject is used
    EMPIRE_TOKEN=...                     optional: use a ready service JWT instead of minting (never needs the key)

The key and subject are read from files on every mint, held only in memory, and never logged or returned. Tokens
live 60 seconds and are fixed to this service's audience and scope: no tool argument can change who, which
audience or which scope. Tools take no identity arguments, and unknown arguments are rejected before any HTTP call.

    knowledge-mcp                             stdio server (see .mcp.json)
"""

from __future__ import annotations

import contextvars
import hashlib
import inspect
import os
import re
import time
import unicodedata
import urllib.parse
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime  # noqa: F401 - used by the tool models
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
from mcp.server.elicitation import AcceptedElicitation, ElicitationResult
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.resolve import Elicit, Resolve
from mcp.server.request_state import RequestStateSecurity
from mcp.types import CallToolResult, InputRequiredResult
from mcp_types import Tool as MCPTool
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from document_store import StoreError, check_path

LOOPBACK = {"127.0.0.1", "::1", "localhost"}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ToolFailed(ToolError):
    """Reaches the MCP client as a tool error carrying only a fixed message mapped from the HTTP status."""


class ConfigError(RuntimeError):
    pass


# --- confirmation before a delete (platform-cellkit SPEC-003, vendored) ------------------------------
# A delete asks the person first (form elicitation). EMPIRE_MCP_CONFIRM: ask (default: a client
# without forms deletes as before), require (refuse such a client), off (never ask). The question
# names the space, path and version; the API refuses any other version (409), and a delete adds a
# tombstone version, so a replayed answer can never delete twice.


class Confirm(BaseModel):
    """The elicitation form: one box the person ticks. Strict: "true" or 1 is not a tick."""

    model_config = ConfigDict(strict=True)

    confirm: bool = Field(
        description="Tick to go ahead. Leave it unticked, decline or cancel to stop."
    )


ConfirmMode = Literal["ask", "require", "off"]


def confirm_mode(environ: Any = None) -> ConfirmMode:
    environ = os.environ if environ is None else environ
    value = (environ.get("EMPIRE_MCP_CONFIRM") or "").strip().lower()
    if value in ("", "ask"):
        return "ask"
    if value == "off":
        return "off"
    return "require"  # "require" and every unknown value: fail closed


# Escaped in a question: controls, format (bidi), separators, private use and unassigned.
HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Co", "Cn", "Zl", "Zp", "Zs"})
# Right-to-left letters would let a bidi renderer reorder the path's segments around "/".
RTL_CLASSES = frozenset({"R", "AL"})


# Unicode Default_Ignorable_Code_Point (DerivedCoreProperties): renderers may draw nothing.
DEFAULT_IGNORABLE = (
    (0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160),
    (0x17B4, 0x17B5), (0x180B, 0x180F), (0x200B, 0x200F), (0x202A, 0x202E),
    (0x2060, 0x206F), (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)  # fmt: skip


def _is_ignorable(code: int) -> bool:
    return any(low <= code <= high for low, high in DEFAULT_IGNORABLE)


def _shown_char(c: str) -> str:
    if c in ('"', "\\"):
        return "\\" + c  # a quote cannot close the value early
    code = ord(c)
    if c != " " and (
        unicodedata.category(c) in HIDDEN_CATEGORIES
        or unicodedata.bidirectional(c) in RTL_CLASSES
        or _is_ignorable(code)
    ):
        # Fixed width: \\uXXXX in the BMP, \\UXXXXXXXX beyond it, so one escape never reads
        # like a shorter one followed by a hex digit.
        return f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}"
    return c


def shown(text: str) -> str:
    """Quote a caller-chosen value for a question so it cannot fake another line, close its quotes
    early or reorder what the person reads. Never cut: the value is the target (paths are capped
    at 500 characters by the argument model)."""
    return '"' + "".join(_shown_char(c) for c in text) + '"'


def can_ask(context: Any) -> bool:
    """True when the client declared form elicitation (an empty elicitation object means form)."""
    if context is None:
        return False
    try:
        capabilities = context.client_capabilities
    except (AssertionError, AttributeError, LookupError, ValueError):
        return False  # no request context (a direct call_tool, as in tests)
    elicitation = getattr(capabilities, "elicitation", None)
    if elicitation is None:
        return False
    return elicitation.form is not None or elicitation.url is None


def is_continuation(context: Any) -> bool:
    """A 2026-07-28 round answering an earlier question (requestState or a response present)."""
    return getattr(context, "request_state", None) is not None or bool(
        getattr(context, "input_responses", None)
    )


# The sealed requestState token that arrived with this round, as a digest (set by the codec).
sealed_state: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "knowledge_sealed_state", default=None
)


class OneTimeConfirmations:
    """Each form's answer can be used once (platform-cellkit SPEC-003). In the 2026-07-28 era the
    answer rides back in a client-echoed ``requestState``; the SDK seals every outgoing state with
    a fresh random nonce, so each form has its own sealed token. The first confirmed round with a
    token uses it up before the API is called; echoing that token again (for example after a 503)
    is refused, and a new form brings a new token, so an old answer never stands in for it.

    Wall-clock time like the SDK's own expiry check, kept past the state's TTL plus skew, and at
    most ``limit`` tokens at once: when full, a new confirmation waits rather than evicting one."""

    def __init__(
        self,
        ttl: float = 600.0 + 120.0,
        clock: Callable[[], float] = time.time,
        limit: int = 4096,
    ) -> None:
        self.ttl, self.clock, self.limit = ttl, clock, limit
        self._used: dict[str, float] = {}  # insertion order = expiry order

    def use(self, token: str) -> Literal["ok", "used", "busy"]:
        now = self.clock()
        while self._used:
            oldest, until = next(iter(self._used.items()))
            if until > now:
                break
            del self._used[oldest]
        if token in self._used:
            return "used"
        if len(self._used) >= self.limit:
            return "busy"
        self._used[token] = now + self.ttl
        return "ok"


class RecordingCodec:
    """Wraps any request-state codec to record which sealed token each round brought."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def seal(self, payload: bytes) -> str:
        return str(self._inner.seal(payload))

    def unseal(self, token: str) -> bytes:
        payload = bytes(
            self._inner.unseal(token)
        )  # raises on a forged or foreign token
        sealed_state.set(hashlib.sha256(token.encode("utf-8")).hexdigest())
        return payload


@dataclass
class CallState:
    """One tool call, shared by call_tool, the resolver and the tool body (a mutable object)."""

    arguments: dict[str, Any]
    continuation: bool = False
    confirmed: bool = False


call_state: contextvars.ContextVar[CallState | None] = contextvars.ContextVar(
    "knowledge_call_state", default=None
)


# --- configuration (vendored from solo-cell-kit cellkit/mcp.py; do not import across repos) -----------


def client_file(environ: Any) -> dict[str, str]:
    override = (environ.get("EMPIRE_CLIENT_CONFIG") or "").strip()
    path = (
        Path(override).expanduser()
        if override
        else Path.home() / ".config" / "empire-platform" / "client.env"
    )
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        return {}
    if mode & 0o077:
        raise ConfigError(
            f"refusing client config {path}: group/world accessible; run chmod 600"
        )
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip().strip("'\"")
    return values


def api_url(key: str, environ: Any = None) -> str:
    """The API base URL from ``key`` (env, else client.env): https only, http only on loopback."""
    environ = os.environ if environ is None else environ
    value = (environ.get(key) or "").strip() or client_file(environ).get(key, "")
    if not value:
        raise ConfigError(f"the API is not configured: set {key} (env or client.env)")
    parts = urllib.parse.urlsplit(value)
    host = (parts.hostname or "").lower()
    if (
        parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or "?" in value
        or "#" in value
    ):
        raise ConfigError(f"{key} must not carry credentials, a query or a fragment")
    if not (parts.scheme == "https" and host) and not (
        parts.scheme == "http" and host in LOOPBACK
    ):
        raise ConfigError(
            f"{key} must be https (http only for 127.0.0.1, ::1 or localhost)"
        )
    return value


def clean_token(value: str) -> str:
    """The token without surrounding whitespace; any inner whitespace or control character is refused."""
    token = value.strip()
    if not token or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in token):
        raise ConfigError(
            "the token has an unexpected format"
        ) from None  # never echo it
    return token


AUTOMATION = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
FORBIDDEN_ARGUMENTS = frozenset(
    {
        "actor",
        "actor_id",
        "workspace",
        "workspace_id",
        "tenant",
        "tenant_id",
        "delegation",
        "token",
        "authorization",
        "owner_id",
    }
)
IDEMPOTENCY_KEY = r"^[A-Za-z0-9._:-]{8,128}$"


def read_owner_file(path: Path, what: str) -> str:
    if path.stat().st_mode & 0o077:
        raise ConfigError(
            f"{what} file {path} must be readable by its owner only (chmod 600)"
        )
    return path.read_text(encoding="utf-8").strip()


# --- the server -----------------------------------------------------------------------------------


class StrictMCPServer(MCPServer):
    """MCPServer that validates arguments against a strict model before any tool runs."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        # Whatever request-state policy is used (the default process-local key, or keys passed
        # in), its codec is wrapped so one-time confirmations know each round's sealed token.
        security = (
            kwargs.get("request_state_security") or RequestStateSecurity.ephemeral()
        )
        security.codec = RecordingCodec(security.codec)
        kwargs["request_state_security"] = security
        super().__init__(*args, **kwargs)
        self.argument_models: dict[str, type[Strict]] = {}
        self.confirm: set[str] = set()  # tools that ask the person first
        self.confirmations = OneTimeConfirmations()

    async def list_tools(self) -> list[MCPTool]:
        tools = await super().list_tools()
        for tool in tools:
            model = self.argument_models.get(tool.name)
            if model is not None:
                tool.input_schema = {
                    **model.model_json_schema(),
                    "additionalProperties": False,
                }
        return tools

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Any = None
    ) -> CallToolResult | InputRequiredResult:
        model = self.argument_models.get(name)
        if model is None:
            raise ToolFailed("unknown_tool")
        try:
            model.model_validate(arguments or {})
            valid = True
        except ValidationError:
            valid = False  # raised below, outside the handler: no cause or context keeps the rejected input
        if not valid:
            raise ToolFailed(
                "invalid_arguments"
            ) from None  # never names the argument or echoes its value
        state = CallState(dict(arguments or {}), continuation=is_continuation(context))
        reset = call_state.set(state)
        try:
            return await super().call_tool(name, arguments, context)
        except ToolFailed:
            raise
        except Exception as exc:
            if name not in self.confirm or state.confirmed:
                raise  # after a yes the API may have acted: never report it as cancelled
            # Before the yes nothing was sent. A refusal from the resolver (the SDK may wrap it)
            # keeps its word; an invalid reply or a broken channel is a "no".
            cause: BaseException | None = exc
            while cause is not None and not isinstance(cause, ToolFailed):
                cause = cause.__cause__ or cause.__context__
            raise (cause or ToolFailed("cancelled: not confirmed")) from None
        finally:
            call_state.reset(reset)


REASONS = {
    400: "invalid",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "invalid",
    409: "conflict",
    410: "not_found",
    413: "invalid",
    422: "invalid",
    429: "rate_limited",
}


def failure(status: int) -> str:
    """A fixed message from the status alone: upstream text and detail fields are never included."""
    return f"{status}: {'upstream_error' if status >= 500 else REASONS.get(status, 'error')}"


class Toolbox:
    """Registers tools on a strict server. Every tool is one HTTP call with the caller's own bearer."""

    def __init__(
        self,
        name: str,
        instructions: str,
        client: httpx.Client,
        token: Callable[[], str],
        *,
        read_only: bool = False,
        empire_headers: bool = False,
        server: StrictMCPServer | None = None,
        write_token: Callable[[], str] | None = None,
    ) -> None:
        self.server = server or StrictMCPServer(name, instructions=instructions)
        # Write tools mint their own token (another scope); without one they reuse ``token``.
        self.write_token = write_token or token
        self.client, self.token, self.read_only, self.empire_headers = (
            client,
            token,
            read_only,
            empire_headers,
        )

    def call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: Any = None,
        idempotency_key: str | None = None,
        write: bool = False,
    ) -> Any:
        try:
            bearer = clean_token((self.write_token if write else self.token)())
        except ConfigError:
            raise ToolFailed(
                "401: unauthorized"
            ) from None  # no token, or one with an unexpected format
        headers = {"Authorization": f"Bearer {bearer}"}
        if self.empire_headers:
            headers |= {
                "X-Empire-Channel": "mcp",
                "X-Correlation-Id": f"mcp-{uuid.uuid4().hex}",
            }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        try:
            response = self.client.request(
                method, path, headers=headers, params=params, json=body
            )
        except httpx.HTTPError:
            raise ToolFailed(
                "503: unavailable"
            ) from None  # never echo the transport error
        if response.status_code >= 400:
            raise ToolFailed(failure(response.status_code))
        return response.json() if response.content else {"ok": True}

    def tool(
        self,
        name: str,
        model: type[Strict],
        description: str,
        *,
        write: bool = False,
        confirm: Callable[[Any], str] | None = None,
    ) -> Callable[[Callable[[Any], Any]], Callable[[Any], Any]]:
        def register(handler: Callable[[Any], Any]) -> Callable[[Any], Any]:
            banned = FORBIDDEN_ARGUMENTS & set(model.model_fields)
            if banned:
                raise ValueError(
                    f"{name}: identity arguments are not allowed: {sorted(banned)}"
                )
            if write and self.read_only:
                return handler

            def function(**kwargs: Any) -> Any:
                if confirm is not None:
                    outcome = kwargs.pop("confirmation", None)
                    if not (
                        isinstance(outcome, AcceptedElicitation)
                        and isinstance(outcome.data, Confirm)
                        and outcome.data.confirm is True
                    ):
                        raise ToolFailed("cancelled: not confirmed")
                    state = call_state.get()
                    if state is not None:
                        # A yes that came back in requestState is used once, before the API
                        # is called, so an echoed answer never acts twice.
                        if state.continuation:
                            token = sealed_state.get()
                            used = (
                                self.server.confirmations.use(token)
                                if token
                                else "used"
                            )
                            if used == "busy":
                                raise ToolFailed(
                                    "cancelled: too many confirmations, ask again"
                                )
                            if used != "ok":
                                raise ToolFailed("cancelled: confirmation already used")
                        state.confirmed = True
                return handler(model.model_validate(kwargs))

            params = [
                inspect.Parameter(
                    field,
                    inspect.Parameter.KEYWORD_ONLY,
                    default=inspect.Parameter.empty
                    if info.is_required()
                    else info.default,
                    annotation=info.annotation,
                )
                for field, info in model.model_fields.items()
            ]
            if confirm is not None:
                if "confirmation" in model.model_fields:
                    raise ValueError(
                        f"{name}: an argument named 'confirmation' clashes"
                    )
                params.append(
                    inspect.Parameter(
                        "confirmation",
                        inspect.Parameter.KEYWORD_ONLY,
                        annotation=Annotated[
                            ElicitationResult[Confirm],
                            Resolve(confirmation_resolver(model, confirm)),
                        ],
                    )
                )
                self.server.confirm.add(name)
            function.__signature__ = inspect.Signature(params)  # type: ignore[attr-defined]  # a plain function declares no __signature__; inspect (and so MCPServer.tool) reads it for the tool schema
            function.__annotations__ = {p.name: p.annotation for p in params}
            function.__name__ = name.replace(".", "_")
            self.server.argument_models[name] = model
            self.server.tool(name=name, description=description)(function)
            return handler

        return register


def confirmation_resolver(
    model: type[Strict], question: Callable[[Any], str]
) -> Callable[..., Any]:
    """The SDK resolver: ask with a form (both protocol eras), or decide without asking."""

    async def resolve_confirmation(ctx: Context) -> Any:
        state = call_state.get()
        if state is None:  # pragma: no cover - call_tool always sets it
            raise ToolFailed("cancelled: not confirmed")
        mode = confirm_mode()
        if mode == "off":
            return Confirm(confirm=True)
        args = model.model_validate(state.arguments)
        target = getattr(args, "path", None)
        if isinstance(target, str):
            try:
                check_path(
                    target
                )  # the store's own rule: never ask about a path it refuses
            except StoreError:
                raise ToolFailed("invalid_arguments") from None
        if not state.continuation and not can_ask(ctx):
            if mode == "require":
                raise ToolFailed("cancelled: confirmation unavailable")
            return Confirm(
                confirm=True
            )  # ask: a client without forms deletes as before
        return Elicit(question(args), Confirm)

    return resolve_confirmation


def query(
    args: BaseModel, rename: dict[str, str] | None = None, drop: tuple[str, ...] = ()
) -> dict[str, Any]:
    """The set arguments as query parameters (``rename`` maps argument names to the API's names)."""
    values = args.model_dump(mode="json", exclude_none=True, exclude=set(drop))
    return {(rename or {}).get(key, key): value for key, value in values.items()}


def found(answer: Any) -> Any:
    """The matching documents without the counts of the whole catalog, which are the same in every
    answer and about 9 kB of it (measured 2026-12-28): a model reads all of it each time."""
    if not isinstance(answer, dict) or not isinstance(answer.get("documents"), list):
        return answer
    summary, catalog = answer.get("summary") or {}, answer.get("catalog") or {}
    out = {
        "matched": summary.get("documents_matched", len(answer["documents"])),
        "searched": summary.get("documents_total"),
        "catalog_modified_at": catalog.get("modified_at"),
        "documents": answer["documents"],
    }
    if not out["matched"]:
        out["hint"] = (
            "This search looks at names, types and tags, not at the text. Try one or two keywords "
            "in the other language, or knowledge.store.list with a prefix such as decisions/."
        )
    return out


def new_key() -> str:
    return f"mcp-{uuid.uuid4().hex}"


class Id(Strict):
    id: int = Field(gt=0)


class Search(Strict):
    q: str | None = Field(default=None, max_length=120)
    root_area: str | None = Field(default=None, max_length=80)
    document_type: str | None = Field(default=None, max_length=80)
    status: str | None = Field(default=None, max_length=100)
    tag: str | None = Field(default=None, max_length=60)
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=5000)
    overview: bool = Field(
        default=False,
        description="Also the counts of the whole catalog by area, type, status and tag.",
    )


class DocumentRef(Strict):
    path: str = Field(min_length=1, max_length=500)


SPACE_FIELD = Field(default="knowledge-base", pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")


class StoreList(Strict):
    space: str = SPACE_FIELD
    prefix: str = Field(default="", max_length=500)
    limit: int = Field(default=100, ge=1, le=1000)
    offset: int = Field(default=0, ge=0)


class StoreSearch(Strict):
    space: str = SPACE_FIELD
    q: str = Field(min_length=1, max_length=500)
    prefix: str = Field(default="", max_length=500)
    limit: int = Field(default=8, ge=1, le=50)


# A local embedding function: the question -> (model name, vector), or None when the model
# is not on this machine (the search is then by keywords only).
EmbedQuery = Callable[[str], "tuple[str, list[float]] | None"]


def local_embedder() -> EmbedQuery:
    """Embed questions with the local model (SPEC-004), loaded on the first search. Nothing
    is downloaded here; without the model or the embed extra every search is keyword-only."""
    state: dict[str, Any] = {}

    def embed(text: str) -> tuple[str, list[float]] | None:
        if "embedder" not in state:
            try:
                from embedder import Embedder

                state["embedder"] = Embedder(threads=4)
            except Exception:  # noqa: BLE001 - not installed or not downloaded: keyword-only, and no error text
                state["embedder"] = None
        model = state["embedder"]
        if model is None:
            return None
        try:
            return str(model.name), [float(v) for v in model.query(text)]
        except Exception:  # noqa: BLE001 - a failed embedding falls back to keywords; the text is never echoed
            return None

    return embed


class StoreRef(Strict):
    space: str = SPACE_FIELD
    path: str = Field(min_length=1, max_length=500)


class StoreGet(StoreRef):
    version: int | None = Field(default=None, ge=1)


class StoreDelete(StoreRef):
    # Required: an agent can only delete the exact version it has read.
    if_version: int = Field(ge=1)


class StorePut(StoreRef):
    content: str | None = Field(default=None, max_length=10 * 1024 * 1024)
    content_base64: str | None = Field(default=None, max_length=14 * 1024 * 1024)
    media_type: str | None = Field(default=None, max_length=100)
    # Publishing (visibility=public) is an owner decision, not an agent tool argument.
    visibility: Literal["private"] | None = None
    if_version: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def one_body(self) -> StorePut:
        if (self.content is None) == (self.content_base64 is None):
            raise ValueError("send exactly one of content or content_base64")
        return self


def build_server(
    client: httpx.Client,
    token: Callable[[], str],
    *,
    read_only: bool = True,
    server: StrictMCPServer | None = None,
    write_token: Callable[[], str] | None = None,
    embed: EmbedQuery | None = None,
    deletes: bool = True,
) -> Toolbox:
    """``deletes=False`` leaves ``knowledge.store.delete`` out while ``put`` stays: a client that
    may save but never delete, for example ChatGPT through a Secure MCP Tunnel."""
    box = Toolbox(
        "knowledge",
        "Solo Empire knowledge: the hosted document store (knowledge.store.*), which holds "
        "the documents themselves, and catalog metadata search. To find what a document "
        "says, ask knowledge.store.search a question in Thai or English, then read the "
        "document with knowledge.store.get. Store writes keep "
        "every version; pass if_version from a read to avoid overwriting newer edits.",
        client,
        token,
        read_only=read_only,
        server=server,
        write_token=write_token,
    )

    @box.tool(
        "knowledge.search",
        Search,
        "Search the document catalog metadata: q is one or two keywords found in a name, path, "
        "description or tag (not in the text); area, type, status and tag narrow it. "
        "To search inside the documents use knowledge.store.search.",
    )
    def search(a: Search) -> Any:
        answer = box.call(
            "GET", "/api/v1/knowledge", params=query(a, drop=("overview",))
        )
        return answer if a.overview else found(answer)

    @box.tool(
        "knowledge.document.get",
        DocumentRef,
        "One document's metadata and its parent, related and child documents.",
    )
    def document_get(a: DocumentRef) -> Any:
        return box.call("GET", "/api/v1/knowledge/document", params=query(a))

    @box.tool(
        "knowledge.store.search",
        StoreSearch,
        "Find stored documents by meaning and keywords: ask a question or give words, in "
        "Thai or English. Returns the best documents with path, title, the matching "
        "passage and a score from 0 to 1; mode is 'hybrid' when meaning was used, "
        "'keyword' when only words were. Read a result with knowledge.store.get.",
    )
    def store_search(a: StoreSearch) -> Any:
        body: dict[str, Any] = {"q": a.q, "limit": a.limit}
        if a.prefix:
            body["prefix"] = a.prefix
        vector = embed(a.q) if embed is not None else None
        if vector is not None:
            body["model"], body["embedding"] = vector
        return box.call(
            "POST", "/api/v1/store/search", params={"space": a.space}, body=body
        )

    @box.tool(
        "knowledge.store.list",
        StoreList,
        "List stored documents (metadata only) in a space, by path prefix.",
    )
    def store_list(a: StoreList) -> Any:
        return box.call("GET", "/api/v1/store/documents", params=query(a))

    @box.tool(
        "knowledge.store.get",
        StoreGet,
        "Read one stored document's content (UTF-8 text or base64), optionally an old version.",
    )
    def store_get(a: StoreGet) -> Any:
        return box.call("GET", "/api/v1/store/document", params=query(a))

    @box.tool(
        "knowledge.store.history",
        StoreRef,
        "Every version of one stored document, including deletes.",
    )
    def store_history(a: StoreRef) -> Any:
        return box.call("GET", "/api/v1/store/history", params=query(a))

    @box.tool(
        "knowledge.store.put",
        StorePut,
        "Create or replace a stored document; if_version 0 creates only, N updates only "
        "version N. The previous version is kept.",
        write=True,
    )
    def store_put(a: StorePut) -> Any:
        return box.call(
            "PUT",
            "/api/v1/store/document",
            params={"space": a.space, "path": a.path},
            body=a.model_dump(
                mode="json", exclude_none=True, exclude={"space", "path"}
            ),
            write=True,
        )

    if not deletes:
        return box

    @box.tool(
        "knowledge.store.delete",
        StoreDelete,
        "Delete a stored document; its history is kept and it can be written again. "
        "Asks the person first when the client supports forms.",
        write=True,
        confirm=lambda a: (
            f"Delete {shown(a.space + '/' + a.path)} at version {a.if_version}? "
            "Its history is kept and it can be written again."
        ),
    )
    def store_delete(a: StoreDelete) -> Any:
        return box.call("DELETE", "/api/v1/store/document", params=query(a), write=True)

    return box


AUDIENCE = "knowledge-api"
SCOPE = "knowledge:read"
WRITE_SCOPE = "knowledge:write"
URL_KEY = "EMPIRE_KNOWLEDGE_API"
TOKEN_LIFETIME = 60
SUBJECT = re.compile(r"^[^\s\x00-\x1f\x7f]{1,512}$")
HOME_CONFIG = Path.home() / ".config" / "solo-web"


def issuer(environ: Any) -> str:
    value = (environ.get("SOLO_WEB_PUBLIC_ORIGIN") or "").strip()
    parts = urllib.parse.urlsplit(value)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path
        or parts.query
        or parts.fragment
        or value != f"https://{parts.netloc}"
    ):
        raise ConfigError(
            "SOLO_WEB_PUBLIC_ORIGIN must be Solo Web's https origin (no path, query or credentials)"
        )
    return value


def mint(environ: Any = None, now: float | None = None, *, scope: str = SCOPE) -> str:
    """A fresh service JWT for this service only, signed with Solo Web's service key."""
    import jwt  # PyJWT with cryptography, the same library the backends verify with

    if scope not in {SCOPE, WRITE_SCOPE}:
        raise ConfigError("unknown knowledge scope")
    environ = os.environ if environ is None else environ
    # A ready token stands in for one scope only: EMPIRE_TOKEN for reads, EMPIRE_WRITE_TOKEN
    # for writes, so a read token is never sent where a write token was asked for.
    override = "EMPIRE_WRITE_TOKEN" if scope == WRITE_SCOPE else "EMPIRE_TOKEN"
    if environ.get(override):
        return clean_token(environ[override])
    origin = issuer(environ)
    key_path = Path(
        environ.get("SOLO_WEB_SERVICE_KEY_FILE") or HOME_CONFIG / "service-private.pem"
    ).expanduser()
    subjects_path = Path(
        environ.get("SOLO_WEB_OWNER_SUBJECTS_FILE")
        or HOME_CONFIG / "owner-subjects.txt"
    ).expanduser()
    try:
        key = read_owner_file(key_path, "service key")
        lines = [
            line.strip()
            for line in read_owner_file(subjects_path, "owner subjects").splitlines()
            if line.strip()
        ]
    except OSError:
        raise ConfigError(
            "the Solo Web service key or owner subjects file cannot be read"
        ) from None
    if not lines or not SUBJECT.fullmatch(lines[0]):
        raise ConfigError("the owner subjects file has no usable subject")
    issued = int(time.time() if now is None else now)
    claims = {
        "iss": origin,
        "aud": AUDIENCE,
        "sub": lines[0],
        "tenant_id": "owner",
        "scope": scope,
        "iat": issued,
        "nbf": issued,
        "exp": issued + TOKEN_LIFETIME,
        "jti": str(uuid.uuid4()),
    }
    try:
        return jwt.encode(claims, key, algorithm="RS256", headers={"typ": "JWT"})
    except Exception:  # noqa: BLE001 - a bad key must not surface its text
        raise ConfigError(
            "the Solo Web service key is not a usable RSA private key"
        ) from None


def main() -> None:
    try:
        url = api_url(URL_KEY)
        mint()  # fail at start-up, not on the first call
    except ConfigError as exc:
        raise SystemExit(str(exc)) from None
    client = httpx.Client(base_url=url, timeout=30, follow_redirects=False)
    # Store writes are opt-in per MCP registration (KNOWLEDGE_MCP_WRITE=1); default read-only.
    writable = os.environ.get("KNOWLEDGE_MCP_WRITE", "").strip() == "1"
    build_server(
        client,
        mint,
        read_only=not writable,
        write_token=(lambda: mint(scope=WRITE_SCOPE)) if writable else None,
        embed=local_embedder(),
        # KNOWLEDGE_MCP_DELETE=0 keeps put but leaves the delete tool out.
        deletes=os.environ.get("KNOWLEDGE_MCP_DELETE", "").strip() != "0",
    ).server.run("stdio")


if __name__ == "__main__":
    main()
