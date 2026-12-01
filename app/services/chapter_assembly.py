"""Рабочая сборка начинается с рассказчика; новые версии не заменяют ручной монтаж."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import fcntl
import hashlib
import json
import os
import re
import errno
import stat
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree as ET
from defusedxml.ElementTree import fromstring as safe_fromstring

from sqlalchemy import or_

from app.models import AsrJob, AudioFile, BotUpload, ScriptBook, ScriptChapter
from app.services import audio_storage, nas_health
from app.time_utils import utcnow_naive


def narrator_ready_reason(db, chapter):
    """Успешная старая сверка не разрешает собирать ещё принимаемый новый дубль."""
    from app.services.asr_audit import latest_narrator_take
    from app.services.role_identity import chapter_roles

    identities = chapter_roles(db, chapter.id)
    take = latest_narrator_take(db, chapter)
    from app.services.narrator_recording import chapter_takes, full_intents, order_key
    files = chapter_takes(db, chapter)
    full = max((item for item in files if item.correction_mode == "full"), key=order_key, default=None)
    intent = max(full_intents(db, chapter), key=lambda row: (row.created_at, row.id), default=None)
    if intent is not None and (full is None or (intent.created_at, intent.id) > order_key(full)):
        return "narrator_intake_pending" if intent.state in {"queued", "processing", "choose"} else "narrator_intake_failed"
    if take is None:
        return "missing_narrator_recording"
    active = db.query(BotUpload).filter(BotUpload.book_id == chapter.book_id,
        BotUpload.purpose == "take", BotUpload.state.in_(["choose", "queued", "processing"])).all()
    if any(identities.is_narrator(row.role_name) for row in active):
        return "narrator_intake_pending"
    for source in {item.id: item for item in [full, take] if item is not None}.values():
        job = db.query(AsrJob).filter(AsrJob.audio_file_id == source.id,
            or_(AsrJob.chapter_id == chapter.id, AsrJob.chapter_id.is_(None), AsrJob.chapter_id == ""))\
            .order_by(AsrJob.created_at.desc(), AsrJob.id.desc()).first()
        if job is None or job.status != "done":
            return "narrator_asr_pending" if job is None or job.status in {"queued", "running"} else "narrator_asr_failed"
    return ""


def _open_child(parent, name):
    if name in {"", ".", ".."} or "/" in name or '\\' in name:
        raise ValueError("unsafe_assembly_directory")
    try:
        os.mkdir(name, mode=0o700, dir_fd=parent)
    except FileExistsError:
        pass
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)


@contextmanager
def _directory(root, parts):
    # Корень NAS не создаём: отсутствие точки монтирования должно остаться ошибкой.
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for name in parts:
            child = _open_child(descriptor, name)
            os.close(descriptor)
            descriptor = child
        yield descriptor
    finally:
        os.close(descriptor)


def _digest(handle):
    digest, size = hashlib.md5(), 0
    while chunk := handle.read(1024 * 1024):
        digest.update(chunk)
        size += len(chunk)
    return digest.hexdigest(), size


def _publish(directory, name, write):
    """Готовое имя появляется атомарно, чужой файл не заменяется даже при гонке."""
    pending = ".assembly-" + uuid4().hex + ".partial"
    fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as target:
            write(target)
            target.flush()
            os.fsync(target.fileno())
        os.link(pending, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        os.fsync(directory)
    finally:
        os.unlink(pending, dir_fd=directory)


def _next_session_name(directory, chapter_index, registered_names):
    # Удалённая промежуточная версия не освобождает номер перед более поздней.
    prefix = f"глава{chapter_index:02d}_ver"
    pattern = re.compile(re.escape(prefix) + r"([0-9]+)\.sesx", re.IGNORECASE)
    versions = (int(match[1]) for name in (*os.listdir(directory), *registered_names)
                if (match := pattern.fullmatch(name)))
    return f"{prefix}{max(versions, default=0) + 1}.sesx"


def _media(directory, item):
    path = audio_storage.resolve_path(item.stored_key, location=item.location or "local")
    with open(path, "rb") as source:
        before = os.fstat(source.fileno())
        digest, size = _digest(source)
        after = os.fstat(source.fileno())
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise ValueError("assembly_source_changed")
        if size <= 0 or (item.size_bytes and size != item.size_bytes) or (item.md5 and digest != item.md5):
            raise ValueError("assembly_source_integrity_failed")
        suffix = Path(item.canonical_filename or item.stored_key).suffix.lower()
        suffix = suffix if suffix in {".wav", ".flac", ".mp3", ".ogg", ".m4a", ".aiff", ".aif"} else ".audio"
        name = hashlib.sha256((str(item.id) + ":" + digest).encode()).hexdigest()[:32] + suffix
        try:
            cached = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            needs_copy = True
        except OSError as exc:
            if exc.errno != errno.ELOOP:
                raise
            name = Path(name).stem + "_" + uuid4().hex[:12] + suffix
            needs_copy = True
        else:
            if not stat.S_ISREG(os.fstat(cached).st_mode):
                os.close(cached)
                needs_copy = True
            else:
                with os.fdopen(cached, "rb") as existing:
                    needs_copy = _digest(existing) != (digest, size)
            if needs_copy:
                # Ручной WAV не заменяем и не перемещаем: новая версия получает
                # отдельное имя для исходных байтов, прежний монтаж остаётся цел.
                name = Path(name).stem + "_" + uuid4().hex[:12] + suffix
        if needs_copy:
            source.seek(0)
            def copy(target):
                copied = hashlib.md5()
                while chunk := source.read(1024 * 1024):
                    target.write(chunk)
                    copied.update(chunk)
                if copied.hexdigest() != digest:
                    raise ValueError("assembly_source_changed")
            _publish(directory, name, copy)
    return name, digest, size


def _inputs(db, chapter_id):
    from app.services import chapter_delivery as delivery
    chapter = db.get(ScriptChapter, str(chapter_id))
    if chapter is None or chapter.status != "published":
        return None, "chapter_not_published"
    reason = narrator_ready_reason(db, chapter)
    if reason:
        return None, reason
    layout = delivery._script_layout(db, chapter.id, relative=True)
    xml, skipped = delivery.build_chapter_session_with_stats(db, chapter.id, relative=True,
        include_unplaced=True, include_missing=True)
    if not xml:
        return None, "empty_session"
    items = [item for rows in layout[2].values() for item in rows]
    items += delivery.chapter_ambient_files(db, chapter.id)
    items += delivery.marker_effects.files(db, chapter.id)
    by_path = {os.path.abspath(audio_storage.resolve_path(item.stored_key, location=item.location or "local")): item
               for item in items}
    document = safe_fromstring(xml.lstrip("\ufeff"))
    sources = []
    for entry in document.findall("./files/file"):
        item = by_path.get(os.path.abspath(entry.attrib["absolutePath"]))
        if item is None:
            raise ValueError("unknown_assembly_source")
        if item.verify_state in {"missing", "mismatch"}:
            raise ValueError("assembly_source_integrity_failed")
        sources.append(item)
    signature = {"session": delivery.session_fingerprint(xml), "sources": [
        [str(item.id), item.stored_key, item.location, item.md5, item.size_bytes] for item in sources]}
    digest = hashlib.sha256(json.dumps(signature, sort_keys=True).encode()).hexdigest()
    return (chapter, xml, sources, digest, skipped), ""


def assemble_narrator_chapter(db, chapter_id):
    """Сначала реальные файлы, затем реестр и только после commit — платная очередь."""
    from app.services import chapter_delivery as delivery
    from app.services.asr_audit_lifecycle import record_audit_assembly

    state, reason = _inputs(db, chapter_id)
    if state is None:
        return {"written": False, "reason": reason, "replaced": ""}
    chapter, xml, sources, digest, skipped = state
    if any(item.location == "nas" for item in sources) and nas_health.nas_online() is not True:
        return {"written": False, "reason": "nas_offline", "replaced": ""}
    location = "nas" if audio_storage.nas_root() else "local"
    if location == "nas":
        if nas_health.nas_online() is not True:
            return {"written": False, "reason": "nas_offline", "replaced": ""}
        from app.services.audio_mirror import roots_overlap
        if roots_overlap():
            return {"written": False, "reason": "roots_overlap", "replaced": ""}
    root = audio_storage.nas_root() if location == "nas" else audio_storage.local_root()
    book = db.get(ScriptBook, chapter.book_id)
    code = delivery.book_token(delivery.derive_book_code(book.title)) or "BOOK"
    from app.services.audio_mirror import chapter_folder
    parts = (code, chapter_folder(delivery._chapter_label(chapter)))
    previous = str(chapter.session_key or "")
    # Копирование не держит SQLite writer; повторная сверка входа происходит ниже.
    db.commit()
    with _directory(root, parts) as folder, ExitStack() as opened:
        lock = os.open(".assembly.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                       0o600, dir_fd=folder)
        try:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {"written": False, "reason": "assembly_busy", "replaced": ""}
            if (chapter.session_input_sha256 == digest and previous and chapter.session_location == location
                    and audio_storage.file_exists(previous, location=location)):
                record_audit_assembly(db, chapter.id, narrator_only=True)
                chapter.session_outdated_at = None
                return {"written": False, "reason": "unchanged", "replaced": "", "session_key": previous}
            # Отпечаток входа остаётся прежним: оформление новой рабочей копии
            # само по себе не запускает пересборку уже собранной главы.
            xml, skipped = delivery.build_chapter_session_with_stats(db, chapter.id, relative=True,
                include_unplaced=True, include_missing=True, working_layout=True)
            if not xml:
                return {"written": False, "reason": "empty_session", "replaced": ""}
            mapping = {}
            from app.services.role_identity import chapter_roles
            identities = chapter_roles(db, chapter.id)
            ambient_ids = {str(item.id) for item in delivery.chapter_ambient_files(db, chapter.id)}
            directories = {}
            for item in sources:
                kind = identities.kind(item.role, getattr(item, "role_ref", ""))
                # Это рабочие копии исходных байтов, а не результат конвертации
                # Audition: старые проекты и пользовательские файлы не трогаем.
                subfolder = ("" if kind == "system_narrator" or str(item.id) in ambient_ids else
                             "Conformed Files" if kind == "character" else "Imported Files")
                if subfolder and subfolder not in directories:
                    descriptor = _open_child(folder, subfolder)
                    opened.callback(os.close, descriptor)
                    directories[subfolder] = descriptor
                name, _checksum, _size = _media(directories.get(subfolder, folder), item)
                path = os.path.abspath(audio_storage.resolve_path(item.stored_key, location=item.location or "local"))
                mapping[path] = f"{subfolder}/{name}" if subfolder else name
            # Полная сериализация XML превращает CDATA пресетов эффектов в текст.
            # Проверяем документ безопасным парсером, переписываем только file-теги.
            def rewrite_file(match):
                entry = safe_fromstring(match.group(0))
                relative = mapping[os.path.abspath(entry.attrib["absolutePath"])]
                entry.set("absolutePath", os.path.join(root, *parts, relative))
                entry.set("relativePath", relative)
                return ET.tostring(entry, encoding="unicode")
            xml = re.sub(r"<file\s[^>]*?/>", rewrite_file, xml)
            data = xml.encode("utf-8")
            db.rollback()
            latest, reason = _inputs(db, chapter_id)
            if latest is None or latest[3] != digest:
                return {"written": False, "reason": "assembly_input_changed", "replaced": ""}
            chapter = latest[0]
            name = _next_session_name(folder, chapter.chapter_index, (Path(chapter.session_key or "").name,))
            # После переименования открытый каталог ещё доступен через дескриптор,
            # но сохранённый относительный путь уже ведёт в другое место.
            try:
                chapter_stat = os.stat(os.path.join(root, *parts), follow_symlinks=False)
                same_folders = os.path.samestat(os.fstat(folder), chapter_stat) and all(
                    os.path.samestat(os.fstat(fd), os.stat(path, dir_fd=folder, follow_symlinks=False))
                    for path, fd in directories.items())
            except FileNotFoundError:
                same_folders = False
            if not same_folders:
                return {"written": False, "reason": "assembly_directory_changed", "replaced": ""}
            _publish(folder, name, lambda target: target.write(data))
            from app.services.chapter_speech_media import register_assembly
            file_mapping = {item.canonical_filename: mapping[os.path.abspath(audio_storage.resolve_path(
                item.stored_key, location=item.location or "local"))] for item in sources}
            register_assembly(db, chapter.id, "/".join((*parts, name)), location, xml, file_mapping)
            record_audit_assembly(db, chapter.id, narrator_only=True)
            chapter.session_key = "/".join((*parts, name))
            chapter.session_location = location
            chapter.session_input_sha256 = digest
            chapter.session_sha256 = delivery.session_fingerprint(xml)
            chapter.session_archived_at = utcnow_naive()
            chapter.session_outdated_at = None
            chapter.session_markers_skipped = skipped
            db.add(chapter)
            return {"written": True, "reason": "", "replaced": previous,
                    "session_key": chapter.session_key, "session_location": location}
        finally:
            os.close(lock)


def archive_pending_chapters(db):
    """Зеркальный цикл использует новый допуск; старый ручной экспорт совместим."""
    from app.services.chapter_delivery import archive_pending_chapter_sessions
    return archive_pending_chapter_sessions(db, narrator_only=True)
