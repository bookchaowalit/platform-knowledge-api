#!/usr/bin/env python3
"""Create the document store tables with the owner role and grant the runtime role (SPEC-002).

    KNOWLEDGE_STORE_OWNER_DATABASE_URL=... uv run python scripts/store_migrate.py --runtime-role knowledge_runtime \
        [--relay-role knowledge_relay]

Idempotent and additive: it creates what is missing (the store tables, the search index
of SPEC-004 and the pgvector extension it needs) and never drops or rewrites data. The runtime role (the one in KNOWLEDGE_STORE_DATABASE_URL) gets only SELECT,
INSERT, UPDATE and DELETE on the two store tables and the two search index tables, and INSERT (plus SELECT of id, for
ON CONFLICT) on store_outbox (SPEC-003),
never DDL. The relay role gets only SELECT and UPDATE on store_outbox. Nothing secret is printed.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from document_store import PostgresStore

ROLE_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def apply_grants(
    conn: Any, schema: str, runtime_role: str, relay_role: str | None
) -> None:
    """Data grants only. The runtime role inserts outbox rows; `ON CONFLICT (id)` also needs
    SELECT on that one column, so it gets SELECT (id) and nothing else of store_outbox."""
    conn.execute(f"GRANT USAGE ON SCHEMA {schema} TO {runtime_role}")
    conn.execute(
        "GRANT SELECT, INSERT, UPDATE, DELETE ON"
        f" {schema}.store_documents, {schema}.store_versions TO {runtime_role}"
    )
    conn.execute(
        f"GRANT INSERT, SELECT (id) ON {schema}.store_outbox TO {runtime_role}"
    )
    # SPEC-004: the search index is written with each document and by the indexer's API calls.
    conn.execute(
        "GRANT SELECT, INSERT, UPDATE, DELETE ON"
        f" {schema}.store_chunks, {schema}.store_index_state TO {runtime_role}"
    )
    if relay_role:
        conn.execute(f"GRANT USAGE ON SCHEMA {schema} TO {relay_role}")
        conn.execute(f"GRANT SELECT, UPDATE ON {schema}.store_outbox TO {relay_role}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Migrate the knowledge document store")
    parser.add_argument("--runtime-role", required=True)
    parser.add_argument("--relay-role", help="role used by scripts/relay_outbox.py")
    args = parser.parse_args(argv)
    url = os.environ.get("KNOWLEDGE_STORE_OWNER_DATABASE_URL", "").strip()
    if not url:
        parser.error("set KNOWLEDGE_STORE_OWNER_DATABASE_URL (the owner role)")
    for role in (args.runtime_role, args.relay_role):
        if role is not None and not ROLE_RE.fullmatch(role):
            parser.error("roles must be plain lower-case identifiers")
    store = PostgresStore(url, spaces=("migration",))
    try:
        store.migrate()
        with store.pool.connection() as conn:
            apply_grants(conn, store.schema, args.runtime_role, args.relay_role)
    finally:
        store.close()
    print("document store schema is current; runtime grants applied")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
