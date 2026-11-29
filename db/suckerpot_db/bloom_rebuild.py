"""Rebuild the legacy bloom sparse indexes of compressed event chunks (TimescaleDB 2.24 and later).

When TimescaleDB compresses a chunk it adds a bloom filter "sparse index" for each column that
has a btree index on the hypertable (``events``: ``session_id`` and ``src_ip``), so that a lookup
by session or address can skip the compressed batches that cannot hold it. Versions up to 2.23
built these filters with a hash that depends on build options (columns named
``_ts_meta_v2_bloom1_<column>``). From 2.24 on a portable hash is used (``..._bloomh_...``) and
the old filters are ignored by queries; ``ALTER EXTENSION timescaledb UPDATE`` from 2.23 or older
warns "bloom filter sparse indexes require action to re-enable".

Nothing is wrong with the data: those chunks are only read without the filter, so a lookup by
session or address over old compressed days is slower. Two ways to re-enable them exist:

* recompress the chunk: the filters are rebuilt with the new hash. Correct and permanent;
* ``SET timescaledb.read_legacy_bloom1_v1 = on``: TimescaleDB warns that the old filters "might
  give false negatives", i.e. a query could silently miss rows. Never done here.

So migrate (``apply_bloom_rebuild``, after every upgrade) schedules a background job while event
chunks still carry the old filters. Each run recompresses ONE such chunk, newest first (the most
read), and does nothing while the database disk guard is trimming. With daily chunks and a run
every few minutes, a 90-day node is done in a few hours; when no chunk is left the job turns
itself off, and the next migrate removes it. Chunks also leave on their own with retention.

Manual equivalent (as the database owner), per chunk::

    SELECT compress_chunk('<chunk>', recompress => true);
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.engine import Connection

from suckerpot_db.extension import parse_version

PROC = "suckerpot_bloom_rebuild"
INTERVAL = "5 minutes"
# The portable hash arrived in 2.24.0; older versions still read the legacy filters.
FIRST_PORTABLE = (2, 24, 0)

# The compressed relation of each chunk (the TimescaleDB 2.24+ catalog).
_LEGACY_CHUNKS = r"""
    SELECT s.relid
    FROM _timescaledb_catalog.compression_settings s
    JOIN timescaledb_information.chunks c
      ON format('%I.%I', c.chunk_schema, c.chunk_name)::regclass = s.relid
    WHERE c.hypertable_schema = 'public' AND c.hypertable_name = 'events'
      AND s.compress_relid IS NOT NULL
      AND EXISTS (SELECT 1 FROM pg_attribute a
                  WHERE a.attrelid = s.compress_relid AND NOT a.attisdropped
                    AND a.attname LIKE '\_ts\_meta\_v2\_bloom1\_%')
"""

_PROCEDURE = rf"""
CREATE OR REPLACE PROCEDURE {PROC}(job_id integer, config jsonb)
LANGUAGE plpgsql AS $$
DECLARE
    ch regclass;
    guard_active boolean := COALESCE(
        (SELECT (value ->> 'active')::boolean FROM system_status WHERE key = 'disk_guard'), false);
BEGIN
    -- Recompressing needs room for one chunk: never while the disk guard is trimming.
    IF guard_active THEN
        RETURN;
    END IF;
    SELECT l.relid INTO ch FROM ({_LEGACY_CHUNKS}) l
    JOIN timescaledb_information.chunks c
      ON format('%I.%I', c.chunk_schema, c.chunk_name)::regclass = l.relid
    ORDER BY c.range_end DESC LIMIT 1;
    IF ch IS NULL THEN
        PERFORM alter_job(job_id, scheduled => false);
        RETURN;
    END IF;
    PERFORM compress_chunk(ch, recompress => true);
    IF EXISTS (SELECT 1 FROM ({_LEGACY_CHUNKS}) l WHERE l.relid = ch) THEN
        -- Not rebuilt in place: the long way (the data is unchanged either way).
        PERFORM decompress_chunk(ch);
        PERFORM compress_chunk(ch);
    END IF;
    IF EXISTS (SELECT 1 FROM ({_LEGACY_CHUNKS}) l WHERE l.relid = ch) THEN
        RAISE WARNING 'suckerpot: could not rebuild the bloom indexes of %, giving up', ch;
        PERFORM alter_job(job_id, scheduled => false);
    END IF;
END
$$
"""  # noqa: S608 - module constants only


def legacy_chunks(conn: Connection) -> int | None:
    """Event chunks whose compressed data still carries the legacy filters.

    None when the extension is older than 2.24 (the old filters are still used) or its catalog
    does not have the expected shape (nothing is done then).
    """
    version = conn.execute(
        text("SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'")
    ).scalar()
    parsed = parse_version(str(version)) if version else None
    if parsed is None or parsed < FIRST_PORTABLE:
        return None
    shape = conn.execute(
        text(
            "SELECT count(*) FROM pg_attribute WHERE NOT attisdropped "
            "AND attrelid = to_regclass('_timescaledb_catalog.compression_settings') "
            "AND attname IN ('relid', 'compress_relid')"
        )
    ).scalar()
    if shape != 2:
        return None
    count = text(f"SELECT count(*) FROM ({_LEGACY_CHUNKS}) l")  # noqa: S608 - constant
    return int(conn.execute(count).scalar() or 0)


def _delete_job(conn: Connection) -> None:
    conn.execute(
        text("SELECT delete_job(job_id) FROM timescaledb_information.jobs WHERE proc_name = :p"),
        {"p": PROC},
    )


def apply_bloom_rebuild(conn: Connection) -> int | None:
    """Schedule the rebuild job while legacy chunks remain, remove it otherwise. Idempotent.

    Returns how many chunks are left to rebuild (None when not applicable).
    """
    left = legacy_chunks(conn)
    _delete_job(conn)
    if not left:
        conn.execute(text(f"DROP PROCEDURE IF EXISTS {PROC}(integer, jsonb)"))
        return left
    conn.execute(text(_PROCEDURE))
    conn.execute(text(f"SELECT add_job('{PROC}', INTERVAL '{INTERVAL}')"))
    return left
