"""Carry a deployment's store down onto the local machine.

The deploy keeps memories in pgvector and consent scopes in the same Postgres;
a local run keeps memories in Chroma and scopes in a SQLite file beside them.
This moves the first into the second, in two steps that run independently:

    export   deploy Postgres  ->  one JSON file (memories + vectors + scopes)
    import   that JSON file   ->  the local Chroma + SQLite store

Run:
    python scripts/migrate_deploy_to_local.py export [--out FILE] [--user U]
    python scripts/migrate_deploy_to_local.py import FILE [--map-user OLD=NEW]

Two properties make this a copy rather than a re-ingest:

- **Vectors move verbatim.** Both sides run the same embedder by deliberate
  parity (see config.py: fastembed BAAI/bge-small-en-v1.5, 384 dims), so a
  stored vector is valid as-is on either side. Re-embedding would cost time,
  risk drift between the copy and the original, and buy nothing.
- **No LLM runs.** Extraction already happened when these memories were
  written. Payloads — consent tags included — are carried across untouched, so
  EXTRACTION_MODE is irrelevant here and no API key is needed.

The export file is the durable artifact: it holds everything needed to rebuild
the store, so it doubles as a backup and can be re-imported at any time. It
never records the connection string, which is read from --database-url or
DEPLOY_DATABASE_URL.

--map-user rewrites the tenant namespace, and a migration off an OAuth deploy
almost always needs it: the deploy resolves a caller to `workos_<subject>`,
while a local stdio run resolves to USER_ID (config.DEFAULT_USER_ID, "mei" by
default). Imported without a remap, the memories are in the store but invisible
to every local read, because the tenant filter never matches them.
"""

import argparse
import json
import os
import sys
from collections import Counter
from datetime import datetime, timezone

from context_layer import config
from context_layer.consent.registry import ScopeRegistry

# Chroma stores one row per memory and rejects a metadata value that isn't a
# scalar. mem0 payloads are flat strings today, so this only ever matters if a
# future payload key holds structure — coerced to JSON rather than dropped,
# because losing a field silently in a data migration is the worse failure.
_SCALAR = (str, int, float, bool)

# Rows per Chroma upsert call. Chroma's own ceiling is far higher; this keeps
# peak memory flat on a large store and makes progress visible.
_BATCH = 500


def _deploy_url(args) -> str:
    url = (args.database_url or os.getenv("DEPLOY_DATABASE_URL", "")).strip()
    if not url:
        sys.exit(
            "No deploy database URL. Pass --database-url or set "
            "DEPLOY_DATABASE_URL to the deployment's Postgres connection "
            "string (Railway: the Postgres service's DATABASE_PUBLIC_URL)."
        )
    return url


def _chroma_metadata(payload: dict) -> dict:
    """A mem0 payload as Chroma-safe metadata."""
    out = {}
    for key, value in payload.items():
        if value is None:
            continue  # Chroma rejects None; for mem0 an absent key reads the same
        out[key] = value if isinstance(value, _SCALAR) else json.dumps(value)
    return out


def _remap(user_id, mapping: dict) -> str:
    return mapping.get(user_id, user_id)


def _by_user(memories: list[dict]) -> Counter:
    return Counter(m["payload"].get("user_id") for m in memories)


def export(args) -> int:
    import psycopg
    from psycopg import sql

    url = _deploy_url(args)

    # The collection name IS the table name mem0 creates for pgvector, so it
    # goes through Identifier rather than string formatting.
    statement = sql.SQL("SELECT id, vector::text, payload FROM {}").format(
        sql.Identifier(args.collection)
    )
    params: tuple = ()
    if args.user:
        statement += sql.SQL(" WHERE payload->>'user_id' = %s")
        params = (args.user,)
    statement += sql.SQL(" ORDER BY id")

    with psycopg.connect(url, connect_timeout=30) as conn:
        try:
            cur = conn.execute(statement, params)
        except psycopg.errors.UndefinedTable:
            sys.exit(
                f"No table {args.collection!r} in the deploy database. Pass "
                "--collection if the deploy sets PG_COLLECTION to something else."
            )
        memories = [
            {"id": str(mid), "vector": json.loads(vector), "payload": payload}
            for mid, vector, payload in cur
        ]

    scopes = ScopeRegistry(database_url=url).export_rows(args.user)

    document = {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "collection": args.collection,
        "scope_columns": list(ScopeRegistry.ROW_COLUMNS),
        "scopes": [list(row) for row in scopes],
        "memories": memories,
    }

    out = args.out or os.path.join(
        config.DATA_DIR,
        "backups",
        f"deploy-export-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json",
    )
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(document, fh, ensure_ascii=False, indent=2)

    dims = len(memories[0]["vector"]) if memories else 0
    print(f"exported {len(memories)} memories ({dims} dims), {len(scopes)} scopes")
    for user_id, count in sorted(_by_user(memories).items(), key=lambda kv: -kv[1]):
        print(f"  {user_id}: {count}")
    print(f"-> {out}")
    return 0


def import_(args) -> int:
    if config.VECTOR_STORE == "pgvector":
        sys.exit(
            "VECTOR_STORE=pgvector, so the local store this would import into "
            "is itself a Postgres deployment. Unset VECTOR_STORE (or set it to "
            "chroma) to import into the local Chroma store."
        )

    mapping = {}
    for pair in args.map_user:
        old, sep, new = pair.partition("=")
        if not (sep and old.strip() and new.strip()):
            sys.exit(f"--map-user wants OLD=NEW, got {pair!r}")
        mapping[old.strip()] = new.strip()

    with open(args.file, encoding="utf-8") as fh:
        document = json.load(fh)

    # The export names its own scope column order; if the registry's has since
    # changed, the rows would be imported shifted by a column rather than
    # rejected, which is why the file records it at all.
    columns = document.get("scope_columns")
    if columns != list(ScopeRegistry.ROW_COLUMNS):
        sys.exit(
            f"This export lists scope columns {columns}, but the registry now "
            f"expects {list(ScopeRegistry.ROW_COLUMNS)}. Re-export, or migrate "
            "the file by hand."
        )

    memories = document["memories"]
    scope_rows = [
        (_remap(row[0], mapping), *row[1:]) for row in document["scopes"]
    ]
    untenanted = [m["id"] for m in memories if not str(m["payload"].get("user_id", "")).strip()]
    if untenanted:
        sys.exit(
            f"{len(untenanted)} memories carry no user_id (e.g. {untenanted[0]}). "
            "Importing them would put rows in the store that no tenant-filtered "
            "read can ever reach; fix the export instead."
        )

    seen = {m["payload"]["user_id"] for m in memories} | {row[0] for row in document["scopes"]}
    for old in mapping:
        if old not in seen:
            # Silently importing under the un-remapped id is the exact failure
            # --map-user exists to prevent, and it looks like success.
            print(f"warning: --map-user {old}=... matched nothing in this export")

    for memory in memories:
        memory["payload"]["user_id"] = _remap(memory["payload"]["user_id"], mapping)

    if args.dry_run:
        print(f"would import {len(memories)} memories, {len(scope_rows)} scopes")
        for user_id, count in sorted(_by_user(memories).items(), key=lambda kv: -kv[1]):
            print(f"  {user_id}: {count}")
        print(f"into {config.DATA_DIR} (nothing written)")
        return 0

    from mem0.vector_stores.chroma import ChromaDB

    store = ChromaDB(**config.build_mem0_config()["vector_store"]["config"])

    # upsert, not mem0's insert (which is Chroma's add): a migration that dies
    # partway should be re-runnable, and add on an existing id is an error.
    for start in range(0, len(memories), _BATCH):
        batch = memories[start : start + _BATCH]
        store.collection.upsert(
            ids=[m["id"] for m in batch],
            embeddings=[m["vector"] for m in batch],
            metadatas=[_chroma_metadata(m["payload"]) for m in batch],
        )
        print(f"  memories {min(start + _BATCH, len(memories))}/{len(memories)}")

    written = ScopeRegistry.from_config().import_rows(scope_rows)

    print(f"imported {len(memories)} memories, {written} scopes into {config.DATA_DIR}")
    for user_id, count in sorted(_by_user(memories).items(), key=lambda kv: -kv[1]):
        print(f"  {user_id}: {count}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Migrate a deployment's memories and consent scopes into "
        "the local store."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    exporter = sub.add_parser("export", help="deploy Postgres -> a JSON file")
    exporter.add_argument(
        "--database-url",
        help="the deployment's Postgres connection string; defaults to "
        "$DEPLOY_DATABASE_URL. Never stored in the export.",
    )
    exporter.add_argument(
        "--collection",
        default=config.PG_COLLECTION,
        help="the deploy's pgvector collection/table name (default: %(default)s)",
    )
    exporter.add_argument("--user", help="export one tenant only (default: all)")
    exporter.add_argument("--out", help="export file path (default: DATA_DIR/backups/)")
    exporter.set_defaults(func=export)

    importer = sub.add_parser("import", help="a JSON file -> the local store")
    importer.add_argument("file", help="the file written by `export`")
    importer.add_argument(
        "--map-user",
        action="append",
        default=[],
        metavar="OLD=NEW",
        help="rewrite a tenant id on the way in, e.g. "
        f"workos_user_123={config.DEFAULT_USER_ID}. Repeatable.",
    )
    importer.add_argument(
        "--dry-run", action="store_true", help="report what would land, write nothing"
    )
    importer.set_defaults(func=import_)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
