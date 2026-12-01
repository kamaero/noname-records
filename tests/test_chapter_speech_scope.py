"""Сданная глава останавливает все новые аудиты, но не стирает уже полученное."""
import json
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from app.models import ScriptBook, ScriptChapter
from app.services.chapter_speech_scope import exclusion_reason, ScopeExcluded
from app.services import chapter_speech_runs as runs
from app.services.chapter_speech_tables import reports, checks, cache, decisions
from tests.test_chapter_speech_runs import pilot, state
from tests.test_chapter_speech_api import studio, BASE


@pytest.mark.parametrize("field,reason", [("released_at", "chapter_released"), ("voiced_at", "book_voiced")])
def test_scope_blocks_api_start_and_keeps_history(studio, field, reason):
    client, sessions, _, _ = studio
    with sessions.begin() as db:
        item = db.get(ScriptBook, "book") if field == "voiced_at" else db.get(ScriptChapter, "chapter-a")
        setattr(item, field, runs.utcnow_naive())
    listing = client.get(BASE).json()
    assert listing["enabled"] is False and listing["scope_reason"] == reason
    assert listing["exports"] == [] and [r["id"] for r in listing["reports"]] == ["revision-a"]
    assert client.post(BASE, json={"export_id": "revision-a"}).status_code == 409
    assert client.get(BASE + "/revision-a").status_code == 200
    assert client.get(BASE + "/revision-a/markers?format=audition").status_code == 200


def test_delivery_to_mixing_does_not_exclude_audit_but_no_session_does(pilot):
    sessions, _, _ = pilot
    with sessions.begin() as db:
        chapter = db.get(ScriptChapter, "chapter")
        chapter.delivered_at = runs.utcnow_naive()
        db.flush()
        assert exclusion_reason(db, "chapter") == ""
        chapter.session_key = ""
        chapter.session_archived_at = runs.utcnow_naive()
        chapter.audit_assembly_fingerprint = "metadata-is-not-a-project"
        db.flush()
        assert exclusion_reason(db, "chapter") == "session_not_assembled"
        assert exclusion_reason(db, "missing") == "chapter_not_found"


def test_automatic_registration_and_manual_retry_do_not_bypass_release(pilot):
    sessions, snapshot, _ = pilot
    with sessions.begin() as db:
        runs.register(db, "chapter", "revision", "SESX", snapshot, queued=True)
        db.get(ScriptChapter, "chapter").released_at = runs.utcnow_naive()
        db.flush()
        assert runs.register(db, "chapter", "other", "SESX", snapshot, queued=True) is False
        with pytest.raises(ScopeExcluded):
            runs.queue_report(db, "chapter", "revision")
        assert db.scalar(sa.select(sa.func.count()).select_from(reports)) == 1


def test_release_between_models_retains_primary_and_prevents_secondary_and_notice(pilot, monkeypatch):
    sessions, snapshot, options = pilot
    with sessions.begin() as db:
        runs.register(db, "chapter", "revision", "SESX", snapshot, queued=True)
    def primary(path):
        with sessions.begin() as db:
            db.get(ScriptChapter, "chapter").released_at = runs.utcnow_naive()
        return {"text": "слово", "segments": []}
    monkeypatch.setattr(runs.stt, "recognize_primary", primary)
    monkeypatch.setattr(runs.stt, "recognize_secondary", lambda path: pytest.fail("secondary after release"))
    runs.run_report("revision", **options)
    assert state(sessions) == ("excluded", "chapter_released")
    with sessions() as db:
        assert db.scalar(sa.select(sa.func.count()).select_from(cache)) == 1


def test_dispatch_skips_released_and_continues_other_eligible_chapter(pilot, monkeypatch):
    from app import redis_client
    sessions, snapshot, _ = pilot
    with sessions.begin() as db:
        runs.register(db, "chapter", "released", "SESX", snapshot, queued=True)
        db.get(ScriptChapter, "chapter").released_at = runs.utcnow_naive()
        db.add(ScriptChapter(id="active", book_id="book", chapter_index=2,
                            chapter_title="Active", session_key="session.sesx", session_location="local"))
        db.flush()
        runs.register(db, "active", "ready", "SESX", snapshot, queued=True)
    sent = []
    monkeypatch.setattr(redis_client, "queue_low", SimpleNamespace(enqueue=lambda *a, **k: sent.append(a)))
    runs.dispatch_due(sessions)
    assert len(sent) == 1 and sent[0][1] == "ready"
    with sessions() as db:
        assert dict(db.execute(sa.select(reports.c.id, reports.c.status)).all()) == {"released": "excluded", "ready": "dispatched"}


def test_scope_requires_real_session_even_with_forged_assembly_metadata(pilot):
    from app.config import settings
    from pathlib import Path
    sessions,_,_=pilot
    with sessions.begin() as db:
        chapter=db.get(ScriptChapter,"chapter")
        chapter.session_archived_at=runs.utcnow_naive()
        chapter.audit_assembly_fingerprint="claimed"
        Path(settings.audio_storage_path,"session.sesx").write_text("not an Audition project")
        assert exclusion_reason(db,"chapter") == "session_not_assembled"


def test_registered_publication_is_verified_instead_of_trusting_database_flags(pilot):
    from app.config import settings
    from pathlib import Path
    sessions,snapshot,_=pilot
    snapshot["publication"]={"key":"session.sesx","location":"local"}
    with sessions.begin() as db:
        runs.register(db,"chapter","revision","SESX",snapshot,queued=False)
        db.get(ScriptChapter,"chapter").session_key=""
        db.flush()
        assert exclusion_reason(db,"chapter") == ""
        Path(settings.audio_storage_path,"session.sesx").unlink()
        assert exclusion_reason(db,"chapter") == "session_not_assembled"


@pytest.mark.parametrize("location",["local","nas"])
def test_actual_local_or_nas_sesx_allows_active_chapter_and_rejects_symlink(pilot,tmp_path,monkeypatch,location):
    from app.config import settings
    from app.services import nas_health
    sessions,_,_=pilot
    root=tmp_path / (location+"-projects")
    root.mkdir()
    monkeypatch.setattr(settings,"audio_storage_path" if location=="local" else "audio_nas_path",str(root))
    monkeypatch.setattr(nas_health,"nas_online",lambda:True)
    project=root / "real.sesx"
    project.write_text('<sesx><session sampleRate="48000"/></sesx>')
    with sessions.begin() as db:
        chapter=db.get(ScriptChapter,"chapter")
        chapter.session_key="real.sesx"
        chapter.session_location=location
        db.flush()
        assert exclusion_reason(db,"chapter") == ""
        project.rename(root / "original.sesx")
        project.symlink_to(root / "original.sesx")
        assert exclusion_reason(db,"chapter") == "session_not_assembled"


def test_reopening_does_not_restart_excluded_report_until_explicit_retry(pilot,monkeypatch):
    from app import redis_client
    sessions,snapshot,options=pilot
    with sessions.begin() as db:
        runs.register(db,"chapter","revision","SESX",snapshot,queued=True)
        db.get(ScriptChapter,"chapter").released_at=runs.utcnow_naive()
    runs.run_report("revision",recognize=lambda *a:pytest.fail("recognition after release"),**options)
    assert state(sessions)==("excluded","chapter_released")
    with sessions.begin() as db:
        db.get(ScriptChapter,"chapter").released_at=None
    monkeypatch.setattr(redis_client,"queue_low",SimpleNamespace(enqueue=lambda *a,**kw:pytest.fail("automatic revival")))
    runs.dispatch_due(sessions)
    runs.run_report("revision",recognize=lambda *a:pytest.fail("implicit revival"),**options)
    assert state(sessions)==("excluded","chapter_released")
    with sessions.begin() as db:
        assert runs.queue_report(db,"chapter","revision") == 1
    assert state(sessions)==("queued","")


def test_xml_entities_and_offline_nas_cannot_prove_assembled_project(pilot,monkeypatch):
    from pathlib import Path
    from app.config import settings
    from app.services import nas_health
    sessions,_,_=pilot
    Path(settings.audio_storage_path,"session.sesx").write_text('<!DOCTYPE sesx [<!ENTITY x SYSTEM "file:///etc/passwd">]><sesx>&x;</sesx>')
    with sessions.begin() as db:
        assert exclusion_reason(db,"chapter") == "session_not_assembled"
        chapter=db.get(ScriptChapter,"chapter")
        chapter.session_location="nas"
        db.flush()
        monkeypatch.setattr(nas_health,"nas_online",lambda:False)
        assert exclusion_reason(db,"chapter") == "session_not_assembled"


def test_saved_report_cannot_start_models_if_revision_is_unavailable(pilot):
    sessions,snapshot,options=pilot
    with sessions.begin() as db:
        runs.register(db,"chapter","revision","SESX",snapshot,queued=True)
    def unavailable(*a):
        raise ValueError("session changed")
    options["verify_revision"]=unavailable
    runs.run_report("revision",recognize=lambda *a:pytest.fail("unverified revision"),**options)
    assert state(sessions)==("waiting","revision_unavailable")
