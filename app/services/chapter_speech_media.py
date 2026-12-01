"""Проверка читает неизменные байты рабочей сборки в локальном или NAS-хранилище."""
from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import PurePosixPath
import stat
import subprocess
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select
from defusedxml.ElementTree import fromstring

from app.models import ScriptChapter
from app.services import audio_storage
from app.services.chapter_speech_snapshot import build_snapshot
from app.services.chapter_speech_tables import reports
from app.services.chapter_speech_scope import exclusion_reason, require_eligible


def _parts(name):
    if not isinstance(name, str) or not name or "\\" in name or ":" in name:
        raise ValueError("unsafe_publication_path")
    parts = name.split("/")
    if any(part in {"", ".", ".."} for part in parts) or PurePosixPath(name).is_absolute():
        raise ValueError("unsafe_publication_path")
    return parts


@contextmanager
def _member(location, key, member):
    if location not in {"local", "nas"}:
        raise ValueError("invalid_publication_location")
    key_parts, member_parts = _parts(key), _parts(member)
    root = audio_storage.local_root() if location == "local" else audio_storage.nas_root()
    if not root:
        raise ValueError("publication_storage_unavailable")
    # Ничего не создаём: отсутствие точки NAS не превращается в локальную папку.
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in key_parts[:-1] + member_parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        descriptor = os.open(member_parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(descriptor, "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("publication_source_invalid")
            yield source
    finally:
        os.close(directory)


def _receipt(source):
    before = os.fstat(source.fileno())
    digest, size = hashlib.sha256(), 0
    while chunk := source.read(1024 * 1024):
        digest.update(chunk)
        size += len(chunk)
    after = os.fstat(source.fileno())
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) or size != before.st_size:
        raise ValueError("publication_source_changed")
    return {"sha256": digest.hexdigest(), "size": size, "identity": [before.st_dev, before.st_ino]}


def register_assembly(db, chapter_id, key, location, xml, file_mapping, *, reference_origin=None):
    """Публикация атомарна раньше регистрации; повтор события сохраняет отчёт."""
    from app.services.chapter_speech_runs import mode, register
    if mode() not in {"pilot", "local"}:
        return None
    if exclusion_reason(db, chapter_id, publication={"key": key, "location": location}):
        return None
    chapter = db.get(ScriptChapter, chapter_id)
    if chapter is None:
        raise ValueError("chapter_missing")
    name = _parts(key)[-1]
    document = fromstring(xml.lstrip("\ufeff"))
    names = {str(item.get("relativePath") or "") for item in document.findall("files/file")}
    receipts = {}
    for member in sorted(names | {name}):
        with _member(location, key, member) as source:
            receipts[member] = _receipt(source)
    if receipts[name]["sha256"] != hashlib.sha256(xml.encode()).hexdigest():
        raise ValueError("publication_session_changed")
    result = build_snapshot(db, chapter_id, xml, file_mapping, receipts)
    publication = {"key": key, "location": location, "session_name": name, "files": receipts}
    result["publication"] = publication
    if reference_origin:
        result["reference_origin"] = reference_origin
    identity = json.dumps([str(chapter_id), location, key, result["session_sha256"]], separators=(",", ":"))
    report_id = str(uuid5(NAMESPACE_URL, "chapter-speech:" + identity))
    register(db, chapter_id, report_id, name, result, queued=mode() == "local")
    return report_id


def prepare_current(sessions, chapter_id):
    """Ручной пилот использует сохранённую SESX и текущий явно помеченный эталон."""
    from app.services.chapter_delivery import _script_layout
    with sessions.begin() as db:
        require_eligible(db, chapter_id)
        chapter = db.get(ScriptChapter, chapter_id)
        if chapter is None or not chapter.session_key:
            raise ValueError("saved_revision_missing")
        location, key = chapter.session_location or "local", chapter.session_key
        with _member(location, key, _parts(key)[-1]) as source:
            xml = source.read(8_000_001)
        if len(xml) > 8_000_000:
            raise ValueError("session_too_large")
        text = xml.decode("utf-8")
        layout = _script_layout(db, chapter_id, relative=True, metadata_only=True)
        items = [item for rows in layout[2].values() for item in rows]
        # Для старых сборок сопоставляем absolutePath только с зарегистрированным
        # AudioFile, затем сохраняем относительное имя; чужие пути не читаются.
        paths = {os.path.abspath(audio_storage.resolve_path(item.stored_key, location=item.location or "local")): item
                 for item in items}
        mapping = {}
        for entry in fromstring(text.lstrip("\ufeff")).findall("files/file"):
            item = paths.get(os.path.abspath(str(entry.get("absolutePath") or "")))
            if item is not None:
                mapping[item.canonical_filename] = str(entry.get("relativePath") or "")
        # В рабочих сессиях absolutePath указывает на копию; её связь восстанавливаем
        # лишь по проверенному md5 исходника, а не угадываем по роли или порядку.
        if len(mapping) < len(items):
            by_md5 = {}
            for item in items:
                if item.md5:
                    by_md5.setdefault(item.md5, []).append(item)
            for entry in fromstring(text.lstrip("\ufeff")).findall("files/file"):
                member = str(entry.get("relativePath") or "")
                with _member(location, key, member) as source:
                    digest = hashlib.md5()
                    while chunk := source.read(1024 * 1024):
                        digest.update(chunk)
                candidates = by_md5.get(digest.hexdigest(), [])
                if len(candidates) == 1:
                    mapping[candidates[0].canonical_filename] = member
        report_id = register_assembly(db, chapter_id, key, location, text, mapping,
                                      reference_origin="current_reader_for_verified_export")
        return report_id


def prepare_saved(sessions, chapter_id, export_id):
    with sessions() as db:
        require_eligible(db, chapter_id)
    if export_id == "current":
        return prepare_current(sessions, chapter_id)
    with sessions.begin() as db:
        row = db.scalar(select(reports.c.id).where(reports.c.id == export_id, reports.c.chapter_id == chapter_id))
    if not row:
        raise ValueError("revision_missing")
    return row


def copy_member(sessions, chapter_id, export_id, name, target):
    with sessions() as db:
        raw = db.scalar(select(reports.c.snapshot).where(reports.c.id == export_id, reports.c.chapter_id == chapter_id))
    if raw is None:
        raise ValueError("revision_missing")
    publication = json.loads(raw).get("publication") or {}
    receipt = publication.get("files", {}).get(name)
    if not receipt:
        raise ValueError("source_not_registered")
    digest, size = hashlib.sha256(), 0
    with _member(publication["location"], publication["key"], name) as source:
        before = os.fstat(source.fileno())
        if [before.st_dev, before.st_ino] != receipt["identity"] or before.st_size != receipt["size"]:
            raise ValueError("source_changed")
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            while chunk := source.read(1024 * 1024):
                size += len(chunk)
                if size > receipt["size"]:
                    raise ValueError("source_changed")
                digest.update(chunk)
                output.write(chunk)
        after = os.fstat(source.fileno())
        if ((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) !=
                (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                or size != receipt["size"] or digest.hexdigest() != receipt["sha256"]):
            raise ValueError("source_changed")
    return digest.hexdigest()


def cut(source, target, left, right):
    if not isinstance(left, (int, float)) or not isinstance(right, (int, float)) or not math.isfinite(left) or not math.isfinite(right) or not 0 <= left < right:
        raise ValueError("invalid_clip")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-protocol_whitelist", "file,pipe",
                    "-ss", f"{left:.8f}", "-i", str(source), "-t", f"{right-left:.8f}",
                    "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(target)],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300)
    import wave
    with wave.open(str(target)) as wav:
        if abs(wav.getnframes()/wav.getframerate() - (right-left)) > .08 or wav.getnframes() == 0:
            raise ValueError("incomplete_audio")


def list_exports(db, chapter_id):
    if exclusion_reason(db, chapter_id):
        return []
    rows = db.execute(select(reports.c.id, reports.c.label, reports.c.created_at).where(
        reports.c.chapter_id == chapter_id).order_by(reports.c.created_at.desc())).all()
    result = [{"id": row.id, "label": f"{row.label} · {row.created_at:%Y-%m-%d %H:%M}"} for row in rows]
    chapter = db.get(ScriptChapter, chapter_id)
    if chapter is not None and chapter.session_key:
        result.insert(0, {"id": "current", "label": "Current saved project · " + _parts(chapter.session_key)[-1]})
    return result


def verify_saved_revision(sessions, chapter_id, export_id, snapshot):
    """Кэш речи не разрешает работу по заменённому или исчезнувшему проекту."""
    from app.services.chapter_speech_scope import _saved_session
    publication = snapshot.get("publication") or {}
    if not _saved_session(publication):
        raise ValueError("revision_unavailable")
    key = publication["key"]
    name = publication.get("session_name") or _parts(key)[-1]
    if name != _parts(key)[-1]:
        raise ValueError("revision_unavailable")
    expected = publication.get("files", {}).get(name)
    if not isinstance(expected, dict) or expected.get("sha256") != snapshot.get("session_sha256"):
        raise ValueError("revision_unavailable")
    with _member(publication["location"], key, name) as source:
        actual = _receipt(source)
    if any(actual[field] != expected.get(field) for field in ("identity", "size", "sha256")):
        raise ValueError("revision_unavailable")


def verify_latest_session(sessions, chapter_id, *, required=True):
    """Исчезнувшая последняя ревизия не разрешает молча проверять предыдущую.

    Отдельный платный воркер проверяет реестр при любом режиме процесса;
    pilot/local требуют регистрацию даже у исторического рабочего проекта.
    """
    import sqlalchemy as sa
    with sessions() as db:
        if not sa.inspect(db.connection()).has_table(reports.name):
            if required:
                raise ValueError("revision_missing")
            return
        row=db.execute(select(reports.c.id,reports.c.snapshot).where(reports.c.chapter_id==chapter_id)
                       .order_by(reports.c.created_at.desc(),reports.c.id.desc()).limit(1)).first()
    if row is None:
        if required:
            raise ValueError("revision_missing")
        return
    verify_saved_revision(sessions,chapter_id,row.id,json.loads(row.snapshot))
