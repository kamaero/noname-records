"""Перезапуск между моделями и дубль сообщения в очереди не теряют работу редактора."""
import hashlib
import shutil
import wave

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

from app.services import chapter_speech_runs as runs
from app.db import Base
from app.models import ScriptBook, ScriptChapter
from app.config import settings
from app.services.chapter_speech_scope import ScopeExcluded
from app.services.chapter_speech_tables import cache, checks, decisions, reports


@pytest.fixture
def pilot(tmp_path, monkeypatch):
    monkeypatch.setenv("CHAPTER_SPEECH_MODE", "pilot")
    sessions = sessionmaker(sa.create_engine("sqlite:///" + str(tmp_path / "pilot.db")))
    Base.metadata.create_all(sessions.kw["bind"])
    root=tmp_path / "audio"
    root.mkdir()
    (root / "session.sesx").write_text('<sesx><session sampleRate="48000"/></sesx>')
    monkeypatch.setattr(settings,"audio_storage_path",str(root))
    with sessions.begin() as db:
        db.add(ScriptBook(id="book",title="Test",source_filename="test.txt",source_format="txt"))
        db.add(ScriptChapter(id="chapter",book_id="book",chapter_index=1,chapter_title="Test",
                             session_key="session.sesx",session_location="local"))
        for table in (reports, checks, cache, decisions):
            table.create(db.connection())
    src = tmp_path / "source.wav"
    with wave.open(str(src), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", ""))
        stream.writeframes(bytes(32000))
    digest = hashlib.sha256(src.read_bytes()).hexdigest()
    clip = dict(key="clip", role="Голос", actor="Диктор", source_id="take",
                source_name="take.wav", source_in=0., source_out=1., start=7.4,
                source_sha256=digest, text="слово", stress=[])
    snapshot = {"clips": [clip], "missing": []}

    def copy(sessions, chapter, rid, name, target):
        shutil.copyfile(src, target)
        return digest

    return sessions, snapshot, dict(sessions=sessions, signature="fixture", copy_member=copy, notify=False, verify_revision=lambda *a:None)


def state(sessions):
    with sessions() as db:
        return db.execute(sa.select(reports.c.status, reports.c.reason)).one()


def test_retry_preserves_work_of_independent_model(pilot, monkeypatch):
    sessions, snapshot, options = pilot
    with sessions.begin() as db:
        runs.register(db, "chapter", "revision", "SESX", snapshot, queued=True)
        runs.register(db, "chapter", "revision", "SESX", snapshot, queued=False)
    calls = []
    def primary(path):
        calls.append("primary")
        return {"text": "слово", "segments": []}
    def secondary(path):
        calls.append("secondary")
        if calls.count("secondary") == 1:
            raise runs.stt.SpeechSttError("stt_worker_unavailable")
        return "слово"
    monkeypatch.setattr(runs.stt, "recognize_primary", primary)
    monkeypatch.setattr(runs.stt, "recognize_secondary", secondary)
    runs.run_report("revision", **options)
    assert state(sessions) == ("waiting", "stt_worker_unavailable")
    with sessions.begin() as db:
        assert runs.queue_report(db, "chapter", "revision") == 1
    runs.run_report("revision", **options)
    runs.run_report("revision", **options)
    assert calls == ["primary", "secondary", "secondary"]
    assert state(sessions) == ("done", "")


def test_same_audio_new_revision_compares_new_text(pilot):
    sessions, snapshot, options = pilot
    calls = []
    def recognize(path):
        calls.append(path)
        return {"text":"слово", "words":[{"text":"слово","start":0.1,"end":0.5}]}, "слово"
    for rid, text in (("revision-a","слово"), ("revision-b","голос")):
        snapshot["clips"][0]["text"] = text
        with sessions.begin() as db:
            runs.register(db, "chapter", rid, "SESX", snapshot, queued=True)
        runs.run_report(rid, recognize=recognize, **options)
    with sessions() as db:
        import json
        rows = dict(db.execute(sa.select(checks.c.report_id,checks.c.result)).all())
        assert not json.loads(rows["revision-a"])
        assert json.loads(rows["revision-b"])[0]["expected"] == "голос"
    assert len(calls) == 1


def test_seam_uncertainty_remains_partial_and_retryable(pilot):
    sessions, snapshot, options = pilot
    def uncertain(path):
        raise runs.stt.SpeechSttError("stt_seam_uncertain",state="uncertain")
    with sessions.begin() as db:
        runs.register(db, "chapter", "revision", "SESX", snapshot, queued=True)
    runs.run_report("revision", recognize=uncertain, **options)
    assert state(sessions) == ("partial","")
    with sessions.begin() as db:
        assert db.scalar(sa.select(checks.c.reason)) == "stt_seam_uncertain"
        with pytest.raises(ScopeExcluded,match="chapter_not_found"):
            runs.queue_report(db,"other-chapter","revision")
        assert runs.queue_report(db,"chapter","revision")
        assert db.scalar(sa.select(checks.c.reason)) is None


def test_duplicate_job_cannot_claim_active_worker(pilot):
    sessions, snapshot, options = pilot
    with sessions.begin() as db:
        runs.register(db, "chapter", "revision", "SESX", snapshot, queued=True)
        db.execute(reports.update().values(status="running", lease="another", next_at=runs.utcnow_naive()+runs.LEASE))
    runs.run_report("revision", recognize=lambda path: pytest.fail("duplicate"), **options)
    assert state(sessions) == ("running","")


def test_local_automatic_event_skips_paid_narrator_path(monkeypatch):
    from app.services.asr_audit_lifecycle import enqueue_audit, settings
    monkeypatch.setattr(settings,"asr_audit_enabled",True)
    monkeypatch.setenv("CHAPTER_SPEECH_MODE","local")
    assert enqueue_audit("chapter", session_factory=lambda: pytest.fail("paid path reached")) is None


def test_unsupported_public_book_language_never_sends_audio_to_russian_models(pilot):
    sessions, snapshot, options = pilot
    snapshot["language"] = "en"
    with sessions.begin() as db:
        runs.register(db, "chapter", "revision", "SESX", snapshot, queued=True)
    runs.run_report("revision", recognize=lambda path: pytest.fail("unsupported model call"), **options)
    assert state(sessions) == ("partial", "")
    with sessions() as db:
        assert db.scalar(sa.select(checks.c.reason)) == "unsupported_local_audit_language"
