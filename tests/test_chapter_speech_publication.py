"""Обычная рабочая сборка публикует локальный отчёт без платного аудита."""
import importlib.util
import json
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.models import ScriptChapter
from app.services.chapter_assembly import archive_pending_chapters
from app.services.chapter_speech_media import copy_member, prepare_current
from app.services.chapter_speech_tables import reports
from tests.test_narrator_automatic_assembly import studio


@pytest.fixture
def published_studio(studio):
    with studio[0].begin() as db:
        reports.metadata.create_all(db.connection())
    return studio


def test_normal_local_and_nas_publication_captures_current_audio_once(published_studio, monkeypatch, tmp_path):
    monkeypatch.setenv("CHAPTER_SPEECH_MODE", "local")
    sessions, local, nas, paid = published_studio
    with sessions() as db:
        assert archive_pending_chapters(db)["archived"] == 1
        row = db.execute(select(reports)).mappings().one()
        report_id = row["id"]
        snapshot = json.loads(row["snapshot"])
        assert row["status"] == "queued"
        assert snapshot["clips"] and snapshot["missing"]
        assert snapshot["publication"]["location"] in {"local", "nas"}
        assert archive_pending_chapters(db)["archived"] == 0
        assert db.execute(select(reports.c.id)).scalars().all() == [report_id]
        db.commit()
    assert paid == []
    clip = snapshot["clips"][0]
    path = tmp_path / "copied"
    assert copy_member(sessions, "assembly-chapter", report_id, clip["source_name"], path) == clip["source_sha256"]
    assert path.read_bytes() == b"synthetic audio content"
    with pytest.raises(ValueError, match="revision_missing"):
        copy_member(sessions, "other-chapter", report_id, clip["source_name"], tmp_path / "foreign")
    with pytest.raises(ValueError, match="source_not_registered"):
        copy_member(sessions, "assembly-chapter", report_id, "../../outside", tmp_path / "outside")


def test_pilot_keeps_old_paid_gate_and_never_queues_local_automatically(published_studio, monkeypatch):
    monkeypatch.setenv("CHAPTER_SPEECH_MODE", "pilot")
    sessions, _, _, paid = published_studio
    with sessions() as db:
        assert archive_pending_chapters(db)["archived"] == 1
        row = db.execute(select(reports)).mappings().one()
        assert row["status"] == "available"
    assert len(paid) == 1


def test_changed_or_symlinked_media_is_not_silently_recognized(published_studio, monkeypatch, tmp_path):
    monkeypatch.setenv("CHAPTER_SPEECH_MODE", "local")
    sessions, local, nas, _ = published_studio
    with sessions() as db:
        archive_pending_chapters(db)
        row = db.execute(select(reports)).mappings().one()
        snapshot = json.loads(row["snapshot"])
    publication = snapshot["publication"]
    root = nas if publication["location"] == "nas" else local
    name = snapshot["clips"][0]["source_name"]
    original = root / Path(publication["key"]).parent / name
    saved = original.read_bytes()
    original.write_bytes(b"x" * len(saved))
    with pytest.raises(ValueError, match="source_changed"):
        copy_member(sessions, "assembly-chapter", row["id"], name, tmp_path / "changed")
    original.unlink()
    original.symlink_to(local / "narrator.wav")
    with pytest.raises(OSError):
        copy_member(sessions, "assembly-chapter", row["id"], name, tmp_path / "symlink")


def test_manual_pilot_registers_existing_normal_session_with_current_reference(published_studio, monkeypatch):
    monkeypatch.setenv("CHAPTER_SPEECH_MODE", "off")
    sessions, _, _, _ = published_studio
    with sessions() as db:
        archive_pending_chapters(db)
    monkeypatch.setenv("CHAPTER_SPEECH_MODE", "pilot")
    report_id = prepare_current(sessions, "assembly-chapter")
    assert report_id == prepare_current(sessions, "assembly-chapter")
    with sessions() as db:
        row = db.execute(select(reports)).mappings().one()
        snapshot = json.loads(row["snapshot"])
        assert snapshot["reference_origin"] == "current_reader_for_verified_export"
        assert snapshot["clips"] and row["status"] == "available"


def test_public_migration_is_independent_and_idempotent(tmp_path):
    import sqlalchemy as sa
    path = Path(__file__).parents[1] / "alembic/versions/0073_chapter_speech_audit.py"
    spec = importlib.util.spec_from_file_location("speech_public_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.down_revision == "0072_recording_due_asap"
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            migration.upgrade()
        assert "chapter_speech_reports" in sa.inspect(connection).get_table_names()
    engine.dispose()
