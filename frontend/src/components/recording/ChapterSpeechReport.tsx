import { useEffect, useId, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { apiGet, apiPostJson } from "../../api/client";
import "../../v2/NarratorAudit.css";
import "./ChapterSpeechReport.css";

type State = "confirm" | "dismiss" | "accept" | "review";
type Summary = { id: string; label: string; status: string; reason?: string; created_at?: string };
type ReportList = { enabled: boolean; scope_reason?: string; reports: Summary[]; exports: Array<{ id: string; label: string }> };
type Evidence = {
  reference?: { form?: string; source?: string; annotation_source?: string; conflict?: boolean };
  acoustic?: { reason?: string; status?: string };
  independent_agreement?: boolean;
  primary?: { text?: string }; secondary?: { text?: string };
  primary_text?: string; secondary_text?: string; stress_checks?: Evidence[];
};
type Finding = {
  id: string; role: string; actor: string; kind: string; status: string;
  expected: string; heard: string; note: string; source_id: string; source_name: string;
  project_start: number | null; source_start: number | null; source_end: number | null;
  selected: boolean; decision: string; clip_key: string; evidence?: Evidence;
};
type Report = Summary & {
  reference_origin?: string;
  coverage: Array<{ role: string; actor: string; checked: number; total: number; missing: number; confirmed?: number }>;
  missing: Array<{ role?: string; text?: string; reason?: string }>;
  findings: Finding[];
  checks?: Array<{ reason?: string }>;
};

const statusNames: Record<string, string> = {
  available: "Ready to check", archived: "Archived report", excluded: "Check stopped", queued: "Queued", dispatched: "Waiting in queue", running: "Checking", waiting: "Waiting for recognition",
  waiting_local: "Waiting for recognition", partial: "Partially checked", done: "Check complete",
  complete: "Check complete", failed: "Check stopped", disabled: "Check disabled",
};
const decisions: Array<[State, string]> = [
  ["confirm", "Confirm"], ["dismiss", "Dismiss finding"],
  ["accept", "Accept spoken version"], ["review", "Return to listening"],
];
const decisionNames: Record<string, string> = { confirm: "Confirmed by editor", dismiss: "Finding dismissed", accept: "Version accepted", review: "Needs listening" };

function time(seconds: number | null) {
  if (seconds === null || !Number.isFinite(seconds)) return "unknown";
  const tenths = Math.round(Math.max(0, seconds) * 10);
  return `${Math.floor(tenths / 600)}:${String(Math.floor(tenths / 10) % 60).padStart(2, "0")}.${tenths % 10}`;
}

function reasonText(reason?: string) {
  if (!reason) return "";
  const known: Record<string, string> = {
    revision_unavailable: "This saved revision cannot be verified; no recognition was started.",
    chapter_released: "This chapter has been released. Saved reports remain available.",
    book_voiced: "This book is marked complete. Saved reports remain available.",
    session_not_assembled: "Save a chapter SESX project before starting a new check.",
    chapter_not_found: "The chapter is unavailable. Saved reports remain readable.",
    not_assembled: "Line is missing from this revision", clip_not_in_session: "Clip is missing or changed in the project",
    unsupported_session_edit: "Edits or time stretching require review",
    overlapping_session_clips: "Overlapping clips require review",
    ambiguous_session_clip: "The audible take is ambiguous",
    unverified_export_source: "The original recording could not be verified",
    waiting_local: "Local recognition is unavailable; completed results were saved",
    local_unavailable: "Local recognition is unavailable; completed results were saved",
    provider_unavailable: "Local recognition is unavailable; completed results were saved",
    stt_seam_uncertain: "Text across a long clip boundary could not be verified",
    source_or_clip_unavailable: "The source or excerpt is unavailable; this line was not checked",
    processing_unavailable: "Processing is unavailable; completed results were saved",
    acoustic_track_unavailable: "Acoustic stress evaluation is unavailable",
    acoustic_audio_fingerprint_missing: "There is no evidence binding the stress evaluation to this audio",
    acoustic_audio_fingerprint_mismatch: "The acoustic evaluation belongs to different audio",
    word_alignment_unavailable: "The word could not be aligned to audio",
    ambiguous_acoustic_word_alignment: "The acoustic word alignment is ambiguous",
    unsupported_local_audit_language: "The configured local models do not support this book language",
    reference_conflict: "Reference stress marks conflict; resolve the reference first",
  };
  return known[reason] ?? (/[А-Яа-яЁё]/.test(reason) ? reason : "This passage needs review");
}

function EvidenceView({ evidence }: { evidence?: Evidence }) {
  if (!evidence) return null;
  const references = [evidence, ...(evidence.stress_checks ?? [])].filter((item) => item.reference);
  const sourceNames: Record<string, string> = { reader: "active Reader mark", text: "stress in the text", book_dictionary: "this book’s dictionary" };
  return <details className="speech-report-evidence"><summary>Check evidence</summary>
    {references.map((item, index) => <div key={index}><p>Reference: <strong>{item.reference?.form}</strong> · {sourceNames[item.reference?.source ?? ""] ?? "Reader mark"}</p>
      {item.reference?.conflict ? <p>{reasonText("reference_conflict")}</p> : null}
      {item.acoustic?.reason ? <p>{reasonText(item.acoustic.reason)}</p> : null}</div>)}
    {evidence.primary?.text || evidence.primary_text ? <p><strong>Primary recognition:</strong> {evidence.primary?.text || evidence.primary_text}</p> : null}
    {evidence.secondary?.text || evidence.secondary_text ? <p><strong>Independent recognition:</strong> {evidence.secondary?.text || evidence.secondary_text}</p> : null}
  </details>;
}

function ReportBody({ base, id }: { base: string; id: string }) {
  const client = useQueryClient();
  const [filter, setFilter] = useState("review");
  const [selectedOnly, setSelectedOnly] = useState(false);
  const [session, setSession] = useState<File | null>(null);
  const [remapped, setRemapped] = useState("");
  const queryKey = ["chapter-speech-report", base, id];
  const report = useQuery({
    queryKey, queryFn: () => apiGet<Report>(`${base}/${encodeURIComponent(id)}`), retry: false, gcTime: 0,
    refetchInterval: (query) => ["queued", "dispatched", "running", "waiting", "waiting_local"].includes(query.state.data?.status ?? "") ? 10000 : false,
  });
  const decision = useMutation({
    mutationFn: ({ finding, state, selected }: { finding: Finding; state: State; selected: boolean }) =>
      apiPostJson(`${base}/${encodeURIComponent(id)}/decisions`, { id: finding.id, state, selected }),
    onSuccess: () => client.invalidateQueries({ queryKey }),
  });
  const markers = `${base}/${encodeURIComponent(id)}/markers`;
  const selection = selectedOnly ? "&selected=true" : "";
  const remap = useMutation({
    mutationFn: async () => {
      if (!session) throw new Error("Choose a saved SESX project");
      const body = new FormData();
      body.append("file", session);
      const response = await fetch(`${base}/${encodeURIComponent(id)}/remap${selectedOnly ? "?selected=true" : ""}`, { method: "POST", credentials: "include", body });
      if (!response.ok) throw new Error("Markers could not be remapped. Check the project and try again.");
      return URL.createObjectURL(await response.blob());
    },
    onSuccess: (url) => setRemapped(url),
  });
  useEffect(() => () => { if (remapped) URL.revokeObjectURL(remapped); }, [remapped]);
  useEffect(() => { setRemapped(""); }, [selectedOnly, session, report.dataUpdatedAt]);

  if (report.isPending) return <p role="status">Loading report…</p>;
  if (report.isError) return <p role="alert">The report could not be loaded. <button className="btn btn-sm" type="button" onClick={() => void report.refetch()}>Retry</button></p>;
  const data = report.data;
  const findings = data.findings.filter((finding) => filter === "all" || (filter === "confirmed" ? finding.decision === "confirm" : !finding.decision || finding.decision === "review"));
  const sources = [...new Map(data.findings.filter((f) => f.source_id).map((f) => [f.source_id, f.source_name])).entries()];
  const actors = new Map<string, { actor: string; roles: string[]; checked: number; total: number; missing: number; confirmed: number }>();
  for (const row of data.coverage) {
    const key = row.actor || row.role;
    const value = actors.get(key) ?? { actor: row.actor || row.role, roles: [], checked: 0, total: 0, missing: 0, confirmed: 0 };
    value.roles.push(row.role); value.checked += row.checked; value.total += row.total;
    value.missing += row.missing; value.confirmed += row.confirmed ?? 0; actors.set(key, value);
  }
  const checkReasons = [...new Set((data.checks ?? []).map((check) => check.reason).filter(Boolean))];
  return <div aria-busy={report.isFetching}>
    <p><strong>{statusNames[data.status] ?? "Report saved"}</strong>{data.reason ? ` · ${reasonText(data.reason)}` : ""}</p>
    {data.reference_origin === "current_reader_for_verified_export" ? <p className="v2r-narrator-audit-hint">This saved project was compared with the current Reader. These marks may have changed after recording; they do not prove which instructions the actor originally saw.</p> : null}
    <p className="v2r-narrator-audit-hint">Model findings need your decision. Confirm stress only after listening. Actors do not receive this report automatically.</p>
    <ul className="speech-report-coverage" aria-label="Coverage by actor">
      {[...actors.entries()].map(([key, row]) => <li key={key}><strong>{row.actor}</strong> · {row.roles.join(", ")}<span className="num">Checked {row.checked} of {row.total} · confirmed by editor {row.confirmed}{row.missing ? ` · skipped ${row.missing}` : ""}</span></li>)}
    </ul>
    {data.missing.length ? <details className="v2r-narrator-audit-instructions"><summary>Skipped passages · {data.missing.length}</summary><ul>
      {data.missing.map((row, i) => <li key={i}><strong>{row.role}</strong>{row.text ? ` · ${row.text}` : ""}<p className="v2r-narrator-audit-hint">{reasonText(row.reason)}</p></li>)}
    </ul></details> : null}
    {checkReasons.length ? <details className="v2r-narrator-audit-instructions"><summary>What could not be evaluated</summary><ul>{checkReasons.map((reason) => <li key={reason}>{reasonText(reason)}</li>)}</ul></details> : null}
    <label className="v2r-narrator-audit-chapter">Show
      <select className="v2r-select" value={filter} onChange={(event) => setFilter(event.target.value)}>
        <option value="review">Needs decision</option><option value="confirmed">Confirmed</option><option value="all">All findings</option>
      </select>
    </label>
    {decision.isError ? <p role="alert">Your decision was not saved. Try again.</p> : null}
    {!findings.length ? <p>{data.findings.length ? "No findings in this group." : "No findings yet. Check the coverage above."}</p> : null}
    <ol className="v2r-narrator-audit-findings">
      {findings.map((finding) => <li key={finding.id}>
        <h3>{finding.role}{finding.actor ? ` · ${finding.actor}` : ""}</h3>
        <p className="v2r-narrator-audit-hint">{finding.kind === "stress" ? "Stress" : "Text comparison"} · {decisionNames[finding.decision] ?? (finding.kind === "stress" ? "Needs listening" : "Decision pending")}</p>
        {finding.kind === "lexical" && (finding.status === "confirmed" || finding.evidence?.independent_agreement) ? <p>Two independent recognitions agree.{!finding.decision || finding.decision === "review" ? " The editor’s decision is pending." : ""}</p> : null}
        <p><strong>Script:</strong> {finding.expected}</p>
        {finding.heard ? <p><strong>Recognized:</strong> {finding.heard}</p> : null}
        {finding.note ? <p>{finding.note}</p> : null}
        <EvidenceView evidence={finding.evidence} />
        <p className="v2r-narrator-audit-hint">Project: <span className="num">{time(finding.project_start)}</span><br />{finding.source_name} · source: <span className="num">{time(finding.source_start)}–{time(finding.source_end)}</span></p>
        {finding.clip_key ? <audio className="speech-report-audio" controls preload="none" aria-label={`Listen to line: ${finding.role}`} src={`${base}/${encodeURIComponent(id)}/audio/${encodeURIComponent(finding.clip_key)}?finding=${encodeURIComponent(finding.id)}`} /> : <p>The listening excerpt is unavailable.</p>}
        <div className="speech-report-actions" role="group" aria-label={`Decision for finding: ${finding.role}`}>
          {decisions.filter(([state]) => state !== finding.decision).map(([state, label]) => <button className="btn btn-sm" type="button" key={state} disabled={decision.isPending || report.isFetching} onClick={() => decision.mutate({ finding, state, selected: finding.selected })}>{label}</button>)}
        </div>
        <label className="speech-report-choice"><input type="checkbox" checked={finding.selected} disabled={decision.isPending || report.isFetching} onChange={(event) => decision.mutate({ finding, state: (finding.decision || "review") as State, selected: event.target.checked })} />Select for rerecording</label>
      </li>)}
    </ol>
    <details className="v2r-narrator-audit-instructions"><summary>Markers for editing and rerecording</summary>
      <label className="speech-report-choice"><input type="checkbox" checked={selectedOnly} onChange={(event) => setSelectedOnly(event.target.checked)} />Selected passages only</label>
      <p className="v2r-narrator-audit-hint">Otherwise, exports contain editor-confirmed passages. The CSV uses this revision’s project timeline; each TXT uses its named original WAV.</p>
      <div className="v2r-narrator-audit-downloads"><a className="btn btn-sm" href={`${markers}?format=audition${selection}`} download>Audition project markers (CSV)</a></div>
      <ul className="speech-report-sources">{sources.map(([sourceId, name]) => <li key={sourceId}><span>{name}</span><a className="btn btn-sm" href={`${markers}?format=audacity&source_id=${encodeURIComponent(sourceId)}${selection}`} download>Labels for this WAV (TXT)</a></li>)}</ul>
      <p>Audition: File → Import → Markers from File. Audacity: open the matching WAV, then File → Import → Labels and its TXT.</p>
      <form className="speech-report-remap" onSubmit={(event) => { event.preventDefault(); remap.mutate(); }}>
        <label>Markers for your edited project<input type="file" accept=".sesx" onChange={(event) => setSession(event.target.files?.[0] ?? null)} /></label>
        <p className="v2r-narrator-audit-hint">Choose your saved SESX. Changed or ambiguous clips do not receive precise markers.</p>
        <button className="btn btn-sm" type="submit" disabled={!session || remap.isPending}>{remap.isPending ? "Remapping…" : "Remap from SESX"}</button>
        {remap.isError ? <p role="alert">{remap.error.message}</p> : null}
        {remapped ? <a className="btn btn-sm" href={remapped} download="speech-markers-remapped.csv">Download markers for your project</a> : null}
      </form>
    </details>
  </div>;
}

function AdminReport({ chapterId }: { chapterId: string }) {
  const heading = useId();
  const client = useQueryClient();
  const [reportId, setReportId] = useState("");
  const [exportId, setExportId] = useState("");
  const base = `/api/v2/chapters/${encodeURIComponent(chapterId)}/speech-reports`;
  const queryKey = ["chapter-speech-reports", chapterId];
  const list = useQuery({ queryKey, queryFn: () => apiGet<ReportList>(base), retry: false, gcTime: 0 });
  const start = useMutation({
    mutationFn: () => apiPostJson<{ id: string }>(base, { export_id: exportId || list.data?.exports[0]?.id }),
    onSuccess: async (result) => { setReportId(result.id); await client.invalidateQueries({ queryKey }); },
  });
  const selected = reportId || list.data?.reports[0]?.id || "";
  return <section className="v2r-narrator-audit speech-report" aria-labelledby={heading}>
    <div className="v2r-narrator-audit-heading"><h2 id={heading}>Speech across all roles</h2><button className="btn btn-sm" type="button" disabled={list.isFetching} onClick={() => { void list.refetch(); void client.invalidateQueries({ queryKey: ["chapter-speech-report", base] }); }}>Refresh</button></div>
    {list.isPending ? <p role="status">Loading chapter checks…</p> : list.isError ? <p role="alert">Speech checks are unavailable. Try refreshing.</p> : <>
      {!list.data.enabled ? <p className="v2r-narrator-audit-hint">{list.data.scope_reason ? reasonText(list.data.scope_reason) : "Local checking is disabled. Saved reports are available below."}</p> : null}
      {list.data.enabled && list.data.exports.length ? <div className="speech-report-actions">
        <label className="v2r-narrator-audit-chapter">Revision<select className="v2r-select" value={exportId || list.data.exports[0].id} onChange={(event) => setExportId(event.target.value)}>{list.data.exports.map((item) => <option value={item.id} key={item.id}>{item.label}</option>)}</select></label>
        <button className="btn btn-sm" type="button" disabled={!list.data.enabled || start.isPending} onClick={() => start.mutate()}>{start.isPending ? "Starting…" : "Check revision"}</button>
      </div> : list.data.enabled ? <p>Checking becomes available after a chapter revision is saved.</p> : null}
      {start.isError ? <p role="alert">The check could not be started. Try again.</p> : null}
      {list.data.reports.length ? <label className="v2r-narrator-audit-chapter">Report<select className="v2r-select" value={selected} onChange={(event) => setReportId(event.target.value)}>{list.data.reports.map((item) => <option key={item.id} value={item.id}>{item.label} · {statusNames[item.status] ?? "Saved"}</option>)}</select></label> : null}
      {selected ? <ReportBody key={selected} base={base} id={selected} /> : null}
    </>}
  </section>;
}

export function ChapterSpeechReport({ chapterId, isAdmin }: { chapterId: string; isAdmin: boolean }) {
  // Дикторская поверхность не монтирует запросы и не получает чужие результаты.
  return isAdmin ? <AdminReport key={chapterId} chapterId={chapterId} /> : null;
}
