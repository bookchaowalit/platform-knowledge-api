#!/usr/bin/env python3
"""Build and refresh the store's search index (SPEC-004), from the owner's machine.

    uv run python scripts/store_index.py run     [--space knowledge-base]   # what changed (default)
    uv run python scripts/store_index.py rebuild [--space knowledge-base]   # everything, from scratch
    uv run python scripts/store_index.py status  [--space knowledge-base]
    uv run python scripts/store_index.py search "คำถาม" [--limit 5]

The service chunks each document when it is written, so keyword search is always current.
``run`` adds what the service cannot do: it has the API chunk any document that is not
chunked yet (written before the index existed), then embeds every chunk that has no vector
from the current model, on this machine, and stores the vectors. It is safe to run again
and to interrupt: finished work is kept, and a chunk whose document changed meanwhile is
skipped and picked up by the next run. ``rebuild`` chunks every document again first, which
clears its vectors, then embeds them all. ``--no-embed`` stops after chunking.

The model is downloaded once (about 470 MB, see embedder.py) and runs on the GPU when
onnxruntime-gpu is installed, else on the CPU. Tokens are minted like store_sync.py's;
only counts are printed, never document text (``search`` prints its results).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Protocol

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import store_sync  # noqa: E402 - after scripts/ is on sys.path

INDEX = "/api/v1/store/index"
CHUNK_PAGE = 50
EMBED_PAGE = 64


class EmbedModel(Protocol):
    name: str

    def embed(self, texts: Any, *, kind: Any) -> list[list[float]]: ...


def status(
    client: store_sync.StoreClient, space: str, model: str | None
) -> dict[str, int]:
    params = {"space": space} | ({"model": model} if model else {})
    index: dict[str, int] = client._call("GET", INDEX, params)["index"]
    return index


def chunk_documents(
    client: store_sync.StoreClient, space: str, *, rebuild: bool
) -> int:
    """Have the API chunk documents page by page; returns how many it chunked."""
    done, after = 0, ""
    while True:
        page = client._call(
            "PUT",
            f"{INDEX}/documents",
            {
                "space": space,
                "after": after,
                "limit": CHUNK_PAGE,
                "rebuild": "1" if rebuild else "0",
            },
            write=True,
        )
        done += int(page["indexed"])
        if not page["next"]:
            return done
        after = str(page["next"])


def embed_pending(
    client: store_sync.StoreClient, space: str, model: EmbedModel
) -> tuple[int, int]:
    """Embed chunks until none is pending. Returns (stored, left): a chunk is left when its
    document changed between reading and storing; each chunk is tried once per run, and the
    next run embeds the new version."""
    stored = 0
    seen: set[tuple[str, int]] = set()
    while True:
        chunks = client._call(
            "GET",
            f"{INDEX}/pending",
            {"space": space, "model": model.name, "limit": EMBED_PAGE},
        )["chunks"]
        fresh = [c for c in chunks if (c["path"], c["seq"]) not in seen]
        if not fresh:
            # Nothing pending, or only chunks this run already tried: stop instead of looping.
            return stored, len(chunks)
        seen.update((c["path"], c["seq"]) for c in fresh)
        vectors = model.embed([str(c["text"]) for c in fresh], kind="passage")
        updated = client._call(
            "PUT",
            f"{INDEX}/embeddings",
            {"space": space},
            write=True,
            body={
                "model": model.name,
                "items": [
                    {
                        "path": c["path"],
                        "version": c["version"],
                        "seq": c["seq"],
                        "embedding": vector,
                    }
                    for c, vector in zip(fresh, vectors, strict=True)
                ],
            },
        )["updated"]
        stored += int(updated)


def search(
    client: store_sync.StoreClient,
    space: str,
    query: str,
    model: EmbedModel | None,
    limit: int,
) -> dict[str, Any]:
    body: dict[str, Any] = {"q": query, "limit": limit}
    if model is not None:
        body["model"] = model.name
        body["embedding"] = model.embed([query], kind="query")[0]
    return client._call("POST", "/api/v1/store/search", {"space": space}, body=body)


def load_model(*, download: bool) -> EmbedModel:
    from embedder import Embedder

    return Embedder(download=download)


def main(
    argv: list[str] | None = None,
    *,
    client: store_sync.StoreClient | None = None,
    model: EmbedModel | None = None,
) -> int:
    parser = argparse.ArgumentParser(description="Build the store's search index")
    parser.add_argument(
        "command",
        nargs="?",
        default="run",
        choices=["run", "rebuild", "status", "search"],
    )
    parser.add_argument("query", nargs="?", help="the question, for search")
    parser.add_argument("--space", default="knowledge-base")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument(
        "--no-embed", action="store_true", help="chunk only; keyword search still works"
    )
    args = parser.parse_args(argv)
    if (args.command == "search") != bool(args.query):
        parser.error("search needs a question; the other commands take none")
    try:
        client = client or store_sync.connect()
        if model is None and not args.no_embed:
            from embedder import EmbedderUnavailable

            try:
                # Only run and rebuild may download the model; status and search read it.
                model = load_model(download=args.command in {"run", "rebuild"})
            except EmbedderUnavailable as exc:
                if args.command in {"run", "rebuild"}:
                    print(f"cannot embed: {exc}", file=sys.stderr)
                    return 2
        name = model.name if model is not None else None
        if args.command == "search":
            found = search(client, args.space, args.query, model, args.limit)
            print(f"mode: {found['mode']}")
            for hit in found["results"]:
                print(f"{hit['score']:.2f}  {hit['path']}  ({hit['title']})")
                print(f"      {hit['passage']}")
            return 0
        if args.command in {"run", "rebuild"}:
            chunked = chunk_documents(
                client, args.space, rebuild=args.command == "rebuild"
            )
            print(f"chunked {chunked} documents")
            if model is not None:
                stored, left = embed_pending(client, args.space, model)
                print(f"embedded {stored} chunks with {model.name}; left {left}")
        index = status(client, args.space, name)
        print(
            f"{args.space}: {index['indexed_documents']}/{index['documents']} documents"
            f" chunked, {index['chunks']} chunks"
            + (f", {index['embedded_chunks']} embedded" if name else "")
        )
        complete = index["indexed_documents"] == index["documents"] and (
            name is None or index["embedded_chunks"] == index["chunks"]
        )
        return 0 if complete or args.command == "status" else 1
    except store_sync.SyncError as exc:
        print(f"store_index: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
