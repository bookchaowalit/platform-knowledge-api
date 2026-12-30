"""SPEC-004 building blocks: terms, chunks, passages and rank fusion (pure functions)."""

from __future__ import annotations

import time

import search_index as si


def test_thai_text_becomes_overlapping_pieces_and_latin_text_words() -> None:
    assert si.terms("สำรองข้อมูล") == [
        "สำร",
        "ำรอ",
        "รอง",
        "องข",
        "งข้",
        "ข้อ",
        "้อม",
        "อมู",
        "มูล",
    ]
    assert si.terms("Platform-Knowledge_API v2, 2026") == [
        "platform",
        "knowledge",
        "api",
        "v2",
        "2026",
    ]
    # Thai and Latin runs are split apart; one Latin letter is dropped, a digit is kept.
    assert si.terms("ใช้ R2 เก็บ a 7") == ["ใช้", "r2", "เก็", "ก็บ", "7"]
    assert si.terms("ที่") == ["ที่"]
    assert si.terms("ก") == []
    assert si.terms("\uff21\uff22\uff23") == [
        "abc"
    ]  # full-width letters are folded (NFKC)
    assert len(si.terms("x" * 100)[0]) == si.MAX_TERM_LENGTH


def test_term_ids_are_stable_signed_integers() -> None:
    ids = si.term_ids("backup backup สำรอง")
    assert ids == sorted(set(ids))
    assert all(-(2**31) <= value < 2**31 for value in ids)
    assert si.term_id("backup") == si.term_id("backup")
    assert si.term_id("backup") in ids
    long_query = " ".join(f"word{n}" for n in range(200))
    assert len(si.query_ids(long_query)) == si.MAX_QUERY_TERMS
    assert si.query_ids("backup backup")[0] == si.term_id("backup")


def test_title_comes_from_the_heading_front_matter_or_file_name() -> None:
    assert si.title_of("a/b.md", "intro\n\n# แผนงาน 2027 #\n\ntext") == "แผนงาน 2027"
    assert si.title_of("a/b.md", "---\ntitle: 'Weekly plan'\n---\n\n## Later") == (
        "Weekly plan"
    )
    assert si.title_of("notes/meeting-notes.md", "## only a subheading") == (
        "meeting-notes"
    )
    assert si.title_of("LICENSE", "") == "LICENSE"


def test_chunks_follow_sections_and_keep_code_blocks_whole() -> None:
    body = "word " * 100
    text = (
        f"# Guide\n\n{body}\n\n## Install\n\n{body}\n\n"
        f"```sh\n# not a heading\n\nmake install\n```\n\n### Linux\n\n{body}\n"
    )
    found = si.chunks(text)
    assert [c.seq for c in found] == list(range(len(found)))
    assert [c.heading for c in found] == [
        "Guide",
        "Guide > Install",
        "Guide > Install > Linux",
    ]
    assert "# not a heading\n\nmake install" in found[1].text
    assert all(len(c.text) <= si.CHUNK_MAX for c in found)
    assert si.chunks("") == []
    assert si.chunks("  \n\n ") == []


def test_long_blocks_are_cut_and_a_document_has_a_chunk_limit() -> None:
    one_line = "x" * 5000
    pieces = si.chunks(one_line)
    assert [len(c.text) for c in pieces] == [1400, 1400, 1400, 800]
    lines = "\n".join(f"line {n} " + "y" * 60 for n in range(60))
    cut = si.chunks(lines)
    assert len(cut) > 3
    assert all(len(c.text) <= si.CHUNK_TARGET for c in cut)
    assert "".join(c.text for c in cut).count("line ") == 60  # nothing is lost
    huge = "\n\n".join("p" * 1000 for _ in range(si.MAX_CHUNKS + 20))
    assert len(si.chunks(huge)) == si.MAX_CHUNKS


def test_only_prose_like_media_types_are_indexed() -> None:
    assert si.indexable("text/markdown")
    assert si.indexable("text/plain")
    assert si.indexable("application/json")
    assert si.indexable("application/yaml")
    assert not si.indexable("text/csv")
    assert not si.indexable("image/svg+xml")
    assert not si.indexable("image/png")


def test_passage_is_the_part_of_the_chunk_around_the_query() -> None:
    short = "A  short\nnote."
    assert si.passage(short, "anything") == "A short note."
    text = (
        ("filler " * 200) + "the quetzal lives in the cloud forest " + ("tail " * 200)
    )
    cut = si.passage(text, "quetzal forest")
    assert "quetzal lives in the cloud forest" in cut
    assert cut.startswith("…")
    assert cut.endswith("…")
    assert len(cut) <= si.PASSAGE_LENGTH + 2
    start = si.passage(text, "no such words")
    assert start.startswith("filler")
    assert start.endswith("…")
    thai = ("ข้อความทั่วไป " * 60) + "ค่าไฟเดือนนี้สามพันบาท"
    assert si.passage(thai, "ค่าไฟเท่าไหร่").endswith("ค่าไฟเดือนนี้สามพันบาท")


def test_keyword_rank_weighs_rare_terms_and_drops_weak_matches() -> None:
    common, rare, other = si.term_id("the"), si.term_id("quetzal"), si.term_id("zebra")
    rows = [
        (("a.md", 0), {common}),
        (("b.md", 0), {common, rare}),
        (("c.md", 0), {common}),
        (("d.md", 0), {other}),
    ]
    frequency = {common: 3, rare: 1, other: 1}
    ranked = si.keyword_rank(rows, [common, rare], total=4, frequency=frequency)
    # A chunk holding only the common word is below the floor once the query has a rare one.
    assert [key for key, _ in ranked] == [("b.md", 0)]
    only_common = si.keyword_rank(rows, [common], total=4, frequency=frequency)
    assert [key for key, _ in only_common] == [("a.md", 0), ("b.md", 0), ("c.md", 0)]
    assert ranked[0][1] > 3 * only_common[0][1]  # the rare term counts for much more
    strict = si.keyword_rank(rows, [common, rare, other], total=4, frequency=frequency)
    assert [key for key, _ in strict] == [("b.md", 0), ("d.md", 0)]
    assert si.keyword_rank(rows, [si.term_id("absent")], total=4, frequency={}) == []
    assert si.keyword_rank(rows, [], total=4, frequency={}) == []


def test_fusion_ranks_documents_found_by_both_lists_first() -> None:
    keyword = [(("a.md", 0), 9.0), (("b.md", 1), 4.0)]
    vector = [(("c.md", 0), 0.9), (("a.md", 0), 0.8), (("a.md", 3), 0.7)]
    fused = si.fuse(keyword, vector)
    assert fused[0].key == ("a.md", 0)
    assert fused[0].keyword
    assert fused[0].similarity == 0.8
    assert 0 < fused[-1].score < fused[0].score <= 1
    only_vector = next(item for item in fused if item.key == ("c.md", 0))
    assert not only_vector.keyword
    assert [item.key for item in si.best_per_document(fused, 10)] == [
        ("a.md", 0),
        ("c.md", 0),
        ("b.md", 1),
    ]
    assert len(si.best_per_document(fused, 1)) == 1
    assert si.fuse(keyword, [])[0].score == 1.0  # first in the only list used
    assert si.fuse(keyword, [])[0].similarity is None
    assert si.fuse([], []) == []


def test_cosine_and_the_vector_literal() -> None:
    assert si.cosine([1.0, 0.0], [2.0, 0.0]) == 1.0
    assert si.cosine([1.0, 0.0], [0.0, 3.0]) == 0.0
    assert si.cosine([0.0, 0.0], [1.0, 1.0]) == 0.0
    assert si.vector_literal([1, 0.5, -2.25]) == "[1.0,0.5,-2.25]"
    assert (
        si.embedding_text("Title", "Title > Part", "body")
        == "Title\nTitle > Part\nbody"
    )
    assert si.embedding_text("Title", "Title", "body") == "Title\nbody"


def test_headings_lose_closing_marks_and_a_long_run_of_spaces_stays_fast() -> None:
    assert si.heading_of("##  Backups ##  ") == (2, "Backups")
    assert si.heading_of("# ") is None
    assert si.heading_of("#tag") is None
    started = time.monotonic()
    line = "# a" + " " * 200_000 + "b"
    assert si.heading_of(line) == (1, line[2:])
    assert si.title_of("a.md", "title:" + " " * 200_000 + "x\ny") == "x"
    assert time.monotonic() - started < 2
