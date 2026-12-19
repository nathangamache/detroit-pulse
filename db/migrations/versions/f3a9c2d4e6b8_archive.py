"""archive: long-term history (docs/archive.md)

Revision ID: f3a9c2d4e6b8
Revises: e1f4a7c9b2d6
Create Date: 2026-12-18

* transcript_chunks.audio_deleted_at: when the nightly prune or the disk guard deleted the
  recording (the row, its transcript and audio_path are kept; the file is gone).
* Indexes for querying any archived window:
  - time: the expression coalesce(captured_at, "timestamp") the API filters on, alone and per
    channel (the old captured_at indexes can't serve it); ts on every other archived table
  - channel/feed: transcript_chunks.feed_id per time; rail_telemetry.channel per time;
    rail_detector_events.channel_id per time; incidents.channel_id per time
  - subdivision: rail_detector_events lower(subdivision) per time (the API matches lower-case names)
  - EOT unit id: rail_telemetry (source, unit_id, ts) for one unit's timeline
  - liveness (component, last_seen); receiver_squelch is already keyed by (component, at, ...)
  - prune: transcript_chunks recordings not deleted yet, by time (partial)
* Full-text search: transcript_chunks.tsv already has a GIN index (websearch_to_tsquery). The
  API also matches substrings (ILIKE), so raw_transcript gets a trigram GIN index (pg_trgm).
* Unique keys for idempotent ingest are already there: transcript_chunks chunk_id (primary key)
  and source_key, and rail_telemetry dedupe_key (packet time, source, unit, data block).

Idempotent (IF NOT EXISTS).
"""
from typing import Sequence, Union

from alembic import op

revision: str = "f3a9c2d4e6b8"
down_revision: Union[str, None] = "e1f4a7c9b2d6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TS = 'coalesce(captured_at, "timestamp")'

INDEXES = [
    ("ix_chunks_ts", "transcript_chunks", f"({_TS} DESC)"),
    ("ix_chunks_channel_ts", "transcript_chunks", f"(channel_id, {_TS} DESC)"),
    ("ix_chunks_feed_ts", "transcript_chunks", f"(feed_id, {_TS} DESC)"),
    ("ix_chunks_audio_unpruned", "transcript_chunks",
     f"({_TS}) WHERE audio_path IS NOT NULL AND audio_deleted_at IS NULL"),
    ("ix_chunks_created", "transcript_chunks", "(created_at)"),
    ("ix_rail_telemetry_channel_ts", "rail_telemetry", "(channel, ts DESC)"),
    ("ix_rail_telemetry_source_unit_ts", "rail_telemetry", "(source, unit_id, ts)"),
    ("ix_rail_detector_channel_ts", "rail_detector_events", "(channel_id, ts DESC)"),
    ("ix_rail_detector_sub_ts", "rail_detector_events", "(lower(subdivision), ts DESC)"),
    ("ix_incidents_last_updated", "incidents", "(last_updated DESC)"),
    ("ix_incidents_channel_opened", "incidents", "(channel_id, opened_at DESC)"),
    ("ix_liveness_component_last_seen", "liveness", "(component, last_seen DESC)"),
]


def upgrade() -> None:
    op.execute("ALTER TABLE transcript_chunks ADD COLUMN IF NOT EXISTS audio_deleted_at timestamptz")
    for name, table, cols in INDEXES:
        op.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {table} {cols}")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.execute("CREATE INDEX IF NOT EXISTS ix_chunks_text_trgm ON transcript_chunks "
               "USING gin (raw_transcript gin_trgm_ops)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_chunks_text_trgm")
    for name, _table, _cols in INDEXES:
        op.execute(f"DROP INDEX IF EXISTS {name}")
    op.execute("ALTER TABLE transcript_chunks DROP COLUMN IF EXISTS audio_deleted_at")
