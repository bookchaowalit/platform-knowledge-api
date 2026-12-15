"""SPEC-004 with the real embedding model: questions find the right made-up note by meaning.

Runs only where the model is already on the machine (the owner's WSL after the first
``scripts/store_index.py`` run); CI has no model and skips it. Nothing is downloaded here.
"""

from __future__ import annotations

import pytest
from search_fixtures import DOCS, SPACE

import embedder
from document_store import ChunkEmbedding, MemoryStore


@pytest.fixture(scope="module")
def model() -> embedder.Embedder:
    try:
        return embedder.Embedder(threads=4)
    except embedder.EmbedderUnavailable as exc:
        pytest.skip(f"no local embedding model: {exc}")


@pytest.fixture(scope="module")
def store(model: embedder.Embedder) -> MemoryStore:
    store = MemoryStore(spaces=(SPACE,))
    for path, text in DOCS.items():
        store.put(SPACE, path, text.encode("utf-8"))
    pending = store.index_pending(SPACE, model.name, limit=100)
    vectors = model.embed([chunk.text for chunk in pending], kind="passage")
    stored = store.index_embed(
        SPACE,
        model.name,
        [
            ChunkEmbedding(c.path, c.version, c.seq, tuple(v))
            for c, v in zip(pending, vectors, strict=True)
        ],
    )
    assert stored == len(DOCS)
    return store


def test_vectors_are_unit_length_and_one_size(model: embedder.Embedder) -> None:
    first, second = model.embed(["สวัสดี", "a much longer sentence " * 40], kind="query")
    assert len(first) == len(second) == 384
    assert abs(sum(x * x for x in first) - 1) < 1e-3
    assert model.name.startswith("intfloat/multilingual-e5-small@")


@pytest.mark.parametrize(
    ("question", "path"),
    [
        # Thai questions about Thai notes, worded differently from the note.
        ("ถ้าฐานข้อมูลพัง เรามีสำเนาเก็บไว้ที่ไหนบ้าง", "ops/backup.md"),
        ("ค่าบริการรายเดือนเท่าไหร่", "finance/pricing.md"),
        ("ควรเข้านอนกี่โมง", "health/sleep.md"),
        ("ไปเชียงใหม่จะพักแถวไหนดี", "travel/chiangmai.md"),
        # Across languages: no word of the question is in the note.
        ("How much does the starter plan cost per month?", "finance/pricing.md"),
        ("ถ้าระบบล่มทั้งหมดจะกู้กลับมาอย่างไร", "en/disaster-recovery.md"),
        ("When do I stop drinking coffee?", "health/sleep.md"),
    ],
)
def test_a_question_finds_the_note_that_answers_it(
    model: embedder.Embedder, store: MemoryStore, question: str, path: str
) -> None:
    result = store.search(
        SPACE, question, embedding=model.query(question), model=model.name, limit=3
    )
    assert result.mode == "hybrid"
    assert result.hits[0].path == path, [(h.path, h.score) for h in result.hits]
    assert "meaning" in result.hits[0].matched


def test_an_unknown_model_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(embedder.EmbedderUnavailable, match="unknown embedding model"):
        embedder.Embedder("someone/other-model")
    monkeypatch.setenv(embedder.MODEL_ENV, "someone/from-env")
    with pytest.raises(embedder.EmbedderUnavailable, match="unknown embedding model"):
        embedder.Embedder()
