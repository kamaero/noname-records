"""Отчёты привязаны к сохранённой ревизии главы."""
from alembic import op
from app.services.chapter_speech_tables import reports, checks, cache, decisions

revision = "0073_chapter_speech_audit"
down_revision = "0072_recording_due_asap"
branch_labels = None
depends_on = None

def upgrade():
    for table in (reports, checks, cache, decisions):
        table.create(op.get_bind(), checkfirst=True)

def downgrade():
    for table in (decisions, cache, checks, reports):
        table.drop(op.get_bind(), checkfirst=True)
