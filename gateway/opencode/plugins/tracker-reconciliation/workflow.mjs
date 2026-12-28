const sha = /^[0-9a-f]{40}$/
const issue = (value) => Number.isSafeInteger(value) && value > 0

export function mergeHint(tool, input) {
  if (tool === "github_merge_pull_request" || tool === "merge_pull_request") return true
  if (tool === "litellm_tools_mcp_tool_call") {
    return ["github-merge_pull_request", "github-merge-pull-request"].includes(input?.tool_name)
  }
  return (tool === "shell" || tool === "bash") && typeof input?.command === "string" &&
    /^\s*(?:gh|\/[^\s'";|&]*\/gh)[ \t]+pr[ \t]+merge(?:\s|$)/.test(input.command)
}

function ids(values) {
  return Array.isArray(values) ? values.filter(issue) : []
}

function indirectIds(report) {
  const value = report?.indirect_evidence
  if (Array.isArray(value)) return ids(value.map(row => typeof row === "number" ? row : row?.number ?? row?.issue))
  if (value && typeof value === "object" && Array.isArray(value.issues)) {
    return ids(value.issues.map(row => typeof row === "number" ? row : row?.number ?? row?.issue))
  }
  return ids(report?.indirect_evidence_issues ?? report?.inspect_indirect_evidence)
}

function coverage(report) {
  const value = report?.criterion_coverage
  if (!value || typeof value !== "object") return undefined
  const keys = ["verified", "unfinished", "unreviewed", "ambiguous"]
  if (!keys.every(key => Number.isSafeInteger(value[key]) && value[key] >= 0)) return undefined
  const totals = keys.map(key => `${value[key]} ${key}`).join(", ")
  const rows = Array.isArray(value.issues) ? value.issues.filter(row => issue(row?.number) &&
    keys.every(key => Number.isSafeInteger(row[key]) && row[key] >= 0)).slice(0, 16) : []
  return [totals, ...(rows.length ? [rows.map(row =>
    `#${row.number}: ${keys.map(key => `${row[key]} ${key}`).join(", ")}`).join("; ")] : [])]
}

function numbered(values) {
  return values.length ? values.slice(0, 16).map(id => `#${id}`).join(", ") +
    (values.length > 16 ? ` (+${values.length - 16} more)` : "") : "none"
}

function merges(values) {
  return Array.isArray(values) ? values.filter(row => issue(row?.pr) &&
    typeof row.merge_sha === "string" && sha.test(row.merge_sha)) : []
}

export function summarize(result) {
  const refusal = "No tracker writes or completion claims: criterion evidence is not verified."
  const update = result?.reconciliation
  const report = result?.inventory
  if (result?.result !== "ok" || !report || typeof result.observed_main_sha !== "string" ||
      !sha.test(result.observed_main_sha)) {
    const caution = update?.result === "failed"
      ? "Automatic reconciliation did not finish; inspect the local status for conflicts, denied writes, or partial updates."
      : refusal
    return `Tracker catch-up unavailable; do not treat this as clearance. ${caution}`
  }
  const changed = merges(result.audited)
  const saved = merges(result.saved_merges)
  const show = (rows) => rows.length ? rows.slice(-8).map(row => `PR #${row.pr} at ${row.merge_sha}`).join(", ") +
    (rows.length > 8 ? ` (${rows.length} total)` : "") : "none"
  const state = ["open", "closed"].includes(report.roadmap_19?.state) ? report.roadmap_19.state : "missing"
  const detail = result?.inventory_detail && typeof result.inventory_detail === "object"
    ? result.inventory_detail : undefined
  const targets = ids(update?.issues)
  const coverageLines = coverage(detail)
  const ambiguityReport = detail ?? report
  const ambiguities = Number.isSafeInteger(ambiguityReport?.criterion_coverage?.ambiguous) &&
    ambiguityReport.criterion_coverage.ambiguous > 0 ||
    (Array.isArray(ambiguityReport?.indirect_evidence?.ambiguous_references) &&
     ambiguityReport.indirect_evidence.ambiguous_references.length > 0)
  const closed = ids(update?.closed)
  const wouldClose = ids(update?.would_close)
  const progress = update?.main_sha === result.observed_main_sha && issue(update?.pr) && targets.length
    ? ({
        applied: `Verified reconciliation applied for PR #${update.pr}: checklists ${numbered(targets)}; roadmap #19 refreshed. ${closed.length ? `Closed ${numbered(closed)}.` : "No issues closed."}`,
        replayed: `Verified reconciliation already recorded for PR #${update.pr}: checklists ${numbered(targets)}. No writes on replay.`,
        planned: `Verified reconciliation preview for PR #${update.pr}: checklists ${numbered(targets)} and roadmap #19.${wouldClose.length ? ` Would close ${numbered(wouldClose)}.` : ""} No writes in this preview.`,
      })[update.result] : undefined
  const ambiguityGuard = ambiguities
    ? "Tracker ambiguity guard: ambiguous criteria or references require human review and are not completion proof." : undefined
  const unmapped = Array.isArray(update?.unmapped) ? [...new Set(ids(update.unmapped.map(row => row?.issue)))] : []
  const counts = Array.isArray(update?.criteria) ? update.criteria.filter(row =>
    targets.includes(row?.issue) && Number.isSafeInteger(row.verified) && row.verified >= 0 &&
    Number.isSafeInteger(row.unfinished) && row.unfinished >= 0) : []
  return [
    `Tracker reconciliation preview at ${result.observed_main_sha}.`,
    `New merge previews: ${show(changed)}. Previously saved merge previews: ${show(saved)}.`,
    `Roadmap #19: ${state}. Open issues needing review: ${numbered(ids(report.needs_review))}.`,
    `Tracker overlap leads: ${numbered(ids(report.overlap_candidates))}. Proposed-title overlap leads: ${numbered(ids(report.proposed_title_candidates))}.`,
    `Tracker indirect evidence leads: ${numbered(indirectIds(detail ?? report))}.`,
    ...(coverageLines ? coverageLines.map((line, index) =>
      `${index ? "Tracker criterion coverage by issue" : "Tracker criterion coverage"}: ${line}.`) : []),
    ...(ambiguityGuard ? [ambiguityGuard] : []),
    progress ?? refusal,
    ...(update?.result === "missing" ? ["No private delivery evidence for the current tip."] : []),
    ...(update?.result === "no_targets" ? ["Delivery evidence yielded no unchecked checklist targets."] : []),
    ...(unmapped.length ? [`Verified claims without an exact task match need review: ${numbered(unmapped)}.`] : []),
    ...(progress && counts.length ? [`Tracker criterion counts: ${counts.slice(0, 16).map(row =>
      `#${row.issue}: ${row.verified} verified, ${row.unfinished} unfinished${row.review_incomplete === true ? ", review incomplete" : ""}`
    ).join("; ")}.`] : []),
    "Treat merges and overlaps as leads, not proof. Review remaining criteria before assigning work. If asked to report the preview, show this summary and any evidence limitations to the user.",
  ].join("\n")
}
