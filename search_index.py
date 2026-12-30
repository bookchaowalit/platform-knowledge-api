"""Search index for the document store (SPEC-004): chunks, keyword terms and rank fusion.

Pure functions shared by both stores, so the in-memory store and Postgres rank the same way.
A document is cut into chunks of about 900 characters. Each chunk gets keyword terms (Latin
words, and overlapping three-character pieces of Thai text, which has no spaces between
words) stored as 32-bit hashes, and later an embedding vector made outside this service.
A search ranks chunks by keywords and, when the caller sends a query vector, by cosine
similarity, then merges both lists with reciprocal rank fusion and keeps the best chunk of
each document.
"""

from __future__ import annotations

import math
import re
import unicodedata
import zlib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

# Raise when chunking or terms change: every document is then chunked again by the indexer.
CHUNKER_VERSION = 1
CHUNK_TARGET = 900
CHUNK_MAX = 1400
MIN_CHUNK = 200
MAX_CHUNKS = 200
MAX_TITLE = 200
MAX_HEADING = 200
MAX_QUERY_LENGTH = 500
MAX_QUERY_TERMS = 64
MAX_TERM_LENGTH = 40
PASSAGE_LENGTH = 320
CANDIDATES = 50
MAX_SEARCH_LIMIT = 50
RRF_K = 60
# A chunk counts as a keyword match only when it holds at least this share of the
# question's (rarity-weighted) terms: one stray Thai piece out of twenty is noise, and
# rank fusion would otherwise lift it above a real match by meaning.
KEYWORD_FLOOR = 0.25
MIN_EMBEDDING_DIMS = 8
MAX_EMBEDDING_DIMS = 4096
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@-]{0,119}$")
INDEXED_APPLICATION = frozenset({"application/json", "application/yaml"})
SKIPPED_TEXT = frozenset({"text/csv"})

# A Thai run (letters, vowels and tone marks: U+0E00-U+0E7F), or a run of other letters/digits.
TERM_RE = re.compile(r"[฀-๿]+|[^\W_฀-๿]+")
THAI_RE = re.compile(r"[฀-๿]")
HEADING_RE = re.compile(r"^(#{1,6})\s(.*)$")
FENCE_RE = re.compile(r"^\s*(```|~~~)")
FRONT_TITLE_RE = re.compile(r"^title:(.*)$", re.IGNORECASE)
SPACES_RE = re.compile(r"\s+")

Key = tuple[str, int]  # (path, chunk number)


@dataclass(frozen=True)
class Chunk:
    seq: int
    heading: str
    text: str


@dataclass(frozen=True)
class Fused:
    key: Key
    score: float
    keyword: bool
    similarity: float | None


def indexable(media_type: str) -> bool:
    """Text that is worth searching: prose, notes, JSON and YAML; not CSV tables or SVG."""
    if media_type in SKIPPED_TEXT:
        return False
    return media_type.startswith("text/") or media_type in INDEXED_APPLICATION


def fold(text: str) -> str:
    """NFKC (full-width letters, ligatures), keeping Thai SARA AM whole: NFKC splits it into
    two marks, which would change how the text reads in a passage."""
    return unicodedata.normalize("NFKC", text).replace("\u0e4d\u0e32", "\u0e33")


def normalize(text: str) -> str:
    return fold(text).lower()


def terms(text: str) -> list[str]:
    """Keyword terms in reading order, repeats kept: words, and Thai three-character pieces."""
    found: list[str] = []
    for match in TERM_RE.finditer(normalize(text)):
        run = match.group()
        if THAI_RE.match(run):
            if len(run) <= 3:
                if len(run) >= 2:
                    found.append(run)
                continue
            found.extend(run[i : i + 3] for i in range(len(run) - 2))
        elif len(run) >= 2 or run.isdigit():
            found.append(run[:MAX_TERM_LENGTH])
    return found


def term_id(term: str) -> int:
    """A stable signed 32-bit hash (fits a Postgres integer; 4 bytes instead of the text)."""
    return zlib.crc32(term.encode("utf-8")) - 0x80000000


def term_ids(text: str) -> list[int]:
    """The distinct term hashes of a chunk, sorted."""
    return sorted({term_id(term) for term in terms(text)})


def query_ids(query: str) -> list[int]:
    """The distinct term hashes of a query, first terms first, at most MAX_QUERY_TERMS."""
    seen: dict[int, None] = {}
    for term in terms(query):
        seen.setdefault(term_id(term), None)
        if len(seen) >= MAX_QUERY_TERMS:
            break
    return list(seen)


def heading_of(line: str) -> tuple[int, str] | None:
    """(level, title) of a Markdown heading that has a title. The spaces and closing ``#`` marks
    are cut by hand: one pattern for all of it takes minutes on a line with a long run of spaces."""
    match = HEADING_RE.match(line)
    title = match.group(2).strip().rstrip("#").rstrip() if match else ""
    return (len(match.group(1)), title) if match and title else None


def title_of(path: str, text: str) -> str:
    """The first level-one heading or front-matter title, else the file name."""
    for line in text.splitlines()[:60]:
        heading = heading_of(line)
        if heading and heading[0] == 1:
            return heading[1][:MAX_TITLE]
        front = FRONT_TITLE_RE.match(line)
        if front and front.group(1).strip():
            return front.group(1).strip().strip("'\"")[:MAX_TITLE]
    name = path.rsplit("/", 1)[-1]
    return (name.rsplit(".", 1)[0] if "." in name else name)[:MAX_TITLE]


def _blocks(text: str) -> list[tuple[str, str]]:
    """(heading trail, block) pairs: paragraphs split at blank lines, code fences kept whole."""
    trail: list[tuple[int, str]] = []
    blocks: list[tuple[str, str]] = []
    lines: list[str] = []
    fenced = False

    def heading() -> str:
        return " > ".join(title for _, title in trail)[:MAX_HEADING]

    def flush() -> None:
        block = "\n".join(lines).strip()
        lines.clear()
        if block:
            blocks.append((heading(), block))

    for line in text.replace("\r\n", "\n").split("\n"):
        if FENCE_RE.match(line):
            fenced = not fenced
            lines.append(line)
            continue
        if fenced:
            lines.append(line)
            continue
        found = heading_of(line)
        if found:
            flush()
            level = found[0]
            while trail and trail[-1][0] >= level:
                trail.pop()
            trail.append(found)
            lines.append(line)
        elif not line.strip():
            flush()
        else:
            lines.append(line)
    flush()
    return blocks


def _pieces(block: str) -> list[str]:
    """A block no longer than CHUNK_MAX stays whole; a longer one is cut at lines, then hard."""
    if len(block) <= CHUNK_MAX:
        return [block]
    pieces: list[str] = []
    current = ""
    for line in block.split("\n"):
        while len(line) > CHUNK_MAX:
            if current:
                pieces.append(current)
                current = ""
            pieces.append(line[:CHUNK_MAX])
            line = line[CHUNK_MAX:]
        if current and len(current) + 1 + len(line) > CHUNK_TARGET:
            pieces.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        pieces.append(current)
    return pieces


def chunks(text: str) -> list[Chunk]:
    """Cut a document into chunks of about CHUNK_TARGET characters, at most MAX_CHUNKS.

    A heading starts a new chunk once the current one has MIN_CHUNK characters, so a chunk
    stays inside one section where it can; each chunk carries the heading trail it began under.
    """
    result: list[Chunk] = []
    current = ""
    current_heading = ""

    def flush() -> None:
        nonlocal current
        if current.strip() and len(result) < MAX_CHUNKS:
            result.append(Chunk(len(result), current_heading, current.strip()))
        current = ""

    for heading, block in _blocks(text):
        for piece in _pieces(block):
            new_section = heading != current_heading and len(current) >= MIN_CHUNK
            if current and (
                new_section or len(current) + 2 + len(piece) > CHUNK_TARGET
            ):
                flush()
            if not current:
                current_heading = heading
            current = f"{current}\n\n{piece}" if current else piece
    flush()
    return result


def embedding_text(title: str, heading: str, body: str) -> str:
    """What the embedding model reads for one chunk: its title, section and text."""
    lines = [title]
    if heading and heading != title:
        lines.append(heading)
    lines.append(body)
    return "\n".join(lines)


def passage(text: str, query: str) -> str:
    """At most PASSAGE_LENGTH characters of a chunk, around where most query terms occur."""
    flat = SPACES_RE.sub(" ", fold(text)).strip()
    if len(flat) <= PASSAGE_LENGTH:
        return flat
    lowered = flat.lower()
    positions = sorted(
        position
        for term in dict.fromkeys(terms(query))
        if len(lowered) == len(flat) and (position := lowered.find(term)) >= 0
    )
    start = 0
    if positions:
        best = 0
        for position in positions:
            window = max(0, position - 40)
            count = sum(1 for p in positions if window <= p < window + PASSAGE_LENGTH)
            if count > best:
                best, start = count, window
    start = min(start, len(flat) - PASSAGE_LENGTH)
    cut = flat[start : start + PASSAGE_LENGTH].strip()
    return (
        ("…" if start > 0 else "")
        + cut
        + ("…" if start + PASSAGE_LENGTH < len(flat) else "")
    )


def keyword_rank(
    rows: Iterable[tuple[Key, frozenset[int] | set[int]]],
    query: Sequence[int],
    *,
    total: int,
    frequency: dict[int, int],
    limit: int = CANDIDATES,
) -> list[tuple[Key, float]]:
    """Rank chunks by the rarity-weighted query terms they hold (BM25's idf, each term once).

    ``total`` is the number of chunks in the space and ``frequency`` how many hold each term.
    """
    # A term no chunk holds still counts towards what a full match would score.
    weights = {
        term: math.log(
            1 + (total - frequency.get(term, 0) + 0.5) / (frequency.get(term, 0) + 0.5)
        )
        for term in query
    }
    scored = [
        (key, sum(weight for term, weight in weights.items() if term in held))
        for key, held in rows
    ]
    ranked = sorted(
        (item for item in scored if item[1] > 0), key=lambda i: (-i[1], i[0])
    )
    return strong_matches(top_documents(ranked, limit), sum(weights.values()))


def top_documents(
    ranked: Sequence[tuple[Key, float]], limit: int
) -> list[tuple[Key, float]]:
    """Every chunk of the first ``limit`` documents of a ranked list, order kept.
    Cutting at a number of chunks would let one long document push every other match out."""
    seen: set[str] = set()
    result: list[tuple[Key, float]] = []
    for item in ranked:
        path = item[0][0]
        if path not in seen:
            if len(seen) >= limit:
                continue
            seen.add(path)
        result.append(item)
    return result


def strong_matches(
    ranked: Sequence[tuple[Key, float]], possible: float
) -> list[tuple[Key, float]]:
    """Drop keyword matches below KEYWORD_FLOOR of the best possible score for the query."""
    return [item for item in ranked if item[1] >= KEYWORD_FLOOR * possible]


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0


def fuse(
    keyword: Sequence[tuple[Key, float]], vector: Sequence[tuple[Key, float]]
) -> list[Fused]:
    """Reciprocal rank fusion of the two ranked lists; 1.0 means first in every list used."""
    lists = [ranked for ranked in (keyword, vector) if ranked]
    if not lists:
        return []
    scores: dict[Key, float] = {}
    for ranked in lists:
        for rank, (key, _) in enumerate(ranked, start=1):
            scores[key] = scores.get(key, 0.0) + 1.0 / (RRF_K + rank)
    best = len(lists) / (RRF_K + 1)
    in_keyword = {key for key, _ in keyword}
    similarity = dict(vector)
    fused = [
        Fused(key, round(score / best, 4), key in in_keyword, similarity.get(key))
        for key, score in scores.items()
    ]
    return sorted(fused, key=lambda item: (-item.score, item.key))


def best_per_document(fused: Sequence[Fused], limit: int) -> list[Fused]:
    """The best chunk of each document, best documents first."""
    seen: set[str] = set()
    result: list[Fused] = []
    for item in fused:
        if item.key[0] in seen:
            continue
        seen.add(item.key[0])
        result.append(item)
        if len(result) >= limit:
            break
    return result


def vector_literal(embedding: Sequence[float]) -> str:
    """pgvector's text form."""
    return "[" + ",".join(repr(float(value)) for value in embedding) + "]"
