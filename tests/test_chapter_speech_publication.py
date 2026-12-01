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


def test_actual_revision_verification_precedes_cached_or_new_recognition(published_studio,monkeypatch):
    from app.services import chapter_speech_media as media, chapter_speech_runs as runs
    from app.services.chapter_speech_tables import checks
    monkeypatch.setenv("CHAPTER_SPEECH_MODE","local")
    sessions,local,nas,_=published_studio
    with sessions() as db:
        archive_pending_chapters(db)
        row=db.execute(select(reports)).mappings().one()
        report_id=row["id"]
        snapshot=json.loads(row["snapshot"])
        db.execute(checks.insert().values(report_id=report_id,clip_key=snapshot["clips"][0]["key"],result="[]",reason=""))
        db.commit()
    media.verify_saved_revision(sessions,"assembly-chapter",report_id,snapshot)
    publication=snapshot["publication"]
    root=nas if publication["location"] == "nas" else local
    project=root / publication["key"]
    project.write_bytes(project.read_bytes()+b"\n")
    with pytest.raises(ValueError,match="revision_unavailable"):
        media.verify_saved_revision(sessions,"assembly-chapter",report_id,snapshot)
    runs.run_report(report_id,sessions=sessions,signature="fixture",notify=False,
                    recognize=lambda *a:pytest.fail("changed revision reached models"))
    with sessions() as db:
        state=db.execute(select(reports.c.status,reports.c.reason).where(reports.c.id==report_id)).one()
        assert state == ("waiting","revision_unavailable")
        assert db.execute(select(checks)).one().clip_key == snapshot["clips"][0]["key"]


def test_released_chapter_does_not_build_or_enqueue_new_snapshot(published_studio,monkeypatch):
    from app.services import chapter_speech_media as media
    from app.time_utils import utcnow_naive
    sessions,_,_,_=published_studio
    monkeypatch.setenv("CHAPTER_SPEECH_MODE","local")
    with sessions() as db:
        db.get(ScriptChapter,"assembly-chapter").released_at=utcnow_naive()
        db.commit()
        monkeypatch.setattr(media,"build_snapshot",lambda *a,**kw:pytest.fail("released snapshot"))
        assert archive_pending_chapters(db)["archived"] == 1
        assert db.execute(select(reports)).first() is None


def test_latest_registered_project_never_falls_back_to_intact_older_revision(published_studio,monkeypatch):
    from app.services import chapter_speech_media as media
    from app.services.chapter_speech_scope import exclusion_reason
    from app.time_utils import utcnow_naive
    from datetime import timedelta
    from pathlib import PurePosixPath
    sessions,local,nas,_=published_studio
    monkeypatch.setenv("CHAPTER_SPEECH_MODE","local")
    with sessions() as db:
        archive_pending_chapters(db)
        row=db.execute(select(reports)).mappings().one()
        snapshot=json.loads(row["snapshot"])
    publication=snapshot["publication"]
    root=nas if publication["location"] == "nas" else local
    old_project=root / publication["key"]
    new_key=str(PurePosixPath(publication["key"]).with_name("newer.sesx"))
    new_project=root / new_key
    new_project.write_bytes(old_project.read_bytes())
    newer=json.loads(json.dumps(snapshot))
    newer["publication"].update(key=new_key,session_name="newer.sesx")
    with new_project.open("rb") as source:
        newer["publication"]["files"]["newer.sesx"]=media._receipt(source)
    with sessions.begin() as db:
        db.get(ScriptChapter,"assembly-chapter").session_key=new_key
        db.execute(reports.insert().values(id="newer",chapter_id="assembly-chapter",label="Newer",snapshot=json.dumps(newer),
            status="available",reason="",lease="",next_at=utcnow_naive(),created_at=utcnow_naive()+timedelta(minutes=1)))
    media.verify_latest_session(sessions,"assembly-chapter")
    new_project.unlink()
    assert old_project.is_file()
    for required in (True,False):
        with pytest.raises(ValueError):
            media.verify_latest_session(sessions,"assembly-chapter",required=required)
    with sessions() as db:
        assert exclusion_reason(db,"assembly-chapter") == "session_not_assembled"


def test_paid_worker_checks_registered_revision_even_when_its_mode_is_off(published_studio,monkeypatch):
    from app import worker_tasks
    from app.services import asr_audit,asr_audit_lifecycle as lifecycle
    sessions,local,nas,queued=published_studio
    monkeypatch.setenv("CHAPTER_SPEECH_MODE","pilot")
    with sessions() as db:
        archive_pending_chapters(db)
        row=db.execute(select(reports)).mappings().one()
        snapshot=json.loads(row["snapshot"])
    assert queued
    publication=snapshot["publication"]
    root=nas if publication["location"] == "nas" else local
    project=root / publication["key"]
    project.write_bytes(project.read_bytes()+b"\n")
    monkeypatch.setenv("CHAPTER_SPEECH_MODE","off")
    monkeypatch.setattr(worker_tasks,"SessionLocal",sessions)
    monkeypatch.setattr(asr_audit,"run_asr_audit",lambda *a,**kw:pytest.fail("changed registered revision paid"))
    worker_tasks.perform_asr_audit_task(**queued[0])
    from app.models import BackgroundRun
    with sessions() as db:
        run=db.query(BackgroundRun).one()
        meta=json.loads(run.meta_json)
        assert run.status == "skipped" and meta["payment_state"] == "not_started"
        assert meta["skip_reason"] == "session_revision_unavailable"
