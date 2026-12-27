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
  const report = result?.inventory
  if (result?.result !== "ok" || !report || typeof result.observed_main_sha !== "string" ||
      !sha.test(result.observed_main_sha)) {
    return `Tracker catch-up unavailable; do not treat this as clearance. ${refusal}`
  }
  const changed = merges(result.audited)
  const saved = merges(result.saved_merges)
  const show = (rows) => rows.length ? rows.slice(-8).map(row => `PR #${row.pr} at ${row.merge_sha}`).join(", ") +
    (rows.length > 8 ? ` (${rows.length} total)` : "") : "none"
  const state = ["open", "closed"].includes(report.roadmap_19?.state) ? report.roadmap_19.state : "missing"
  return [
    `Tracker reconciliation preview at ${result.observed_main_sha}.`,
    `New merge previews: ${show(changed)}. Previously saved merge previews: ${show(saved)}.`,
    `Roadmap #19: ${state}. Open issues needing review: ${numbered(ids(report.needs_review))}.`,
    `Tracker overlap leads: ${numbered(ids(report.overlap_candidates))}. Proposed-title overlap leads: ${numbered(ids(report.proposed_title_candidates))}.`,
    refusal,
    "Treat merges and overlaps as leads, not proof. Review remaining criteria before assigning work. If asked to report the preview, show this summary and the evidence refusal to the user.",
  ].join("\n")
}
