export const meta = {
  name: 'lit-search-tier',
  description: 'Relevance tiering (0-3) of every included and deferred record, so snowballing and full-text reading focus on the core',
  whenToUse: 'Between search and snowball in the lit-search skill when the included set is large or candidates were deferred',
  phases: [
    { title: 'Prepare', detail: 'queue included + deferred records' },
    { title: 'Grade', detail: 'one grader per chunk of 40 records' },
    { title: 'Apply', detail: 'tiers into decisions; tier 0 excluded' },
  ],
}

// args: { run, py, lit, prompts, round=90, chunk_size=40, retier=false }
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
const R = A.round || 90
const CH = A.chunk_size || 40
const CTX = `RUN=${A.run}\nPY=${PY}\nLIT=${A.lit}\nCall the CLI exactly as: ${PY} "${A.lit}" <command> ... (always quote paths).`
const JSON_LINE_SCHEMA = { type: 'object', properties: { ok: { type: 'boolean' }, json: { type: 'string' }, error: { type: 'string' } }, required: ['ok', 'json'] }
const GRADE_SCHEMA = {
  type: 'object',
  properties: { chunk: { type: 'integer' }, screener: { type: 'string' }, include: { type: 'integer' }, exclude: { type: 'integer' }, tier3: { type: 'integer' }, tier2: { type: 'integer' }, tier1: { type: 'integer' }, saved: { type: 'boolean' } },
  required: ['chunk', 'saved'],
}
function parseJson(r, what) {
  if (!r || !r.ok) { log(`${what} failed: ${r && r.error}`); return null }
  try { return JSON.parse(r.json) } catch (e) { log(`${what}: could not parse output`); return null }
}
async function runCmd(cmd, label, phaseName) {
  const r = await call(`${CTX}\n\nRun exactly this command with the Bash tool (timeout 600000 ms):\n${cmd}\n\nDo not run anything else. Return ok=true and the LAST JSON line it printed verbatim in "json"; if it failed, ok=false and the error text.`,
    { label, phase: phaseName, schema: JSON_LINE_SCHEMA, effort: 'low' })
  return parseJson(r, label)
}

phase('Prepare')
const prep = await runCmd(`${PY} "${A.lit}" tier-prepare --run "${A.run}" --round ${R} --chunk-size ${CH}${A.retier ? ' --retier' : ''}`, 'tier-prepare', 'Prepare')
if (!prep) throw new Error('tier-prepare failed')
log(`${prep.to_tier} records to grade in ${prep.chunks} chunks`)

phase('Grade')
const prompt = (c, extra) => `Read "${A.prompts}/tiering.md" and follow it exactly.${extra ? '\n' + extra : ''}\n\n${CTX}\nROUND=${R}\nCHUNK=${c}\nCHUNK_SIZE=${CH}`
const res = await pipeline(Array.from({ length: prep.chunks }, (_, i) => i), c => call(prompt(c), { label: `grade:c${c}`, phase: 'Grade', schema: GRADE_SCHEMA }))
const failed = res.map((r, c) => (!r || !r.saved) ? c : null).filter(c => c !== null)
if (failed.length) {
  log(`retrying ${failed.length} chunks that did not save`)
  await parallel(failed.map(c => () => call(prompt(c, 'A previous attempt did not save; make sure save-screen succeeds with ALL keys and a tier for each.'), { label: `grade-retry:c${c}`, phase: 'Grade', schema: GRADE_SCHEMA })))
}

phase('Apply')
const applied = await runCmd(`${PY} "${A.lit}" tier-apply --run "${A.run}" --round ${R} --chunk-size ${CH} --allow-missing`, 'tier-apply', 'Apply')
if (applied) log(`included by tier: ${JSON.stringify(applied.included_by_tier)}; graded tiers: ${JSON.stringify(applied.tier_counts)}`)
return { prepared: prep, applied }
