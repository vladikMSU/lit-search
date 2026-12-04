export const meta = {
  name: 'lit-search-judge',
  description: 'Independent judges per claim (three lenses; one combined judge in economy mode) from a resumable judge queue, then tally, verification and the final report',
  whenToUse: 'Phase 4 of the lit-search skill, after read.js has written the sections and claims; call it again while it returns remaining > 0',
  phases: [
    { title: 'Judge', detail: 'one agent per missing (claim, lens) pair; verdicts are saved as files' },
    { title: 'Report', detail: 'tally the verdicts, mechanical verification, final report' },
  ],
}

// args: { run, py, lit, prompts, language='ru', judges=3 (1 = economy: one judge applies all three lenses),
//         max_judges=940 (a workflow may start at most 1000
//         agents, so a large claim set needs several calls: each call judges what is still missing),
//         report=true, report_mode='full'|'update' (update: integrate sections added in append mode into the
//         existing report.md), read_min_tier=0, read_cap=0, recent_quota=0, judge_model, models={bulk, key} }
const A = args || {}
// Model policy (same as the other workflows): judges and command runners on Sonnet, the finalizer on Opus.
const MODELS = Object.assign({ bulk: 'sonnet', key: 'opus' }, A.models || {})
const KEY_STAGE = /^(completeness-critic|theme-planner|write:|finalize)/
function call(p, o) {
  o = o || {}
  const m = o.model || (KEY_STAGE.test(o.label || '') ? MODELS.key : MODELS.bulk)
  return agent(p, m ? { ...o, model: m } : o)
}
if (!A.run || !A.lit || !A.prompts) throw new Error('args must include run, lit, prompts')
const PY = A.py || 'python'
const LANG = A.language || 'ru'
const J = A.judges || 3
const LIMIT = A.max_judges || 940
const CTX = `RUN=${A.run}\nPY=${PY}\nLIT=${A.lit}\nCall the CLI exactly as: ${PY} "${A.lit}" <command> ... (always quote paths).`
const JSON_LINE_SCHEMA = { type: 'object', properties: { ok: { type: 'boolean' }, json: { type: 'string' }, error: { type: 'string' } }, required: ['ok', 'json'] }
const VERDICT_SCHEMA = {
  type: 'object',
  properties: { verdict: { type: 'string', enum: ['supported', 'partial', 'unsupported'] }, reason: { type: 'string' }, fix: { type: 'string' }, saved: { type: 'boolean' } },
  required: ['verdict', 'reason'],
}
const FINAL_SCHEMA = { type: 'object', properties: { report_path: { type: 'string' }, summary: { type: 'string' } }, required: ['report_path', 'summary'] }

function parseJson(r, what) {
  if (!r || !r.ok) { log(`${what} failed: ${r && r.error}`); return null }
  try { return JSON.parse(r.json) } catch (e) { log(`${what}: could not parse output`); return null }
}
async function runCmd(cmd, label, phaseName) {
  const r = await call(`${CTX}\n\nRun exactly this command with the Bash tool (timeout 600000 ms):\n${cmd}\n\nIt may exit with code 1 when it finds failures; that is expected — still return its output. Return ok=true and the LAST JSON line it printed verbatim in "json"; ok=false only if the command could not run.`,
    { label, phase: phaseName, schema: JSON_LINE_SCHEMA, effort: 'low' })
  return parseJson(r, label)
}
const judgeOpts = (i, tag) => ({ label: `judge${tag}:${i}`, phase: 'Judge', schema: VERDICT_SCHEMA, ...(A.judge_model ? { model: A.judge_model } : {}) })
const judgePrompt = i => `Read "${A.prompts}/judge.md" and follow it exactly.\n\n${CTX}\nQUEUE_INDEX=${i}`

// ---------------------------------------------------------------- Judge
phase('Judge')
const q = await runCmd(`${PY} "${A.lit}" judge-queue --run "${A.run}" --judges ${J}`, 'judge-queue', 'Judge')
if (!q) throw new Error('judge-queue failed')
const todo = Math.min(q.queue, LIMIT)
log(`${q.claims} claims; ${q.queue} judgments missing; running ${todo} in this call`)
await pipeline(Array.from({ length: todo }, (_, i) => i), i => call(judgePrompt(i), judgeOpts(i, '')))
if (q.queue > todo) {
  log(`${q.queue - todo} judgments remain: call judge.js again (a fresh run, not a resume)`)
  return { remaining: q.queue - todo, claims: q.claims }
}
// one retry pass for judges that did not manage to save (schema or tool errors)
const q2 = await runCmd(`${PY} "${A.lit}" judge-queue --run "${A.run}" --judges ${J}`, 'judge-queue-2', 'Judge')
if (q2 && q2.queue > 0 && q2.queue <= 60) {
  log(`retrying ${q2.queue} judgments that were not saved`)
  await pipeline(Array.from({ length: q2.queue }, (_, i) => i), i => call(judgePrompt(i), judgeOpts(i, '-retry')))
}

// ---------------------------------------------------------------- Report
phase('Report')
const t = await runCmd(`${PY} "${A.lit}" tally-verdicts --run "${A.run}" --judges ${J}`, 'tally', 'Report')
if (t) log(`claims: ${t.supported} supported, ${t.partial} partial, ${t.unsupported} unsupported, ${t.unjudged} unjudged`)
const ver = await runCmd(`${PY} "${A.lit}" verify --run "${A.run}"`, 'verify-claims', 'Report')
const metaFailed = ver && ver.failed ? Object.entries(ver.failed).filter(([k, v]) => v.meta).map(([k]) => k) : []
if (A.report === false) return { tally: t, verify: ver && ver.summary }
const final = await call(
  `Read "${A.prompts}/finalizer.md" and follow it exactly.\n\n${CTX}\nLANGUAGE=${LANG}\nDO_NOT_CITE=${JSON.stringify(metaFailed)}\nREAD_MIN_TIER=${A.read_min_tier || 0}\nREAD_CAP=${A.read_cap || 0}\nRECENT_QUOTA=${A.recent_quota || 0}\nJUDGES_PER_CLAIM=${J}\nMODE=${A.report_mode === 'update' ? 'update' : 'full'}`,
  { label: 'finalize', phase: 'Report', schema: FINAL_SCHEMA })
return { report: final && final.report_path, summary: final && final.summary, tally: t, verify: ver && ver.summary, meta_failed: metaFailed }
