"""asr_confidence: Whisper's own confidence per transmission (transcript_chunks.asr_avg_logprob)

Revision ID: e1f4a7c9b2d6
Revises: d8b3f6a1c2e4
Create Date: 2026-12-01

The duration-weighted mean of faster-whisper's per-segment avg_logprob. NULL for rows
transcribed before this column existed and for empty transcripts. /v1 marks a transcript
low_confidence when it is below WHISPER_LOW_CONFIDENCE_LOGPROB. Idempotent.
"""
from typing import Sequence, Union

from alembic import op

revision: str = "e1f4a7c9b2d6"
down_revision: Union[str, None] = "d8b3f6a1c2e4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TABLE transcript_chunks ADD COLUMN IF NOT EXISTS asr_avg_logprob real")


def downgrade() -> None:
    op.execute("ALTER TABLE transcript_chunks DROP COLUMN IF EXISTS asr_avg_logprob")
