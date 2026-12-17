#!/usr/bin/env python3
"""Отдельные отчёты дикторам без отправки, нового ASR и чтения аудиохранилища.

Сохранённая сверка описывает снимок сценария. После переноса реплики её индекс
может указывать на чужие слова, поэтому такой снимок требует новой сверки,
а не обвинения диктора. Время черновой сборки не выдаётся за время ручного монтажа.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from html import escape
import json
import math
import os
from pathlib import Path
import sqlite3
import sys

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _number(value):
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _payload(raw, expected):
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict) or not isinstance(value.get("lines"), list):
        return None
    lines = value["lines"]
    if any(not isinstance(line, dict) for line in lines):
        return None
    # Сравнение по всему снимку сохраняет различие повторяющихся реплик.
    if [str(line.get("text") or "") for line in lines] != expected:
        return None
    return value


def build_reports(db, chapter_id: str, *, book_id: str | None = None) -> list[dict]:
    """Только чтение; вызывающая сторона владеет транзакцией и снимком базы."""
    from app.models import AsrJob, AudioFile, ScriptBook, ScriptChapter
    from app.services.assembly_cast import cast_takes
    from app.services.asr_run import chapter_replicas, expected_lines
    from app.services.role_identity import chapter_roles
    from app.services.asr_audit import classify_narrator_line
    from app.services.chapter_delivery import (
        CHARS_PER_SECOND, GAP_SECONDS, _place_by_script,
    )
    from app.services.chapter_opening import place_opening
    from app.services.chapter_coverage_report import WEAK_MATCH_CEILING
    from app.services.narrator_recording import allowed_sources, clean_alignment, eligible_takes

    # Не даём обычному autoflush превратить чтение в запись чужих ожидающих правок.
    with db.no_autoflush:
        chapter = db.get(ScriptChapter, str(chapter_id))
        if chapter is None:
            raise ValueError("chapter_not_found")
        if book_id is not None and str(chapter.book_id) != str(book_id):
            raise ValueError("chapter_book_mismatch")
        book = db.get(ScriptBook, chapter.book_id)
        if book is None:
            raise ValueError("book_not_found")
        replicas = chapter_replicas(db, chapter.id)
        by_role = defaultdict(list)
        identities = chapter_roles(db, chapter.id, with_cast=True)
        def required(row):
            return (not identities.is_narrator(row["role"], row.get("role_ref", ""))
                    or classify_narrator_line(row["text"], language=book.language) == "required")
        label = str(chapter.chapter_title or "").strip() or f"Глава {chapter.chapter_index}"
        scoped = [audio for audio in db.query(AudioFile).filter(
            AudioFile.kind == "take", AudioFile.chapter == label).order_by(AudioFile.uploaded_at, AudioFile.id)
            if identities.owns_audio(audio) and
            (not identities.typed or identities.known_ref(audio.role_ref))]
        files = eligible_takes(db, chapter, cast_takes(db, identities, scoped), identities=identities)
        for audio in files:
            by_role[identities.name(audio.role_ref, audio.role)].append(audio)
        file_map = {str(audio.id): audio for audio in files}
        jobs = {}
        if file_map:
            rows = db.query(AsrJob).filter(
                AsrJob.chapter_id == chapter.id, AsrJob.audio_file_id.in_(file_map),
            ).order_by(AsrJob.created_at, AsrJob.id).all()
            for job in rows:
                jobs[str(job.audio_file_id)] = job
        roles = list(dict.fromkeys(str(row["role"]) for row in replicas if required(row)))
        expected = {role: expected_lines(db, chapter.id, role) for role in roles}
        heard, warnings = {}, defaultdict(list)
        for audio in files:
            role = identities.name(audio.role_ref, audio.role)
            if role not in expected:
                continue
            job = jobs.get(str(audio.id))
            if job is None or job.status != "done":
                warnings[role].append((audio, "Сверка одной из текущих записей не завершена. Попросите редактора проверить её состояние."))
                continue
            payload = _payload(job.alignment_json, expected[role])
            if payload is None:
                warnings[role].append((audio, "Сохранённая сверка не подтверждает текущий сценарий. Нужна проверка редактором; это не подтверждённая ошибка чтения."))
                continue
            payload = clean_alignment(payload, allowed_sources(db, chapter, files, audio, identities=identities))
            heard[str(audio.id)] = payload["lines"]

        gaps, starts = [], {}
        # Общий сборщик выбирает последний фикс каждой реплики и все его подходы.
        # metadata_only исключает чтение файлов и разрешение путей хранилища.
        clips = _place_by_script(replicas, by_role, heard, relative=True,
                                 files_by_id=file_map, starts=starts, gaps=gaps,
                                 metadata_only=True)
        place_opening(replicas, clips, starts, gaps,
                      chars_per_second=CHARS_PER_SECOND, gap_seconds=GAP_SECONDS)
        clips_by_address = defaultdict(list)
        for role, clip in clips:
            clips_by_address[(str(role), str(clip.segment_id), clip.role_index)].append(clip)
        gaps_by_address = {}
        absent = [row for row in replicas if (str(row["role"]), str(row["segment_id"]), row["role_index"]) not in clips_by_address]
        for gap in gaps:
            row = next((row for row in absent if row["role"] == gap["role"]
                        and row["segment_id"] == gap["segment_id"]), None)
            if row is not None:
                gaps_by_address[(str(row["role"]), str(row["segment_id"]), row["role_index"])] = gap
                absent.remove(row)
        result = []
        for role in roles:
            labels = {}
            rows = []
            for replica in replicas:
                if replica["role"] != role or not required(replica):
                    continue
                address = (role, str(replica["segment_id"]), replica["role_index"])
                placed = clips_by_address.get(address, [])
                row = {"text": str(replica["text"]), "segment_id": str(replica["segment_id"]),
                       "role_index": replica["role_index"], "status": "placed" if placed else "missing",
                       "timeline_start": None, "sources": []}
                if placed:
                    row["timeline_start"] = min(float(clip.start) for clip in placed)
                    for clip in placed:
                        source_id = str(clip.audio_file_id)
                        if source_id not in labels:
                            labels[source_id] = f"Запись {len(labels) + 1}"
                        row["sources"].append({"label": labels[source_id], "start": float(clip.source_in),
                                               "end": float(clip.source_out)})
                    # Оцениваем только выбранный звук. Старый слабый дубль после
                    # исправления не должен снова попадать в письмо актёру.
                    selected_ids = {str(clip.audio_file_id) for clip in placed}
                    candidates = []
                    for audio in by_role[role]:
                        lines = heard.get(str(audio.id)) or []
                        if replica["role_index"] >= len(lines):
                            continue
                        line = lines[replica["role_index"]]
                        if line.get("matched") and str(line.get("source_audio_file_id") or audio.id) in selected_ids:
                            candidates.append(line)
                    weak = [line for line in candidates if not line.get("accepted_by_owner")
                            and (score := _number(line.get("score"))) is not None
                            and score < WEAK_MATCH_CEILING]
                    if weak:
                        row["status"] = "review"
                else:
                    gap = gaps_by_address.get(address)
                    row["timeline_start"] = _number(gap.get("start")) if gap else None
                rows.append(row)
            paragraphs = defaultdict(list)
            for row in rows:
                paragraphs[row["segment_id"]].append(row)
            selected = [file_map[str(clip.audio_file_id)] for clip_role, clip in clips
                        if clip_role == role and str(clip.audio_file_id) in file_map]
            relevant_warnings = []
            for audio, message in warnings[role]:
                # Устаревший непроверенный дубль не портит полностью размещённый
                # более новый фикс. Новая непроверенная загрузка остаётся видимой.
                if (rows and all(row["status"] != "missing" for row in rows) and selected
                        and audio.uploaded_at is not None
                        and all(source.uploaded_at is not None and audio.uploaded_at < source.uploaded_at
                                for source in selected)):
                    continue
                relevant_warnings.append(message)
            result.append({"book_id": str(book.id), "chapter_id": str(chapter.id),
                           "book_title": str(book.title), "chapter_title": str(chapter.chapter_title or ""),
                           "role": role, "role_ref": identities.ref(role), "paragraphs": len(paragraphs),
                           "missing_paragraphs": sum(any(row["status"] == "missing" for row in group)
                                                     for group in paragraphs.values()),
                           "review_pieces": sum(row["status"] == "review" for row in rows),
                           "warnings": list(dict.fromkeys(relevant_warnings)), "lines": rows})
        return result


def _clock(value):
    value = _number(value)
    if value is None or value < 0:
        return "время не определено"
    milliseconds = round(value * 1000)
    seconds, fraction = divmod(milliseconds, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}.{fraction:03}"


def render_html(report: dict) -> str:
    """Единственный документ можно переслать отдельно, без соседних ролей и ресурсов."""
    e = lambda value: escape(str(value), quote=True)
    parts = []
    statuses = {"missing": "Не размещена — проверьте наличие записи", "review": "Проверьте на слух",
                "placed": "Размещена в черновой сборке"}
    for number, line in enumerate(report["lines"], 1):
        source = "<br>".join(f'{e(item["label"])}: {e(_clock(item["start"]))}–{e(_clock(item["end"]))}'
                             for item in line["sources"])
        if not source:
            source = "Исходное время отсутствующей реплики неизвестно"
        parts.append(f'<tr><td>{number}</td><td><strong>{e(statuses[line["status"]])}</strong>'
                     f'<p class="script">{e(line["text"])}</p></td>'
                     f'<td>Сборка: ≈ {e(_clock(line["timeline_start"]))}<br>{source}</td></tr>')
    warnings = "".join(f"<li>{e(value)}</li>" for value in report["warnings"])
    return f'''<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>{e(report["role"])} — проверка записи</title>
<style>body{{font:17px/1.55 system-ui,sans-serif;max-width:1100px;margin:2rem auto;padding:0 1rem;color:#172131;background:#fff}}h1{{line-height:1.2}}.note{{background:#f3f5f8;padding:1rem;border-radius:.5rem}}table{{border-collapse:collapse;width:100%}}td,th{{text-align:left;vertical-align:top;padding:.8rem;border-bottom:1px solid #ccd2db}}th{{background:#f3f5f8}}.script{{white-space:pre-wrap;overflow-wrap:anywhere}}td:last-child{{min-width:16rem;font-size:.9em}}@media(max-width:650px){{table,tbody,tr,td{{display:block}}thead{{display:none}}td{{border:0}}tr{{border-bottom:1px solid #ccd2db}}}}@media print{{body{{font-size:11pt}}tr{{break-inside:avoid}}}}</style></head>
<body><h1>{e(report["role"])}</h1><p>{e(report["book_title"])} · {e(report["chapter_title"])}</p>
<div class="note"><strong>Предварительная проверка, требуется прослушивание.</strong>
Автоматическая сверка может ошибаться: «не размещена» не означает, что Вы пропустили текст,
а «проверьте на слух» не подтверждает оговорку. Размещённая реплика также может требовать правки.
Темп, эмоции, ударения и качество звука этим отчётом не проверены.
Время сборки приблизительное, по автоматической раскладке; после ручного монтажа оно может отличаться.
Время записи указано по выбранному исходнику с монтажными полями; названия «Запись N» действуют только внутри этого отчёта.</div>
<p>Реплик-абзацев: {e(report["paragraphs"])}. С неразмещёнными фрагментами: {e(report["missing_paragraphs"])}.
Фрагментов для прослушивания: {e(report["review_pieces"])}.</p>
{f"<ul>{warnings}</ul>" if warnings else ""}
<h2>Что делать</h2><p>Прослушайте отмеченные места и сравните с текстом. Если нужна правка, сохраните её новым файлом,
укажите роль и первые слова реплики. Передайте исправление обычным способом. Исходную запись сохраняйте.
Этот отчёт ничего не отправляет и не меняет статус сдачи.</p>
<h2>Текст Вашей роли и проверка</h2><table><thead><tr><th>№</th><th>Текст и результат</th><th>Где слушать</th></tr></thead>
<tbody>{"".join(parts)}</tbody></table></body></html>'''


def export_reports(db, chapter_id: str, output_dir, *, book_id: str | None = None) -> dict:
    """Не перезаписываем прежние письма: нужен новый или пустой каталог назначения."""
    destination = Path(output_dir).absolute()
    if destination.is_symlink() or destination.exists() and (
            not destination.is_dir() or any(destination.iterdir())):
        raise FileExistsError("report_destination_must_be_empty")
    reports = build_reports(db, chapter_id, book_id=book_id)
    documents = [(f"role-{index:03d}.html", report, render_html(report))
                 for index, report in enumerate(reports, 1)]
    created = not destination.exists()
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    written = []
    try:
        for filename, _report, document in documents:
            path = destination / filename
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            written.append(path)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(document)
    except Exception:
        for path in written:
            path.unlink(missing_ok=True)
        if created:
            try:
                destination.rmdir()
            except OSError:
                pass
        raise
    return {"chapter_id": str(chapter_id), "output_dir": str(destination), "reports": [
        {"role": report["role"], "role_ref": report["role_ref"], "file": str(destination / filename),
         "paragraphs": report["paragraphs"], "missing_paragraphs": report["missing_paragraphs"],
         "review_pieces": report["review_pieces"], "warnings": len(report["warnings"])}
        for filename, report, _document in documents], "sent": False}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path, help="существующая SQLite, только чтение")
    parser.add_argument("--chapter-id", required=True)
    parser.add_argument("--book-id", help="дополнительно проверить принадлежность главы книге")
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args(argv)
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    database = args.database.resolve(strict=True)
    uri = database.as_uri() + "?mode=ro"

    def connect():
        connection = sqlite3.connect(uri, uri=True, timeout=30)
        connection.execute("PRAGMA query_only=ON")
        # sqlite3 в legacy transaction mode не начинает снимок на SELECT.
        # Без явного BEGIN состав дублей мог бы смениться между двумя запросами.
        connection.execute("BEGIN")
        return connection

    engine = create_engine("sqlite://", creator=connect)
    try:
        with Session(engine, autoflush=False) as db:
            result = export_reports(db, args.chapter_id, args.output_dir, book_id=args.book_id)
        print(json.dumps(result, ensure_ascii=False))
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
