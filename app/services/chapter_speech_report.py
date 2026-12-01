"""Время замечания привязано к произнесению и переводится в шкалу выбранной сборки."""
import csv
import io
import json
import math
from collections import defaultdict

from sqlalchemy import select
from app.services.chapter_speech_tables import reports, checks, decisions


def get_row(db, chapter_id, rid):
    return db.execute(select(reports).where(reports.c.chapter_id == chapter_id,
                                             reports.c.id == rid)).mappings().first()


def view(db, row, snapshot=None):
    snapshot = snapshot if snapshot is not None else json.loads(row["snapshot"])
    outcomes = {r.clip_key: r for r in db.execute(select(checks).where(checks.c.report_id == row["id"]))}
    edits = {r.finding_id: r for r in db.execute(select(decisions).where(decisions.c.report_id == row["id"]))}
    coverage = defaultdict(lambda: dict(checked=0, total=0, missing=0, confirmed=0))
    missing = list(snapshot["missing"])
    for item in missing:
        group = coverage[(item.get("role", ""), item.get("actor", ""))]
        group["missing"] += 1
        group["total"] += 1
    findings = []
    for clip in snapshot["clips"]:
        group = coverage[(clip["role"], clip["actor"])]
        group["total"] += 1
        result = outcomes.get(clip["key"])
        if result is None:
            continue
        if result.reason:
            missing.append(dict(role=clip["role"], text=clip["text"], reason=result.reason))
            group["missing"] += 1
            continue
        group["checked"] += 1
        for item in json.loads(result.result):
            left, right = item["start"], item["end"]
            timed = all(isinstance(t, (int, float)) and math.isfinite(t) for t in (left, right))
            timed = timed and 0 <= left <= right <= clip["source_out"] - clip["source_in"] + .001
            edit = edits.get(item["id"])
            decision = edit.state if edit else ""
            group["confirmed"] += int(decision == "confirm")
            findings.append(dict(item, clip_key=clip["key"], role=clip["role"], actor=clip["actor"],
                source_id=clip["source_id"], source_name=clip["source_name"], decision=decision,
                selected=bool(edit and edit.selected), project_start=clip["start"]+left if timed else None,
                project_end=clip["start"]+right if timed else None,
                source_start=clip["source_in"]+left if timed else None,
                source_end=clip["source_in"]+right if timed else None))
    groups = [dict(role=role, actor=actor, **counts) for (role, actor), counts in sorted(coverage.items())]
    return {**{k: row[k] for k in ("id","label","status","reason","created_at")}, "coverage": groups,
            "missing": missing, "findings": findings, "reference_origin": snapshot.get("reference_origin", "publication_snapshot")}


def _clock(t):
    millis = round(t * 1000)
    minutes, rest = divmod(millis, 60000)
    return f"{minutes}:{rest//1000:02}.{rest%1000:03}"


def markers(report, fmt, source_id, selected):
    output = io.StringIO(newline="")
    writer = csv.writer(output, delimiter="\t", lineterminator="\r\n")
    if fmt == "audition":
        writer.writerow(["Name", "Start", "Duration", "Time Format", "Type", "Description"])
    for f in report["findings"]:
        if not (f["selected"] if selected else f["decision"] == "confirm"):
            continue
        if f["source_start"] is None or (fmt == "audacity" and f["source_id"] != source_id):
            continue
        label = " ".join((f["role"] + " · " + f["expected"] + (" → " + f["heard"] if f["heard"] else "")).split())
        if fmt == "audition":
            writer.writerow(["Speech · "+label, _clock(f["project_start"]), _clock(f["project_end"]-f["project_start"]),
                             "decimal", "Cue", "Speech check"])
        else:
            output.write(f'{f["source_start"]:.6f}\t{f["source_end"]:.6f}\t{label}\n')
    return output.getvalue().encode("utf-8-sig" if fmt == "audition" else "utf-8")
