"""Один отчёт на сборку. Каждый обработанный клип сохраняется до следующего сетевого вызова."""
import hashlib
import json
import logging
import os
import subprocess
import time
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.sqlite import insert
from app.db import SessionLocal
from app.time_utils import utcnow_naive
from app.services.chapter_speech_tables import reports, cache, checks, decisions
from app.services import chapter_speech_media as media
from app.services import chapter_speech_stt as stt
from app.services.chapter_speech_scope import exclusion_reason, require_eligible, ScopeExcluded

log = logging.getLogger(__name__)
LEASE = timedelta(minutes=45)


def mode():
    return os.getenv("CHAPTER_SPEECH_MODE", "off").strip().lower()


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def register(db, chapter_id, export_id, label, snapshot, *, queued):
    if exclusion_reason(db, chapter_id, publication=snapshot.get("publication")):
        return False
    now = utcnow_naive()
    db.execute(insert(reports).values(id=export_id, chapter_id=chapter_id, label=label,
        snapshot=encode(snapshot), status="queued" if queued else "available", next_at=now,
        created_at=now).on_conflict_do_nothing(index_elements=["id"]))


def queue_report(db, chapter_id, report_id):
    require_eligible(db, chapter_id)
    changed = db.execute(reports.update().where(reports.c.chapter_id == chapter_id,
        reports.c.id == report_id, reports.c.status.in_(["available", "waiting", "partial", "excluded"])).values(
            status="queued", next_at=utcnow_naive(), reason="")).rowcount
    if changed:
        db.execute(checks.delete().where(checks.c.report_id == report_id, checks.c.reason != ""))
    return changed


def dispatch_due(sessions=SessionLocal):
    if mode() not in ("pilot", "local"):
        return
    from app.redis_client import queue_low
    now = utcnow_naive()
    with sessions.begin() as db:
        due = sa.and_(reports.c.status.in_(["queued", "dispatched", "running", "waiting"]),
                      reports.c.next_at <= now)
        # Исключённая первая глава не держит очередь остальных активных глав.
        for candidate in db.execute(sa.select(reports.c.id, reports.c.chapter_id).where(due)
                                    .order_by(reports.c.next_at)).all():
            reason = exclusion_reason(db, candidate.chapter_id)
            if reason:
                db.execute(reports.update().where(reports.c.id == candidate.id).values(
                    status="excluded", reason=reason, lease=""))
                continue
            rid = candidate.id
            break
        else:
            return
        if not rid or not db.execute(reports.update().where(reports.c.id == rid, due).values(
                status="dispatched", lease="", next_at=now+timedelta(minutes=10))).rowcount:
            return
    queue_low.enqueue(run_report, rid, job_timeout=6*3600, result_ttl=0)


class LeaseLost(Exception):
    pass


def _guard(db, rid, token, **values):
    if not db.execute(reports.update().where(reports.c.id == rid, reports.c.lease == token)
                      .values(next_at=utcnow_naive()+LEASE, **values)).rowcount:
        raise LeaseLost()


def _outcome(sessions, rid, token, clip, result, reason=""):
    with sessions.begin() as db:
        _guard(db, rid, token)
        db.execute(insert(checks).values(report_id=rid, clip_key=clip["key"],
            result=encode(result), reason=reason).on_conflict_do_update(
                index_elements=["report_id","clip_key"], set_={"result":encode(result),"reason":reason}))


def _cached(sessions, key, recognize, wav):
    with sessions() as db:
        value = db.scalar(sa.select(cache.c.payload).where(cache.c.id == key))
    if value is not None:
        return json.loads(value)
    payload = encode(recognize(wav))
    with sessions.begin() as db:
        db.execute(insert(cache).values(id=key,payload=payload).on_conflict_do_nothing())
        return json.loads(db.scalar(sa.select(cache.c.payload).where(cache.c.id == key)))


def _finish(sessions, rid, token, state, reason, *, notify=False):
    with sessions.begin() as db:
        _guard(db, rid, token, status=state, reason=reason)
        db.execute(reports.update().where(reports.c.id == rid).values(
            lease="", next_at=utcnow_naive()+timedelta(minutes=5)))
        if notify and not exclusion_reason(db, db.scalar(
                sa.select(reports.c.chapter_id).where(reports.c.id == rid))):
            from app.config import settings
            from app.services.telegram import send_telegram_message
            if settings.owner_telegram_id and settings.telegram_notify_enabled:
                row = db.execute(sa.select(reports).where(reports.c.id==rid)).mappings().one()
                try:
                    send_telegram_message(db, "Speech check finished for revision «" + row["label"] +
                                          "». Open the ASR coverage report.",
                                          chat_ids=[str(settings.owner_telegram_id)], direct=True)
                except Exception as error:
                    log.warning("Speech check notification unavailable (%s)", type(error).__name__)



def run_report(report_id, *, sessions=SessionLocal, recognize=None, signature=None,
               copy_member=None, analyze=None, notify=True, verify_revision=None):
    from app.services.chapter_speech_analysis import analyze_clip
    if mode() not in ("pilot", "local"):
        return
    token = str(uuid4())
    now = utcnow_naive()
    with sessions.begin() as db:
        claim = db.execute(reports.update().where(reports.c.id == report_id,
            sa.or_(reports.c.status.in_(["queued","dispatched"]),
                   sa.and_(reports.c.status=="running",reports.c.next_at<=now))).values(
                       status="running", lease=token, next_at=now+LEASE, reason=""))
        if not claim.rowcount:
            return
        row = db.execute(sa.select(reports).where(reports.c.id==report_id)).mappings().one()
        snapshot, chapter_id = json.loads(row["snapshot"]), row["chapter_id"]
        prior = dict(db.execute(sa.select(checks.c.clip_key, checks.c.reason).where(
            checks.c.report_id == report_id)).all())
    def scope_guard():
        with sessions() as db:
            require_eligible(db, chapter_id)

    try:
        scope_guard()
        try:
            (verify_revision or media.verify_saved_revision)(sessions, chapter_id, report_id, snapshot)
        except Exception as exc:
            raise stt.SpeechSttError("revision_unavailable") from exc
        scope_guard()
        version = (signature if signature is not None else stt.model_signature()) if snapshot["clips"] else ""
        partial = any(prior.values())
        started = time.monotonic()
        with TemporaryDirectory(prefix="speech-check-") as directory:
            source, wav = Path(directory)/"source", Path(directory)/"clip.wav"
            last = None
            for clip in sorted(snapshot["clips"],key=lambda c:c["source_name"]):
                if clip["key"] in prior:
                    continue
                if time.monotonic() - started > 900:
                    # Отдаём очередь другим задачам между клипами. Сохранённые результаты
                    # остаются на месте, включая временно неопределённые стыки.
                    with sessions.begin() as db:
                        _guard(db, report_id, token, status="queued")
                        db.execute(reports.update().where(reports.c.id == report_id).values(
                            next_at=utcnow_naive(), lease=""))
                    return
                scope_guard()
                try:
                    if snapshot.get("language", "ru") != "ru":
                        raise stt.SpeechSttError("unsupported_local_audit_language", state="uncertain")
                    if (clip["source_out"] - clip["source_in"]) * 32000 > stt.MAX_AUDIO_BYTES:
                        raise stt.SpeechSttError("stt_audio_size_invalid", state="uncertain")
                    if last != clip["source_name"]:
                        last = None
                        source.unlink(missing_ok=True)
                        actual = (copy_member or media.copy_member)(sessions,chapter_id,report_id,
                                                                    clip["source_name"],source)
                        if actual != clip["source_sha256"]:
                            raise ValueError("source_changed")
                        last = clip["source_name"]
                    media.cut(source,wav,clip["source_in"],clip["source_out"])
                    digest = hashlib.sha256(wav.read_bytes()).hexdigest()
                    def cache_key(stage):
                        return hashlib.sha256(encode([digest, version, stage]).encode()).hexdigest()

                    if recognize is None:
                        scope_guard()
                        primary = _cached(sessions, cache_key("primary"), stt.recognize_primary, wav)
                        scope_guard()
                        secondary = _cached(sessions, cache_key("secondary"), stt.recognize_secondary, wav)
                    else:
                        scope_guard()
                        primary, secondary = _cached(sessions, cache_key("both"), recognize, wav)
                    if primary.get("text", "").strip() and not secondary.strip():
                        raise stt.SpeechSttError("stt_secondary_empty", state="uncertain")
                    items = (analyze or analyze_clip)(clip,primary,secondary,wav)
                    for i,item in enumerate(items):
                        item["id"] = hashlib.sha256(encode([clip["key"],version,i,item]).encode()).hexdigest()
                    _outcome(sessions,report_id,token,clip,items)
                except stt.SpeechSttError as exc:
                    if exc.state == "waiting":
                        raise
                    _outcome(sessions,report_id,token,clip,[],exc.reason)
                    partial = True
                except (ValueError, FileNotFoundError, subprocess.SubprocessError) as exc:
                    _outcome(sessions,report_id,token,clip,[],"source_or_clip_unavailable")
                    partial = True
        scope_guard()
        _finish(sessions,report_id,token,"partial" if partial or snapshot["missing"] else "done",
                "",notify=notify)
    except ScopeExcluded as exc:
        try:
            _finish(sessions, report_id, token, "excluded", exc.reason)
        except LeaseLost:
            pass
        return
    except LeaseLost:
        return
    except Exception as exc:
        # Произвольный текст исключения транспорта может содержать пути, текст книги или ключи.
        reason = exc.reason if isinstance(exc,stt.SpeechSttError) else "processing_unavailable"
        log.warning("Проверка речи отложена: %s (%s)",report_id,type(exc).__name__)
        try:
            _finish(sessions,report_id,token,"waiting",reason)
        except LeaseLost:
            return
