"""SPEC-004 search contract: the same scenarios against the in-memory store and Postgres."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from search_fixtures import DOCS, SPACE, TOY_MODEL, toy_vector

import search_index as si
from document_store import (
    ChunkEmbedding,
    MemoryStore,
    PostgresStore,
    Store,
    StoreError,
)


@pytest.fixture(params=["memory", "postgres"])
def store(request: pytest.FixtureRequest) -> Iterator[Store]:
    if request.param == "memory":
        yield MemoryStore(spaces=(SPACE,))
        return
    url = request.getfixturevalue("database_url")
    pg = PostgresStore(url, spaces=(SPACE,), schema=f"t_{uuid.uuid4().hex[:12]}")
    pg.migrate()
    try:
        yield pg
    finally:
        pg.drop_schema()
        pg.close()


def write(store: Store, docs: dict[str, str] | None = None) -> None:
    for path, text in (DOCS if docs is None else docs).items():
        store.put(SPACE, path, text.encode("utf-8"))


def embed_all(store: Store, model: str = TOY_MODEL) -> int:
    """What scripts/store_index.py does, with the toy embedding."""
    stored = 0
    while pending := store.index_pending(SPACE, model, limit=4):
        stored += store.index_embed(
            SPACE,
            model,
            [
                ChunkEmbedding(c.path, c.version, c.seq, tuple(toy_vector(c.text)))
                for c in pending
            ],
        )
    return stored


def paths(store: Store, query: str, **options: object) -> list[str]:
    return [hit.path for hit in store.search(SPACE, query, **options).hits]  # type: ignore[arg-type]


def test_a_thai_question_finds_the_right_document(store: Store) -> None:
    """AC-01: among made-up notes, a question in Thai returns the note that answers it."""
    write(store)
    result = store.search(SPACE, "ฐานข้อมูลสำรองไว้ที่ไหน")
    assert result.mode == "keyword"
    top = result.hits[0]
    assert top.path == "ops/backup.md"
    assert top.title == "นโยบายสำรองข้อมูล"
    assert "Cloudflare R2" in top.passage
    assert top.version == 1
    assert top.matched == ("keyword",)
    assert 0 < top.score <= 1
    assert top.to_payload()["passage"] == top.passage
    # Another Thai question, another note: the ranking is not one document winning everything.
    assert paths(store, "แพ็กเกจราคาเดือนละกี่บาท")[0] == "finance/pricing.md"
    assert paths(store, "ควรเข้านอนกี่โมง")[0] == "health/sleep.md"


def test_english_words_and_names_are_found_by_keyword(store: Store) -> None:
    """AC-02: names and ids match exactly, in any chunk of a document, and by path."""
    write(store)
    assert paths(store, "railway health endpoint")[0] == "notes/deploy.md"
    assert paths(store, "beelink") == ["ops/backup.md"]
    assert paths(store, "chiangmai") == ["travel/chiangmai.md"]  # from the path
    assert paths(store, "zzzunknownword") == []


def test_a_query_vector_finds_a_document_that_shares_no_words(store: Store) -> None:
    """AC-03: search by meaning. The Thai question and the English note share no word."""
    write(store)
    question = "ถ้าเซิร์ฟเวอร์พังจะกู้คืนระบบอย่างไร"
    assert "en/disaster-recovery.md" not in paths(store, question)
    assert embed_all(store) == len(DOCS)
    result = store.search(
        SPACE, question, embedding=toy_vector(question), model=TOY_MODEL
    )
    assert result.mode == "hybrid"
    top = result.hits[0]
    assert top.path == "en/disaster-recovery.md"
    assert "meaning" in top.matched
    assert top.similarity is not None
    assert top.similarity > 0.5
    assert "restore drills" in top.passage
    # Keywords and meaning together: the document found by both comes first.
    both = "สำรอง backup beelink"
    mixed = store.search(SPACE, both, embedding=toy_vector(both), model=TOY_MODEL)
    assert mixed.hits[0].path == "ops/backup.md"
    assert mixed.hits[0].matched == ("keyword", "meaning")
    assert mixed.hits[0].score == 1.0


def test_a_vector_from_another_model_is_not_mixed_in(store: Store) -> None:
    write(store)
    embed_all(store)
    question = "restore after a disaster"
    other = store.search(
        SPACE, question, embedding=toy_vector(question), model="other/model@1"
    )
    assert other.mode == "keyword"  # no chunk has a vector from that model
    with pytest.raises(StoreError) as wrong:
        store.search(SPACE, question, embedding=[0.1] * 16, model=TOY_MODEL)
    assert (wrong.value.status, wrong.value.code) == (400, "invalid_embedding")


def test_the_index_follows_every_write_and_delete(store: Store) -> None:
    """AC-04: a new version replaces the old chunks at once; a delete removes them."""
    write(store)
    embed_all(store)
    store.put(
        SPACE,
        "ops/backup.md",
        "# นโยบายสำรองข้อมูล\n\nย้ายที่เก็บไปไว้บน Backblaze B2 แทนแล้ว\n".encode(),
    )
    assert paths(store, "Cloudflare") == []
    hit = store.search(SPACE, "backblaze").hits[0]
    assert (hit.path, hit.version) == ("ops/backup.md", 2)
    # The new version's chunks have no vector yet: only they are pending.
    pending = store.index_pending(SPACE, TOY_MODEL)
    assert [(c.path, c.version) for c in pending] == [("ops/backup.md", 2)]
    assert "Backblaze" in pending[0].text
    assert "นโยบายสำรองข้อมูล" in pending[0].text  # the title is embedded with the chunk
    status = store.index_status(SPACE, model=TOY_MODEL)
    assert (status.documents, status.indexed_documents) == (len(DOCS), len(DOCS))
    assert status.embedded_chunks == status.chunks - 1
    assert embed_all(store) == 1
    assert store.index_pending(SPACE, TOY_MODEL) == []

    store.delete(SPACE, "ops/backup.md")
    assert paths(store, "backblaze") == []
    assert store.index_status(SPACE).documents == len(DOCS) - 1
    # An identical write adds no version and leaves the index alone.
    before = store.index_status(SPACE, model=TOY_MODEL)
    store.put(SPACE, "notes/deploy.md", DOCS["notes/deploy.md"].encode())
    assert store.index_status(SPACE, model=TOY_MODEL) == before


def test_an_embedding_for_an_old_version_is_ignored(store: Store) -> None:
    """AC-05: the indexer can race a write; a vector never lands on the wrong text."""
    write(store, {"notes/a.md": "# A\n\nfirst text about invoices\n"})
    (chunk,) = store.index_pending(SPACE, TOY_MODEL)
    store.put(SPACE, "notes/a.md", b"# A\n\nsecond text about holidays\n")
    stale = ChunkEmbedding(
        chunk.path, chunk.version, chunk.seq, tuple(toy_vector(chunk.text))
    )
    assert store.index_embed(SPACE, TOY_MODEL, [stale]) == 0
    assert store.index_status(SPACE, model=TOY_MODEL).embedded_chunks == 0
    missing = ChunkEmbedding("notes/none.md", 1, 0, tuple(toy_vector("x")))
    assert store.index_embed(SPACE, TOY_MODEL, [missing]) == 0
    with pytest.raises(StoreError) as empty:
        store.index_embed(SPACE, TOY_MODEL, [])
    assert empty.value.code == "invalid_body"
    with pytest.raises(StoreError) as mixed:
        store.index_embed(
            SPACE,
            TOY_MODEL,
            [stale, ChunkEmbedding("notes/a.md", 2, 0, (0.5,) * 9)],
        )
    assert mixed.value.code == "invalid_embedding"


def test_documents_written_before_the_index_are_chunked_later(store: Store) -> None:
    """AC-06: the first index build and a full rebuild; both are safe to run again."""
    store.index_on_write = False  # type: ignore[attr-defined]  # as before SPEC-004
    write(store)
    assert paths(store, "beelink") == []
    assert store.index_status(SPACE).indexed_documents == 0

    done, cursor, calls = 0, "", 0
    while True:
        count, following = store.index_documents(SPACE, after=cursor, limit=4)
        done, calls = done + count, calls + 1
        if following is None:
            break
        cursor = following
    assert (done, calls) == (len(DOCS), 2)
    assert paths(store, "beelink") == ["ops/backup.md"]
    assert store.index_documents(SPACE) == (
        0,
        None,
    )  # nothing left: a second run is a no-op

    embed_all(store)
    full = store.index_status(SPACE, model=TOY_MODEL)
    assert full.embedded_chunks == full.chunks == len(DOCS)
    # A rebuild chunks everything again and clears the vectors, so they are made again.
    assert store.index_documents(SPACE, rebuild=True) == (len(DOCS), None)
    assert store.index_status(SPACE, model=TOY_MODEL).embedded_chunks == 0
    assert embed_all(store) == len(DOCS)
    # A change of model makes every chunk pending for the new one.
    assert len(store.index_pending(SPACE, "other/model@2")) == len(DOCS)


def test_a_long_document_is_cut_into_chunks_with_their_headings(store: Store) -> None:
    sections = "\n\n".join(
        f"## หัวข้อที่ {n}\n\n" + (f"เนื้อหาทั่วไปของส่วนที่ {n} " * 30) for n in range(1, 6)
    )
    text = f"# คู่มือยาว\n\n{sections}\n\n## Appendix\n\nThe quetzal password rotates monthly.\n"
    write(store, {"guide/long.md": text, "assets/data.csv": "quetzal,1\n"})
    status = store.index_status(SPACE)
    assert (
        status.documents == status.indexed_documents == 2
    )  # the CSV is seen, not chunked
    assert status.chunks > 5
    (hit,) = store.search(SPACE, "quetzal").hits
    assert hit.path == "guide/long.md"
    assert hit.title == "คู่มือยาว"
    assert hit.heading == "คู่มือยาว > Appendix"
    assert len(hit.passage) <= si.PASSAGE_LENGTH + 2
    assert all(len(c.text) < 2000 for c in store.index_pending(SPACE, TOY_MODEL))


def test_prefix_limit_and_bad_requests(store: Store) -> None:
    write(store)
    write(store, {"ops/restore.md": "# กู้คืน\n\nสำรองข้อมูลแล้วต้องซ้อมกู้คืนด้วย\n"})
    assert set(paths(store, "สำรองข้อมูล")) == {"ops/backup.md", "ops/restore.md"}
    assert paths(store, "สำรองข้อมูล", prefix="ops/re") == ["ops/restore.md"]
    assert len(paths(store, "สำรองข้อมูล", limit=1)) == 1
    for query, options, code in [
        ("", {}, "invalid_query"),
        ("x" * 501, {}, "invalid_query"),
        ("ok", {"limit": 0}, "invalid_limit"),
        ("ok", {"limit": 51}, "invalid_limit"),
        ("ok", {"prefix": "../x"}, "invalid_path"),
        ("ok", {"embedding": [0.1] * 8}, "invalid_embedding"),
        ("ok", {"model": TOY_MODEL}, "invalid_embedding"),
        ("ok", {"embedding": [0.1] * 4, "model": TOY_MODEL}, "invalid_embedding"),
        ("ok", {"embedding": [0.0] * 8, "model": TOY_MODEL}, "invalid_embedding"),
        (
            "ok",
            {"embedding": [float("nan")] * 8, "model": TOY_MODEL},
            "invalid_embedding",
        ),
        ("ok", {"embedding": ["a"] * 8, "model": TOY_MODEL}, "invalid_embedding"),
        ("ok", {"embedding": [0.1] * 8, "model": "bad model"}, "invalid_model"),
    ]:
        with pytest.raises(StoreError) as caught:
            store.search(SPACE, query, **options)  # type: ignore[arg-type]
        assert caught.value.code == code, (query, options)
    with pytest.raises(StoreError) as unknown:
        store.search("other-space", "ok")
    assert unknown.value.code == "unknown_space"
    with pytest.raises(StoreError):
        store.index_pending(SPACE, TOY_MODEL, limit=0)
    with pytest.raises(StoreError):
        store.index_documents(SPACE, limit=201)
    with pytest.raises(StoreError):
        store.index_status(SPACE, model="bad model")


def test_the_store_works_before_the_search_migration(database_url: str) -> None:
    """AC-07: deployed before the migration ran, writes still work and search is a clean 503;
    once the tables exist, the documents written meanwhile are chunked by the indexer."""
    import document_store

    pg = PostgresStore(
        database_url, spaces=(SPACE,), schema=f"t_{uuid.uuid4().hex[:12]}"
    )
    pg.migrate(search=False)
    try:
        assert pg.put(SPACE, "notes/a.md", b"# A\n\nquetzal\n").changed
        pg.delete(SPACE, "notes/a.md")
        pg.put(SPACE, "notes/b.md", b"# B\n\nquetzal\n")
        for call in (
            lambda: pg.search(SPACE, "quetzal"),
            lambda: pg.index_status(SPACE),
            lambda: pg.index_documents(SPACE),
            lambda: pg.index_pending(SPACE, TOY_MODEL),
        ):
            with pytest.raises(StoreError) as caught:
                call()
            assert (caught.value.status, caught.value.code) == (
                503,
                "search_unavailable",
            )
        pg.migrate()
        pg._index_checked -= document_store.INDEX_RECHECK_SECONDS  # the recheck is due
        assert pg.index_documents(SPACE) == (1, None)
        assert [h.path for h in pg.search(SPACE, "quetzal").hits] == ["notes/b.md"]
    finally:
        pg.drop_schema()
        pg.close()


def test_an_index_failure_never_fails_the_write(database_url: str) -> None:
    """AC-08: the index step sits behind a savepoint; what it missed is repaired later."""
    pg = PostgresStore(
        database_url, spaces=(SPACE,), schema=f"t_{uuid.uuid4().hex[:12]}"
    )
    pg.migrate()
    try:
        pg.put(SPACE, "notes/a.md", b"# A\n\nfirst quetzal\n")
        with pg.pool.connection() as conn:
            conn.execute(f"ALTER TABLE {pg._chunks} RENAME COLUMN body TO body_broken")
        assert pg.put(SPACE, "notes/a.md", b"# A\n\nsecond heron\n").meta.version == 2
        assert pg.put(SPACE, "notes/b.md", b"# B\n\nheron\n").changed
        pg.delete(SPACE, "notes/b.md")
        with pg.pool.connection() as conn:
            conn.execute(f"ALTER TABLE {pg._chunks} RENAME COLUMN body_broken TO body")
        # The stale chunk of version 1 is never returned, and the document counts as not indexed.
        assert pg.search(SPACE, "quetzal").hits == []
        assert pg.index_status(SPACE).indexed_documents == 0
        assert pg.index_documents(SPACE) == (1, None)
        assert [h.version for h in pg.search(SPACE, "heron").hits] == [2]
    finally:
        pg.drop_schema()
        pg.close()


def test_one_long_document_does_not_hide_the_other_matches(store: Store) -> None:
    """The candidate cut-off counts documents, not chunks."""
    long_text = "\n\n".join(
        f"zebra part {n} " + "filler words here " * 45 for n in range(si.CANDIDATES + 5)
    )
    write(store, {"a/long.md": long_text, "b/short.md": "# Short\n\nzebra\n"})
    assert store.index_status(SPACE).chunks > si.CANDIDATES + 1
    assert sorted(paths(store, "zebra")) == ["a/long.md", "b/short.md"]
    embed_all(store)
    found = paths(store, "stripes", embedding=toy_vector("backup"), model=TOY_MODEL)
    assert sorted(found) == ["a/long.md", "b/short.md"]


def test_a_document_with_a_nul_byte_is_indexed_without_it(store: Store) -> None:
    """Postgres text cannot hold NUL: such a document must not block the indexer."""
    store.index_on_write = False  # type: ignore[attr-defined]
    docs = {"notes/nul.md": "# Nul\n\nquokka\x00 facts\n", "notes/z.md": "wombat"}
    write(store, docs)
    assert store.index_documents(SPACE) == (2, None)
    assert paths(store, "quokka") == ["notes/nul.md"]
    assert paths(store, "wombat") == ["notes/z.md"]
    assert "\x00" not in store.search(SPACE, "quokka").hits[0].passage


def test_a_chunk_left_from_an_old_version_takes_no_embedding(store: Store) -> None:
    """AC-05 when the write did not re-chunk (inline indexing off or failed)."""
    write(store, {"notes/a.md": "# A\n\nfirst text about invoices\n"})
    (chunk,) = store.index_pending(SPACE, TOY_MODEL)
    store.index_on_write = False  # type: ignore[attr-defined]
    store.put(SPACE, "notes/a.md", b"# A\n\nsecond text about holidays\n")
    stale = ChunkEmbedding(
        chunk.path, chunk.version, chunk.seq, tuple(toy_vector(chunk.text))
    )
    assert store.index_embed(SPACE, TOY_MODEL, [stale]) == 0
