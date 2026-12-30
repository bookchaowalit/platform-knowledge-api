"""Local text embeddings for store search (SPEC-004): a small multilingual model on ONNX.

Runs where the caller runs (the MCP server and the indexer on the owner's machine), never in
the API image. The model is ``intfloat/multilingual-e5-small`` (MIT licence, 100 languages
including Thai, 384 dimensions, about 470 MB), pinned to one revision of its ONNX export.
It needs the ``embed`` extra (onnxruntime, tokenizers, huggingface_hub, numpy).

``Embedder()`` only reads files already downloaded; ``Embedder(download=True)`` (the
indexer) fetches them once into the Hugging Face cache. No text leaves the machine.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from typing import Any, Literal

# repo -> (pinned revision, query prefix, passage prefix). E5 models are trained with these
# prefixes; another model family needs its own entry.
MODELS: dict[str, tuple[str, str, str]] = {
    "intfloat/multilingual-e5-small": (
        "614241f622f53c4eeff9890bdc4f31cfecc418b3",
        "query: ",
        "passage: ",
    ),
}
DEFAULT_MODEL = "intfloat/multilingual-e5-small"
MODEL_ENV = "KNOWLEDGE_EMBED_MODEL"
FILES = ("onnx/model.onnx", "onnx/tokenizer.json")
PAD = "<pad>"
MAX_LENGTH = 512
BATCH = 32


class EmbedderUnavailable(RuntimeError):
    """The embed extra is not installed, or the model files are not on this machine."""


class Embedder:
    def __init__(
        self,
        repo: str | None = None,
        *,
        download: bool = False,
        threads: int | None = None,
    ) -> None:
        repo = repo or os.environ.get(MODEL_ENV, "").strip() or DEFAULT_MODEL
        if repo not in MODELS:
            raise EmbedderUnavailable(
                f"unknown embedding model: choose one of {sorted(MODELS)}"
            )
        revision, self.query_prefix, self.passage_prefix = MODELS[repo]
        # The name stored with each vector: a new revision means new vectors.
        self.name = f"{repo}@{revision[:12]}"
        try:
            import numpy
            import onnxruntime
            from huggingface_hub import snapshot_download
            from tokenizers import Tokenizer
        except ImportError:
            raise EmbedderUnavailable(
                "embedding needs the embed extra: uv sync --frozen --all-extras"
            ) from None
        try:
            folder = snapshot_download(
                repo,
                revision=revision,
                allow_patterns=list(FILES),
                local_files_only=not download,
            )
        except Exception:  # noqa: BLE001 - offline, not downloaded yet, or the hub refused
            raise EmbedderUnavailable(
                "the embedding model is not on this machine: run scripts/store_index.py once"
            ) from None
        self._numpy = numpy
        splitter = Tokenizer.from_file(os.path.join(folder, FILES[1]))
        splitter.enable_truncation(max_length=MAX_LENGTH)
        splitter.enable_padding(pad_id=splitter.token_to_id(PAD), pad_token=PAD)
        self._splitter = splitter
        options = onnxruntime.SessionOptions()
        if threads:
            options.intra_op_num_threads = threads
        available = onnxruntime.get_available_providers()
        providers = [
            name
            for name in ("CUDAExecutionProvider", "CPUExecutionProvider")
            if name in available
        ]
        self._session = onnxruntime.InferenceSession(
            os.path.join(folder, FILES[0]), sess_options=options, providers=providers
        )
        self.device = self._session.get_providers()[0].removesuffix("ExecutionProvider")
        self._inputs = {item.name for item in self._session.get_inputs()}

    def embed(
        self, texts: Sequence[str], *, kind: Literal["query", "passage"]
    ) -> list[list[float]]:
        """One unit-length vector per text (mean of the model's output vectors)."""
        numpy = self._numpy
        prefix = self.query_prefix if kind == "query" else self.passage_prefix
        vectors: list[list[float]] = []
        for start in range(0, len(texts), BATCH):
            encoded = self._splitter.encode_batch(
                [prefix + text for text in texts[start : start + BATCH]]
            )
            ids = numpy.array([item.ids for item in encoded], dtype=numpy.int64)
            mask = numpy.array(
                [item.attention_mask for item in encoded], dtype=numpy.int64
            )
            feed: dict[str, Any] = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in self._inputs:
                feed["token_type_ids"] = numpy.zeros_like(ids)
            hidden = self._session.run(None, feed)[0]
            weights = mask[:, :, None].astype(hidden.dtype)
            pooled = (hidden * weights).sum(axis=1) / weights.sum(axis=1)
            pooled /= numpy.linalg.norm(pooled, axis=1, keepdims=True)
            vectors.extend(pooled.astype(float).tolist())
        return vectors

    def query(self, text: str) -> list[float]:
        return self.embed([text], kind="query")[0]
