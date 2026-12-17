"""Письмо одной роли не раскрывает соседнюю, а старый звук не отменяет фикс."""
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.db import Base
from app.models import AsrJob, AudioFile, Character, ScriptBook, ScriptChapter
from app.v2.models import V2Attribution, V2Segment
from scripts.role_reports import build_reports, export_reports, main

EPOCH = datetime(2026, 1, 1)


@pytest.fixture
def studio():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(ScriptBook(id="book", title="Example Story", source_filename="example.txt", source_format="txt", role_identity_mode="typed_v1"))
        db.add(ScriptChapter(id="chapter", book_id="book", chapter_index=1,
                             chapter_title="Первая глава", status="published"))
        db.flush()
        yield db
    engine.dispose()


def script(db, lines):
    for ordinal, (role, text) in enumerate(lines):
        segment_id = f"chapter:{ordinal:05d}"
        db.add(V2Segment(id=segment_id, book_id="book", chapter_id="chapter", ordinal=ordinal,
                         kind="paragraph", text=text))
        db.add(V2Attribution(id=f"attr-{ordinal}", segment_id=segment_id, version=1, speaker=role,
                             span_start=0, span_end=len(text), source="operator"))
    for role in dict(lines):
        db.add(Character(book_id="book", name=role, actor_name="Исполнитель А"))
    db.flush()
    from app.services.role_identity import chapter_roles
    identities = chapter_roles(db, "chapter", with_cast=True)
    for row in db.query(V2Attribution):
        row.role_ref = identities.ref(row.speaker)
    db.flush()


def take(db, role, texts, matches, *, identity="take", order=0, score=1., mode="", actor="Исполнитель А",
         status="done", source=None, start=10.):
    from app.services.role_identity import chapter_roles
    from app.services.speech_parts import speech_and_narration

    identities = chapter_roles(db, "chapter", with_cast=True)
    texts = texts if identities.is_narrator(role) else [speech_and_narration(text)[0] for text in texts]
    audio = AudioFile(id=identity, role_book_id="book", role_ref=identities.ref(role), book_code="ES",
                      chapter="Первая глава", role=role, actor_name=actor, kind="take",
                      original_filename="secret-person@example.test.wav", canonical_filename="private.wav",
                      stored_key=f"secret-storage/{identity}.wav", size_bytes=1, mime_type="audio/wav",
                      duration_seconds=100, uploaded_at=EPOCH + timedelta(seconds=order),
                      correction_mode=mode)
    lines = [{"text": text, "matched": matched, "score": score,
              "start": start + i * 5 if matched else None, "end": start + 2. + i * 5 if matched else None,
              **({"source_audio_file_id": source} if source else {})}
             for i, (text, matched) in enumerate(zip(texts, matches))]
    job = AsrJob(id=f"job-{identity}", audio_file_id=identity, chapter_id="chapter", status=status,
                 expected_role=role, alignment_json=json.dumps({"lines": lines}),
                 error_message="private-contact@example.test", created_at=audio.uploaded_at)
    db.add_all([audio, job])
    db.flush()
    return audio, job


def test_missing_role_html_is_escaped_private_and_self_contained(studio, tmp_path):
    script(studio, [("Голос <А>", '— Скажите <script>alert("x")</script> & уходите.'),
                    ("Чужая роль", "— Соседняя тайная реплика.")])
    result = export_reports(studio, "chapter", tmp_path / "reports")
    first = Path(result["reports"][0]["file"]).read_text()
    assert result["sent"] is False
    assert len(result["reports"]) == 2
    assert result["reports"][0]["missing_paragraphs"] == 1
    assert "Голос &lt;А&gt;" in first and "&lt;script&gt;" in first
    assert "<script>" not in first and "Чужая роль" not in first and "Соседняя тайная" not in first
    assert "Исполнитель" not in first and "example.test" not in first
    assert "src=" not in first and "href=" not in first
    assert "требуется прослушивание" in first and "Время сборки приблизительное" in first
    assert "не подтверждает оговорку" in first
    assert Path(result["reports"][0]["file"]).name == "role-001.html"
    assert Path(result["reports"][0]["file"]).stat().st_mode & 0o777 == 0o600
    json.dumps(result)


def test_last_fix_removes_old_weak_issue_and_keeps_source_times(studio):
    text = "— Пора возвращаться домой."
    script(studio, [("Голос А", text)])
    take(studio, "Голос А", [text], [True], identity="old", score=.65)
    take(studio, "Голос А", [text], [True], identity="fix", order=1, score=.98, start=30.)
    report = build_reports(studio, "chapter")[0]
    assert report["missing_paragraphs"] == report["review_pieces"] == 0
    assert report["lines"][0]["status"] == "placed"
    source = report["lines"][0]["sources"][0]
    assert 20 < source["start"] <= 30 < 32 <= source["end"]


def test_stale_unused_history_does_not_warn_after_complete_new_fix(studio):
    text = "— Проверьте уже исправленную строку."
    script(studio, [("Голос А", text)])
    _, old_job = take(studio, "Голос А", [text], [True], identity="old")
    old_job.alignment_json = "{}"
    take(studio, "Голос А", [text], [True], identity="fix", order=1)
    report = build_reports(studio, "chapter")[0]
    assert not report["warnings"] and report["missing_paragraphs"] == 0




def test_weak_selected_source_needs_listening_not_confirmed_error(studio):
    text = "— Посмотрим на старую дорогу."
    script(studio, [("Голос А", text)])
    take(studio, "Голос А", [text], [True], score=.65)
    report = build_reports(studio, "chapter")[0]
    assert report["lines"][0]["status"] == "review" and report["review_pieces"] == 1


def test_current_cast_excludes_old_actor_and_cross_chapter_jobs(studio):
    text = "— Здесь нужна новая запись."
    script(studio, [("Голос А", text)])
    take(studio, "Голос А", [text], [True], actor="Прежний исполнитель")
    _, job = take(studio, "Голос А", [text], [True], identity="foreign")
    job.chapter_id = "other-chapter"
    studio.flush()
    report = build_reports(studio, "chapter")[0]
    assert report["missing_paragraphs"] == 1 and report["warnings"]


def test_fragments_in_same_paragraph_count_as_one_role_line(studio):
    text = "— Первый фрагмент. Потом второй фрагмент."
    script(studio, [("Голос А", text)])
    first = studio.get(V2Attribution, "attr-0")
    split = text.index("Потом")
    first.span_end = split
    studio.add(V2Attribution(id="attr-second", segment_id="chapter:00000", version=1,
                             speaker="Голос А", role_ref=first.role_ref, span_start=split, span_end=len(text), source="operator"))
    studio.flush()
    from app.services.asr_run import expected_lines

    texts = expected_lines(studio, "chapter", "Голос А")
    take(studio, "Голос А", texts, [True, False])
    report = build_reports(studio, "chapter")[0]
    assert len(report["lines"]) == 2 and report["paragraphs"] == 1 and report["missing_paragraphs"] == 1


def test_full_replacement_blocks_history_then_later_patch_restores_line(studio):
    texts = ["Солнечный свет заполнял пустую комнату.", "За высоким окном начинался новый день."]
    script(studio, [("Рассказчик", text) for text in texts])
    take(studio, "Рассказчик", texts, [True, True], identity="old")
    take(studio, "Рассказчик", texts, [True, False], identity="full", order=1, mode="full")
    report = build_reports(studio, "chapter")[0]
    assert report["missing_paragraphs"] == 1
    take(studio, "Рассказчик", texts, [False, True], identity="patch", order=2, mode="patch")
    report = build_reports(studio, "chapter")[0]
    assert report["missing_paragraphs"] == 0
    assert len({source["label"] for row in report["lines"] for source in row["sources"]}) == 2
    take(studio, "Рассказчик", texts, [True, False], identity="new-full", order=3, mode="full")
    assert build_reports(studio, "chapter")[0]["missing_paragraphs"] == 1


def test_superseded_borrowed_source_cannot_cover_full_replacement(studio):
    text = "Солнечный свет заполнял пустую комнату."
    script(studio, [("Рассказчик", text)])
    take(studio, "Рассказчик", [text], [True], identity="old")
    take(studio, "Рассказчик", [text], [True], identity="full", order=1, mode="full", source="old")
    assert build_reports(studio, "chapter")[0]["missing_paragraphs"] == 1




@pytest.mark.parametrize("alignment", ["[]", "{", '{"lines": [null]}', '{"lines": [{"text": "Старый текст", "matched": true}]}'])
def test_broken_or_stale_snapshot_is_uncertainty_not_wrong_script(studio, alignment):
    text = "— Совсем новый текст сценария."
    script(studio, [("Голос А", text)])
    _, job = take(studio, "Голос А", [text], [True])
    job.alignment_json = alignment
    studio.flush()
    report = build_reports(studio, "chapter")[0]
    assert report["missing_paragraphs"] == 1 and len(report["warnings"]) == 1
    assert report["lines"][0]["text"] == text


@pytest.mark.parametrize("status", ["failed", "queued", "running"])
def test_unfinished_asr_never_looks_clean_or_leaks_diagnostics(studio, tmp_path, status):
    text = "— Послушайте эту строку."
    script(studio, [("Голос А", text)])
    take(studio, "Голос А", [text], [True], status=status)
    result = export_reports(studio, "chapter", tmp_path / "reports")
    report = result["reports"][0]
    assert report["missing_paragraphs"] == 1 and report["warnings"] == 1
    html = Path(report["file"]).read_text()
    assert "private-contact" not in html and "private.wav" not in html and "secret-storage" not in html


def test_export_only_reads_database_does_not_flush_or_access_audio(studio, tmp_path, monkeypatch):
    from app.services import audio_storage

    text = "— Проверьте только метаданные."
    script(studio, [("Голос А", text)])
    take(studio, "Голос А", [text], [True])
    studio.commit()
    chapter = studio.get(ScriptChapter, "chapter")
    chapter.status = "draft"

    def forbidden(*args, **kwargs):
        pytest.fail("Запрещено читать звук, отправлять сообщения или сохранять изменения")

    monkeypatch.setattr(audio_storage, "resolve_path", forbidden)
    monkeypatch.setattr(studio, "flush", forbidden)
    statements = []

    def check_sql(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement)
        assert statement.lstrip().split()[0].upper() in {"SELECT", "PRAGMA"}

    event.listen(studio.bind, "before_cursor_execute", check_sql)
    try:
        export_reports(studio, "chapter", tmp_path / "reports")
    finally:
        event.remove(studio.bind, "before_cursor_execute", check_sql)
    assert statements and chapter in studio.dirty


def test_export_refuses_nonempty_target_and_symlink_without_modifying(studio, tmp_path):
    script(studio, [("Голос А", "— Прочитайте строку.")])
    target = tmp_path / "reports"
    target.mkdir()
    prior = target / "existing.html"
    prior.write_text("Сохранено")
    with pytest.raises(FileExistsError):
        export_reports(studio, "chapter", target)
    assert prior.read_text() == "Сохранено" and list(target.iterdir()) == [prior]
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(FileExistsError):
        export_reports(studio, "chapter", link)


def test_empty_target_and_book_guard(studio, tmp_path):
    script(studio, [("Голос А", "— Прочитайте строку.")])
    target = tmp_path / "reports"
    target.mkdir()
    with pytest.raises(ValueError, match="chapter_book_mismatch"):
        export_reports(studio, "chapter", target, book_id="foreign")
    assert not list(target.iterdir())
    assert export_reports(studio, "chapter", target, book_id="book")["reports"]
    with pytest.raises(ValueError, match="chapter_not_found"):
        build_reports(studio, "absent")


def test_cli_opens_existing_database_readonly(studio, tmp_path, capsys):
    script(studio, [("Голос А", "— Прочитайте строку.")])
    studio.commit()
    database = tmp_path / "input # ?.db"
    connection = sqlite3.connect(database)
    studio.connection().connection.driver_connection.backup(connection)
    connection.close()
    before = database.read_bytes()
    assert main(["--database", str(database), "--chapter-id", "chapter", "--book-id", "book",
                 "--output-dir", str(tmp_path / "reports")]) == 0
    assert database.read_bytes() == before
    assert json.loads(capsys.readouterr().out)["sent"] is False


def test_typed_character_named_narrator_does_not_merge_with_system(studio):
    from app.services.role_identity import NARRATOR_REF, chapter_roles
    script(studio, [("Narrator", "— A fictional character speaks."),
                    ("Рассказчик", "The afternoon light filled the room.")])
    identities = chapter_roles(studio, "chapter", with_cast=True)
    assert identities.ref("Narrator").startswith("character:")
    assert identities.ref("Рассказчик") == NARRATOR_REF
    reports = build_reports(studio, "chapter")
    assert len(reports) == 2
    assert len({report["role_ref"] for report in reports}) == 2
    assert reports[0]["lines"][0]["text"] != reports[1]["lines"][0]["text"]


def test_foreign_typed_audio_does_not_cover_this_book(studio):
    text = "— Проверьте владельца записи."
    script(studio, [("Голос А", text)])
    audio, _ = take(studio, "Голос А", [text], [True])
    audio.role_book_id = "other-book"
    studio.flush()
    assert build_reports(studio, "chapter")[0]["missing_paragraphs"] == 1
