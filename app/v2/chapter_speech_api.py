"""Редактору доступны вырезки и метки только из зарегистрированной ревизии главы."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from urllib.parse import quote
from xml.etree.ElementTree import ParseError

import sqlalchemy as sa
from defusedxml.common import DefusedXmlException
from fastapi import APIRouter, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.dialects.sqlite import insert
from starlette.background import BackgroundTask

from app.auth import is_authenticated, session_payload
from app.db import SessionLocal
from app.models import User, UserRole
from app.services import chapter_speech_media as media, chapter_speech_runs as runs
from app.services.chapter_speech_report import get_row, markers, view
from app.services.chapter_speech_snapshot import remap_snapshot
from app.services.chapter_speech_tables import reports, decisions
from app.services.chapter_speech_scope import exclusion_reason, ScopeExcluded
from app.time_utils import utcnow_naive

router = APIRouter(prefix="/api/v2/chapters/{chapter_id}/speech-reports")
PRIVATE = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


def _owner(request, db):
    if not is_authenticated(request):
        raise HTTPException(401)
    uid = str(session_payload(request).get("uid") or "")
    user = db.get(User, uid)
    if not user or str(user.is_active).lower() != "true" or not db.scalar(
            sa.select(UserRole.id).where(UserRole.user_id == uid, UserRole.role == "admin").limit(1)):
        raise HTTPException(403)
    return uid


def _row(db, chapter_id, rid):
    if not sa.inspect(db.connection()).has_table(reports.name):
        raise HTTPException(404)
    row = get_row(db, chapter_id, rid)
    if row is None:
        raise HTTPException(404)
    return row


class Start(BaseModel):
    export_id: str = Field(min_length=1, max_length=36)


class Decision(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    state: Literal["confirm","accept","dismiss","review"]
    selected: bool


@router.get("")
def index(request: Request, response: Response, chapter_id: str):
    response.headers.update(PRIVATE)
    with SessionLocal() as db:
        _owner(request, db)
        ready = sa.inspect(db.connection()).has_table(reports.name)
        scope_reason = exclusion_reason(db, chapter_id)
        enabled = ready and runs.mode() in ("pilot", "local") and not scope_reason
        history = db.execute(sa.select(reports.c.id, reports.c.label, reports.c.status,
            reports.c.reason, reports.c.created_at).where(reports.c.chapter_id == chapter_id)
            .order_by(reports.c.created_at.desc())).mappings().all() if ready else []
        return dict(enabled=enabled, scope_reason=scope_reason, reports=history, exports=media.list_exports(db, chapter_id) if enabled else [])


@router.post("", status_code=202)
def start(request: Request, chapter_id: str, body: Start):
    report_id = body.export_id
    with SessionLocal() as db:
        _owner(request, db)
        if runs.mode() not in ("pilot","local") or not sa.inspect(db.connection()).has_table(reports.name):
            raise HTTPException(503, "speech_disabled")
        reason = exclusion_reason(db, chapter_id)
        if reason:
            raise HTTPException(409, reason)
        existing = get_row(db, chapter_id, report_id)
    if existing is None:
        try:
            report_id = media.prepare_saved(SessionLocal, chapter_id, body.export_id)
        except Exception as exc:
            raise HTTPException(409, "revision_unavailable") from exc
    with SessionLocal.begin() as db:
        _owner(request, db)
        _row(db, chapter_id, report_id)
        try:
            runs.queue_report(db, chapter_id, report_id)
        except ScopeExcluded as exc:
            raise HTTPException(409, exc.reason) from exc
    # Постановку в RQ забирает постоянный диспетчер, в том числе после потери HTTP-ответа.
    return {"id": report_id}


@router.get("/{rid}")
def detail(request: Request, response: Response, chapter_id: str, rid: str):
    response.headers.update(PRIVATE)
    with SessionLocal() as db:
        _owner(request, db)
        return view(db, _row(db, chapter_id, rid))


@router.post("/{rid}/decisions")
def decide(request: Request, chapter_id: str, rid: str, body: Decision):
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        uid = _owner(request, db)
        report = view(db, _row(db, chapter_id, rid))
        finding = next((f for f in report["findings"] if f["id"] == body.id), None)
        if finding is None:
            raise HTTPException(404)
        evidence = finding.get("evidence") or {}
        references = [evidence, *evidence.get("stress_checks", [])]
        if any(e.get("reference", {}).get("conflict") for e in references) and (body.selected or body.state == "confirm"):
            raise HTTPException(409, "reference_conflict")
        values = dict(user_id=uid, state=body.state, selected=int(body.selected), updated_at=utcnow_naive())
        db.execute(insert(decisions).values(report_id=rid, finding_id=body.id, **values)
                   .on_conflict_do_update(index_elements=["report_id","finding_id"], set_=values))
    return {"ok": True}


@router.get("/{rid}/audio/{clip_key}")
def excerpt(request: Request, chapter_id: str, rid: str, clip_key: str, finding: str = ""):
    with SessionLocal() as db:
        _owner(request, db)
        row = _row(db, chapter_id, rid)
        snapshot = json.loads(row["snapshot"])
        clip = next((c for c in snapshot["clips"] if c["key"] == clip_key), None)
        if not clip:
            raise HTTPException(404)
        left, right = clip["source_in"], clip["source_out"]
        if finding:
            item = next((f for f in view(db, row, snapshot)["findings"]
                         if f["clip_key"] == clip_key and f["id"] == finding), None)
            if item is None:
                raise HTTPException(404)
            if item["source_start"] is not None:
                left = max(left, item["source_start"] - 1.0)
                right = min(right, item["source_end"] + 1.0)
    work = TemporaryDirectory(prefix="speech-listen-")
    source, wav = Path(work.name)/"source", Path(work.name)/"clip.wav"
    try:
        digest = media.copy_member(SessionLocal, chapter_id, rid, clip["source_name"], source)
        if digest != clip["source_sha256"]:
            raise ValueError("source_changed")
        media.cut(source, wav, left, right)
        source.unlink()
        with SessionLocal() as db:
            _owner(request, db)
        return FileResponse(wav, media_type="audio/wav", headers=PRIVATE, background=BackgroundTask(work.cleanup))
    except HTTPException:
        work.cleanup()
        raise
    except Exception as exc:
        work.cleanup()
        raise HTTPException(409, "audio_unavailable") from exc


def _download(report, fmt, source_id, selected, chapter_id):
    source = next((f["source_name"] for f in report["findings"] if f["source_id"] == source_id), "")
    if fmt == "audacity" and not source:
        raise HTTPException(404, "source_missing")
    stem = Path(source).stem if fmt == "audacity" else Path(report["label"]).stem
    ext = "txt" if fmt == "audacity" else "csv"
    filename = quote(f"{stem}-{chapter_id}-{report['id']}.{ext}", safe="")
    return Response(markers(report, fmt, source_id, selected), media_type="text/plain" if fmt=="audacity" else "text/csv",
        headers={**PRIVATE, "Content-Disposition": "attachment; filename*=UTF-8''"+filename})


@router.get("/{rid}/markers")
def download(request: Request, chapter_id: str, rid: str, format: Literal["audacity","audition"],
             source_id: str = "", selected: bool = False):
    with SessionLocal() as db:
        _owner(request, db)
        return _download(view(db, _row(db, chapter_id, rid)), format, source_id, selected, chapter_id)


@router.post("/{rid}/remap")
def remap(request: Request, chapter_id: str, rid: str, file: UploadFile = File(...), selected: bool = False):
    with SessionLocal() as db:
        _owner(request, db)
        row = _row(db, chapter_id, rid)
        data = file.file.read(16 * 1024 * 1024 + 1)
        if len(data) > 16 * 1024 * 1024:
            raise HTTPException(413)
        try:
            snapshot = remap_snapshot(json.loads(row["snapshot"]), data.decode("utf-8-sig"))
        except (ValueError, TypeError, ParseError, DefusedXmlException) as exc:
            raise HTTPException(422, "invalid_session") from exc
        return _download(view(db, row, snapshot), "audition", "", selected, chapter_id)
