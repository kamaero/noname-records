"""Снимок сборки и редакторские решения переживают повтор постановки задачи."""
from sqlalchemy import Column, Table, String, Text, DateTime, Integer
from sqlalchemy import MetaData

# Bootstrap старой установки не должен незаметно получить новую схему.
# Эти таблицы появляются только при явной миграции локальной проверки.
metadata = MetaData()

reports = Table("chapter_speech_reports", metadata,
    Column("id", String(36), primary_key=True),
    Column("chapter_id", String(36), nullable=False, index=True),
    Column("label", Text, nullable=False),
    Column("snapshot", Text, nullable=False),
    Column("status", String(20), nullable=False),
    Column("reason", Text, nullable=False, default=""),
    Column("lease", String(36), nullable=False, default=""),
    Column("next_at", DateTime, nullable=False),
    Column("created_at", DateTime, nullable=False))

checks = Table("chapter_speech_checks", metadata,
    Column("report_id", String(36), primary_key=True),
    Column("clip_key", String(128), primary_key=True),
    Column("result", Text, nullable=False),
    Column("reason", Text, nullable=False, default=""))
cache = Table("chapter_speech_recognition", metadata,
    Column("id", String(64), primary_key=True),
    Column("payload", Text, nullable=False))
decisions = Table("chapter_speech_decisions", metadata,
    Column("report_id", String(36), primary_key=True),
    Column("finding_id", String(64), primary_key=True),
    Column("state", String(20), nullable=False),
    Column("selected", Integer, nullable=False),
    Column("user_id", String(36), nullable=False),
    Column("updated_at", DateTime, nullable=False))
