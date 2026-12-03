export const meta = {
  name: 'lit-search-snowball',
  description: 'Citation snowballing until saturation: backward + forward citations and S2 recommendations from included papers, title triage, dual screening, stop rule',
  whenToUse: 'Phase 2 of the lit-search skill, after the search workflow has produced included.jsonl',
  phases: [
    { title: 'Expand', detail: 'references, citations, recommendations of newly included papers' },
    { title: 'Dedup' },
    { title: 'Triage', detail: 'title-only triage of large candidate sets' },
    { title: 'Screen', detail: 'two blind screeners per chunk' },
    { title: 'Merge', detail: 'decisions and stop rule' },
  ],
}

// args: { run, py, lit, prompts, start_round=1, max_rounds=4, batch_size=25, max_cites=500,
//         chunk_size=30, triage_threshold=300, max_screen=2500, min_new_abs=3, min_new_frac=0.02,
//         dry_needed=2, agent_cap=850, recommend=true, min_tier=0 (expand only papers with tier >= N) }
const A = args || {}
// Model policy: the many mechanical or per-item agents (command runners, searchers, triage, screeners, tier
// graders, readers, judges) run on Sonnet; the few judgment-heavy single agents (completeness critic, theme
// planner, section writers, finalizer) run on Opus. Override with args.models = {bulk, key}; null = session model.
const MODELS = Object.assign({ bulk: 'sonnet', key: 'opus' }, A.models || {})
const KEY_STAGE = /^(completeness-critic|theme-planner|write:|finalize)/
function call(p, o) {
  o = o || {}
  const m = o.model || (KEY_STAGE.test(o.label || '') ? MODELS.key : MODELS.bulk)
  return agent(p, m ? { ...o, model: m } : o)
}
if (!A.run || !A.lit || !A.prompts) throw new Error('args must include run, lit, prompts')
const PY = A.py || 'python'
const CH = A.chunk_size || 30
const TRI = 100
const CTX = `RUN=${A.run}\nPY=${PY}\nLIT=${A.lit}\nCall the CLI exactly as: ${PY} "${A.lit}" <command> ... (always quote paths).`
const JSON_LINE_SCHEMA = {
  type: 'object',
  properties: { ok: { type: 'boolean' }, json: { type: 'string' }, error: { type: 'string' } },
  required: ['ok', 'json'],
}
const SCREEN_SCHEMA = {
  type: 'object',
  properties: { chunk: { type: 'integer' }, screener: { type: 'string' }, include: { type: 'integer' }, uncertain: { type: 'integer' }, exclude: { type: 'integer' }, saved: { type: 'boolean' } },
  required: ['chunk', 'screener', 'saved'],
}
let agents = 0
async function counted(p, o) { agents++; return call(p, o) }
function parseJson(r, what) {
  if (!r || !r.ok) { log(`${what} failed: ${r && r.error}`); return null }
  try { return JSON.parse(r.json) } catch (e) { log(`${what}: could not parse output`); return null }
}
async function runCmd(cmd, label, phaseName, note) {
  const r = await counted(
    `${CTX}\n\nRun exactly this command with the Bash tool (timeout 600000 ms; if it would exceed 10 minutes run it in the background and wait):\n${cmd}\n\n${note || ''}\nDo not run anything else. Return ok=true and the LAST JSON line it printed verbatim in "json"; if it failed, ok=false and the error text.`,
    { label, phase: phaseName, schema: JSON_LINE_SCHEMA, effort: 'low' })
  return parseJson(r, label)
}

const start = A.start_round || 1
const maxRounds = A.max_rounds || 4
const history = []
let dry = 0, stop = null, round = start

while (true) {
  if (agents > (A.agent_cap || 850)) { stop = 'paused_agent_cap'; break }
  const plan = await runCmd(`${PY} "${A.lit}" snowball-plan --run "${A.run}" --round ${round} --batch-size ${A.batch_size || 25} --min-tier ${A.min_tier || 0}`, `plan:r${round}`, 'Expand')
  if (!plan) { stop = 'error'; break }
  if (!plan.sources) { stop = 'nothing_to_expand'; break }
  log(`round ${round}: expanding ${plan.sources} papers in ${plan.batches} batches`)
  const jobs = Array.from({ length: plan.batches }, (_, b) => () => runCmd(
    `${PY} "${A.lit}" snowball --run "${A.run}" --round ${round} --batch ${b} --batch-size ${A.batch_size || 25} --max-cites ${A.max_cites || 500}`,
    `expand:r${round}b${b}`, 'Expand', 'Semantic Scholar allows ~1 request/s shared by all agents, so this can take several minutes.'))
  if (A.recommend !== false) jobs.push(() => runCmd(`${PY} "${A.lit}" recommend --run "${A.run}" --round ${round} --min-tier ${A.min_tier || 0}`, `recommend:r${round}`, 'Expand'))
  const ex = (await parallel(jobs)).filter(Boolean)
  const nErr = ex.reduce((s, x) => s + (x.n_errors || 0), 0)
  if (nErr) log(`round ${round}: ${nErr} expansion errors (those papers stay unexpanded and are retried next round)`)

  const dd = await runCmd(`${PY} "${A.lit}" dedup --run "${A.run}" --round ${round}`, `dedup:r${round}`, 'Dedup', 'It can take several minutes (fetches missing abstracts).')
  if (!dd) { stop = 'error'; break }
  let queue = dd.queue_total
  log(`round ${round}: ${dd.new_unique} new candidates`)
  if (queue > (A.triage_threshold || 300)) {
    const nT = Math.ceil(queue / TRI)
    await pipeline(Array.from({ length: nT }, (_, i) => i), c => counted(
      `Read "${A.prompts}/triage.md" and follow it exactly.\n\n${CTX}\nROUND=${round}\nCHUNK=${c}\nCHUNK_SIZE=${TRI}`,
      { label: `triage:r${round}c${c}`, phase: 'Triage', schema: SCREEN_SCHEMA }))
    const tri = await runCmd(`${PY} "${A.lit}" triage-apply --run "${A.run}" --round ${round} --chunk-size ${TRI} --max-queue ${A.max_screen || 2500} --allow-missing`, `triage-apply:r${round}`, 'Triage')
    if (tri) {
      queue = tri.queue_after
      log(`round ${round}: triage removed ${tri.triaged_out}, ${queue} to screen` + (tri.deferred_unscreened ? `, ${tri.deferred_unscreened} DEFERRED (cap) — report them` : ''))
    }
  }
  const n = Math.ceil(queue / CH)
  const res = await pipeline(Array.from({ length: n }, (_, i) => i), c => parallel(['A', 'B'].map(s => () => counted(
    `Read "${A.prompts}/screener.md" and follow it exactly.\n\n${CTX}\nROUND=${round}\nCHUNK=${c}\nSCREENER=${s}\nLENS=${s === 'A' ? 'strict' : 'conceptual'}`,
    { label: `screen:r${round}c${c}.${s}`, phase: 'Screen', schema: SCREEN_SCHEMA }))))
  const failed = []
  res.forEach((pair, c) => ['A', 'B'].forEach((s, j) => { if (!pair || !pair[j] || !pair[j].saved) failed.push([c, s]) }))
  if (failed.length) {
    await parallel(failed.map(([c, s]) => () => counted(
      `Read "${A.prompts}/screener.md" and follow it exactly. A previous attempt did not save; make sure save-screen succeeds with ALL keys.\n\n${CTX}\nROUND=${round}\nCHUNK=${c}\nSCREENER=${s}\nLENS=${s === 'A' ? 'strict' : 'conceptual'}`,
      { label: `screen-retry:r${round}c${c}.${s}`, phase: 'Screen', schema: SCREEN_SCHEMA })))
  }
  const m = await runCmd(`${PY} "${A.lit}" merge-screen --run "${A.run}" --round ${round}`, `merge:r${round}`, 'Merge')
  if (!m) { stop = 'error'; break }
  const threshold = Math.max(A.min_new_abs || 3, Math.ceil((A.min_new_frac || 0.02) * m.included_total))
  dry = m.new_includes < threshold ? dry + 1 : 0
  history.push({ round, expanded: plan.sources, candidates: dd.new_unique, screened: m.screened_this_round, new_includes: m.new_includes, included_total: m.included_total, threshold })
  log(`round ${round}: +${m.new_includes} includes (threshold ${threshold}), total ${m.included_total}, dry=${dry}`)
  if (dry >= (A.dry_needed || 2)) { stop = 'saturated'; break }
  if (round - start + 1 >= maxRounds) { stop = 'max_rounds'; break }
  round++
}
const recall = await counted(`${CTX}\nRun: ${PY} "${A.lit}" recall --run "${A.run}"\nReturn its full JSON output verbatim in "json" with ok=true.`, { label: 'recall', phase: 'Merge', schema: JSON_LINE_SCHEMA, effort: 'low' })
const nextRound = stop === 'paused_agent_cap' ? round : round + 1
return { stop, last_round: round, next_round: nextRound, history, agents_used: agents, recall: recall && recall.json }
