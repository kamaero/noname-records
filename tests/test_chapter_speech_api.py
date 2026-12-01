"""Чужая роль и старая cookie не открывают приватные реплики и редакторские метки."""
import hashlib
import io
import json
import wave

from fastapi.testclient import TestClient
import pytest
import sqlalchemy as sa
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import session_serializer
from app.db import Base
from app.main import app
from app.models import ScriptBook, ScriptChapter, User, UserRole
from app.services import chapter_speech_runs as runs
from app.services.audition_session import SessionClip, SessionTrack, build_session_xml
from app.services.chapter_speech_tables import reports, checks, decisions
from app.v2 import chapter_speech_api as api

BASE = "/api/v2/chapters/chapter-a/speech-reports"


def _login(client, uid="owner", roles=None):
    client.cookies.clear()
    client.cookies.set("session", session_serializer.dumps({"uid": uid, "sub": uid, "roles": roles or ["admin"]}))


@pytest.fixture()
def studio(monkeypatch, tmp_path):
    from app.config import settings
    root=tmp_path / "audio"
    root.mkdir()
    (root / "session.sesx").write_text('<sesx><session sampleRate="48000"/></sesx>')
    monkeypatch.setattr(settings,"audio_storage_path",str(root))
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    reports.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(api, "SessionLocal", factory)
    monkeypatch.setenv("CHAPTER_SPEECH_MODE", "pilot")
    monkeypatch.setattr(api.media, "list_exports", lambda db, cid: [{"id": "revision-a", "label": "Глава 1 · версия 1"}])
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        audio.writeframes(b"\x01\0" * 32000)
    content = buffer.getvalue()
    digest = hashlib.sha256(content).hexdigest()
    clips = [dict(key="clip-a", role="Рассказчик", actor="Исполнитель", source_id="source-a",
                  source_name="media/first.wav", source_sha256=digest, source_in=.25, source_out=1.25,
                  start=10., text="Древо росло.", stress=[]),
             dict(key="clip-b", role="Герой", actor="Другой исполнитель", source_id="source-b",
                  source_name="media/second.wav", source_sha256=digest, source_in=1., source_out=2.,
                  start=20., text="Погасли фа́келы.", stress=[])]
    snapshot = dict(schema_version=1, book_id="book", chapter_id="chapter-a", session_sha256="a" * 64,
                    clips=clips, missing=[])
    outcomes = [dict(id="finding-a", kind="lexical", status="confirmed", expected="древо", heard="дерево",
                     note="Обе модели согласны.", start=.2, end=.4,
                     evidence={"independent_agreement": True}),
                dict(id="finding-b", kind="stress", status="review", expected="фа́келы", heard="",
                     note="Нужно прослушать.", start=.1, end=.3,
                     evidence={"reference": {"form": "фа́келы", "source": "reader", "conflict": False}})]
    with factory.begin() as db:
        db.add(ScriptBook(id="book", title="Проверочная книга", source_filename="book.txt", source_format="txt"))
        for cid in ("chapter-a", "chapter-b"):
            db.add(ScriptChapter(id=cid, book_id="book", chapter_index=1 if cid.endswith("a") else 2, chapter_title=cid, session_key="session.sesx", session_location="local"))
        for uid, role in [("owner", "admin"), ("dictor", "dictor"), ("author", "author"), ("agent", "agent"), ("inactive", "admin")]:
            db.add(User(id=uid, login=uid, password_hash="unused", is_active="false" if uid == "inactive" else "true"))
            db.add(UserRole(user_id=uid, role=role))
        runs.register(db, "chapter-a", "revision-a", "Глава 1 · версия 1", snapshot, queued=False)
        runs.register(db, "chapter-b", "revision-b", "Другая глава", dict(snapshot, chapter_id="chapter-b"), queued=False)
        for clip, finding in zip(clips, outcomes):
            db.execute(checks.insert().values(report_id="revision-a", clip_key=clip["key"], result=json.dumps([finding]), reason=""))
    client = TestClient(app)
    _login(client)
    yield client, factory, snapshot, content
    client.close()
    engine.dispose()


@pytest.mark.parametrize("uid", ["dictor", "author", "agent", "inactive", "unknown"])
def test_forged_admin_cookie_does_not_replace_current_database_role(studio, uid):
    client, _, _, _ = studio
    _login(client, uid)
    for suffix in ("", "/revision-a", "/revision-a/markers?format=audition", "/revision-a/audio/clip-a"):
        assert client.get(BASE + suffix).status_code == 403
    assert client.post(BASE, json={"export_id": "revision-a"}).status_code == 403
    assert client.post(BASE + "/revision-a/decisions", json={"id": "finding-a", "state": "confirm", "selected": False}).status_code == 403
    assert client.post(BASE + "/revision-a/remap", files={"file": ("session.sesx", b"<sesx/>")}).status_code == 403


def test_session_and_chapter_scope_are_required(studio):
    client, _, _, _ = studio
    client.cookies.clear()
    assert client.get(BASE).status_code == 401
    _login(client)
    assert client.get(BASE + "/revision-b").status_code == 404
    assert client.get(BASE + "/revision-b/markers?format=audition").status_code == 404
    result = client.get(BASE)
    assert result.status_code == 200 and result.json()["enabled"] is True
    assert [row["id"] for row in result.json()["reports"]] == ["revision-a"]
    assert "no-store" in result.headers["cache-control"]


def test_model_agreement_does_not_enter_confirmed_exports_without_editor(studio):
    client, factory, _, _ = studio
    report = client.get(BASE + "/revision-a").json()
    assert report["findings"][0]["status"] == "confirmed"
    assert all(row["confirmed"] == 0 for row in report["coverage"])
    assert len(client.get(BASE + "/revision-a/markers?format=audition").text.splitlines()) == 1
    assert client.get(BASE + "/revision-a/markers?format=audacity&source_id=source-a").content == b""
    for state, selected in (("review", True), ("confirm", True)):
        response = client.post(BASE + "/revision-a/decisions", json={"id": "finding-a", "state": state, "selected": selected})
        assert response.status_code == 200
    report = client.get(BASE + "/revision-a").json()
    assert sum(row["confirmed"] for row in report["coverage"]) == 1
    finding = next(f for f in report["findings"] if f["id"] == "finding-a")
    assert finding["project_start"] == 10.2 and finding["source_start"] == .45
    with factory() as db:
        assert db.scalar(sa.select(sa.func.count()).select_from(decisions)) == 1


def test_project_and_source_exports_use_different_coordinates_and_selection(studio):
    client, _, _, _ = studio
    client.post(BASE + "/revision-a/decisions", json={"id": "finding-a", "state": "review", "selected": True})
    assert len(client.get(BASE + "/revision-a/markers?format=audition").text.splitlines()) == 1
    project = client.get(BASE + "/revision-a/markers?format=audition&selected=true")
    assert "0:10.200" in project.text and "древо" in project.text
    assert "no-store" in project.headers["cache-control"] and "revision-a" in project.headers["content-disposition"]
    source = client.get(BASE + "/revision-a/markers?format=audacity&source_id=source-a&selected=true")
    assert source.text.startswith("0.450000\t0.650000\t")
    assert "first" in source.headers["content-disposition"]
    assert client.get(BASE + "/revision-a/markers?format=audacity&source_id=source-b&selected=true").content == b""
    assert client.get(BASE + "/revision-a/markers?format=audacity&source_id=other").status_code == 404


def test_current_reference_conflict_cannot_be_confirmed_or_selected(studio):
    client, factory, _, _ = studio
    with factory.begin() as db:
        row = db.execute(sa.select(checks).where(checks.c.clip_key == "clip-b")).mappings().one()
        payload = json.loads(row["result"])
        payload[0]["evidence"]["reference"]["conflict"] = True
        db.execute(checks.update().where(checks.c.clip_key == "clip-b").values(result=json.dumps(payload)))
    for state, selected in (("confirm", False), ("review", True)):
        assert client.post(BASE + "/revision-a/decisions", json={"id": "finding-b", "state": state, "selected": selected}).status_code == 409
    assert client.post(BASE + "/revision-a/decisions", json={"id": "finding-b", "state": "dismiss", "selected": False}).status_code == 200


def test_repeat_start_preserves_report_identity_and_paid_calls_are_absent(studio, monkeypatch):
    client, factory, _, _ = studio
    monkeypatch.setattr(api.media, "prepare_saved", lambda *args: pytest.fail("registered report must resume"))
    for _ in range(2):
        response = client.post(BASE, json={"export_id": "revision-a"})
        assert response.status_code == 202 and response.json() == {"id": "revision-a"}
    with factory() as db:
        assert db.scalar(sa.select(sa.func.count()).select_from(reports).where(reports.c.chapter_id == "chapter-a")) == 1
        assert db.scalar(sa.select(reports.c.status).where(reports.c.id == "revision-a")) == "queued"
        assert db.scalar(sa.select(sa.func.count()).select_from(checks).where(checks.c.report_id == "revision-a")) == 2
    monkeypatch.setenv("CHAPTER_SPEECH_MODE", "off")
    assert client.post(BASE, json={"export_id": "revision-a"}).status_code == 503
    assert client.get(BASE + "/revision-a").status_code == 200


def test_audio_is_bounded_and_rechecks_access_before_response(studio, monkeypatch):
    client, factory, _, content = studio
    calls = []
    def copy(sessions, chapter, revision, name, target):
        calls.append((chapter, revision, name))
        target.write_bytes(content)
        return hashlib.sha256(content).hexdigest()
    monkeypatch.setattr(api.media, "copy_member", copy)
    response = client.get(BASE + "/revision-a/audio/clip-a")
    assert response.status_code == 200 and response.headers["content-type"] == "audio/wav"
    with wave.open(io.BytesIO(response.content)) as wav:
        assert wav.getnframes() == 16000
    assert calls == [("chapter-a", "revision-a", "media/first.wav")]
    assert client.get(BASE + "/revision-a/audio/unknown").status_code == 404
    def revoke(*args):
        result = copy(*args)
        with factory.begin() as db:
            db.execute(sa.delete(UserRole).where(UserRole.user_id == "owner"))
        return result
    monkeypatch.setattr(api.media, "copy_member", revoke)
    assert client.get(BASE + "/revision-a/audio/clip-a").status_code == 403


def test_owner_sesx_move_changes_project_markers_and_keeps_source_markers(studio):
    client, _, snapshot, _ = studio
    client.post(BASE + "/revision-a/decisions", json={"id": "finding-a", "state": "confirm", "selected": False})
    clip = snapshot["clips"][0]
    xml = build_session_xml(title="Edited", sample_rate=16000, tracks=[SessionTrack("Рассказчик", [SessionClip(
        name="replica", path=clip["source_name"], relative=clip["source_name"], start=100,
        source_in=clip["source_in"], source_out=clip["source_out"])])])
    response = client.post(BASE + "/revision-a/remap", files={"file": ("Edited.sesx", xml.encode())})
    assert response.status_code == 200 and "1:40.200" in response.text
    assert "0:10.200" not in response.text
    assert client.get(BASE + "/revision-a/markers?format=audacity&source_id=source-a").text.startswith("0.450000")
    malicious = b'<!DOCTYPE sesx [<!ENTITY x SYSTEM "file:///etc/passwd">]><sesx>&x;</sesx>'
    assert client.post(BASE + "/revision-a/remap", files={"file": ("bad.sesx", malicious)}).status_code == 422


def test_finding_audio_window_is_bounded_to_its_original_clip(studio, monkeypatch):
    client, factory, snapshot, content = studio
    with factory.begin() as db:
        changed = dict(snapshot)
        changed["clips"] = [dict(snapshot["clips"][0], source_in=5., source_out=15.)]
        db.execute(reports.update().where(reports.c.id == "revision-a").values(snapshot=json.dumps(changed)))
        finding = dict(id="short",kind="stress",status="review",expected="sample",heard="",note="",start=3.,end=3.5,evidence={})
        db.execute(checks.update().where(checks.c.clip_key == "clip-a").values(result=json.dumps([finding])))
    def copy(sessions, chapter, revision, name, target):
        target.write_bytes(content)
        return hashlib.sha256(content).hexdigest()
    bounds=[]
    def cut(source, target, left, right):
        bounds.append((left,right))
        target.write_bytes(content)
    monkeypatch.setattr(api.media,"copy_member",copy)
    monkeypatch.setattr(api.media,"cut",cut)
    assert client.get(BASE + "/revision-a/audio/clip-a?finding=short").status_code == 200
    assert bounds == [(7.,9.5)]
    assert client.get(BASE + "/revision-a/audio/clip-a?finding=unknown").status_code == 404
    assert client.get(BASE + "/revision-a/audio/clip-b?finding=short").status_code == 404
