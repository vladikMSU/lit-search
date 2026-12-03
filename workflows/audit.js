export const meta = {
  name: 'lit-search-audit',
  description: 'Final-text audit: every reader-facing statement of report.md (short answer, synthesis, gaps, absence claims) checked against judged claims, quotes and the whole corpus, then fixed in place',
  whenToUse: 'Last phase of the lit-search skill, after judge.js has written report.md (and after every later update of it)',
  phases: [
    { title: 'Extract', detail: 'split the reader-facing parts into atomic statements' },
    { title: 'Audit', detail: 'one auditor per statement: qualifiers, numbers, comparators, absence claims' },
    { title: 'Edit', detail: 'apply the fixes to report.md (backup kept)' },
  ],
}

// args: { run, py, lit, prompts, language='ru', max_items=600 (at most ~950 agents per workflow), models={bulk, key},
//         scope (optional: audit only this part, e.g. 'Краткий ответ'; move the previous audit/ folder away first) }
const A = args || {}
// Model policy: auditors and command runners on Sonnet; the extractor and the editor on Opus.
const MODELS = Object.assign({ bulk: 'sonnet', key: 'opus' }, A.models || {})
const KEY_STAGE = /^(completeness-critic|theme-planner|write:|finalize|audit-extract|audit-edit)/
function call(p, o) {
  o = o || {}
  const m = o.model || (KEY_STAGE.test(o.label || '') ? MODELS.key : MODELS.bulk)
  return agent(p, m ? { ...o, model: m } : o)
}
if (!A.run || !A.lit || !A.prompts) throw new Error('args must include run, lit, prompts')
const PY = A.py || 'python'
const LANG = A.language || 'ru'
const CTX = `RUN=${A.run}\nPY=${PY}\nLIT=${A.lit}\nCall the CLI exactly as: ${PY} "${A.lit}" <command> ... (always quote paths).`
const JSON_LINE_SCHEMA = { type: 'object', properties: { ok: { type: 'boolean' }, json: { type: 'string' }, error: { type: 'string' } }, required: ['ok', 'json'] }
const EXTRACT_SCHEMA = { type: 'object', properties: { items: { type: 'integer' }, saved: { type: 'boolean' } }, required: ['items', 'saved'] }
const AUDIT_SCHEMA = {
  type: 'object',
  properties: { id: { type: 'string' }, status: { type: 'string', enum: ['ok', 'fix', 'remove'] }, saved: { type: 'boolean' } },
  required: ['id', 'status', 'saved'],
}
const EDIT_SCHEMA = { type: 'object', properties: { applied: { type: 'integer' }, skipped: { type: 'integer' }, summary: { type: 'string' } }, required: ['applied', 'summary'] }

function parseJson(r, what) {
  if (!r || !r.ok) { log(`${what} failed: ${r && r.error}`); return null }
  try { return JSON.parse(r.json) } catch (e) { log(`${what}: could not parse output`); return null }
}
async function runCmd(cmd, label, phaseName) {
  const r = await call(`${CTX}\n\nRun exactly this command with the Bash tool (timeout 600000 ms):\n${cmd}\n\nReturn ok=true and the LAST JSON line it printed verbatim in "json"; ok=false only if the command could not run.`,
    { label, phase: phaseName, schema: JSON_LINE_SCHEMA, effort: 'low' })
  return parseJson(r, label)
}

// ---------------------------------------------------------------- Extract
phase('Extract')
const ex = await call(`Read "${A.prompts}/audit-extract.md" and follow it exactly.\n\n${CTX}\nLANGUAGE=${LANG}\nMAX_ITEMS=${A.max_items || 600}${A.scope ? `
SCOPE=${A.scope}` : ''}`,
  { label: 'audit-extract', phase: 'Extract', schema: EXTRACT_SCHEMA })
if (!ex || !ex.saved || !ex.items) throw new Error('extraction did not save any statements')
const n = Math.min(ex.items, A.max_items || 600)
log(`${ex.items} statements to audit`)

// ---------------------------------------------------------------- Audit
phase('Audit')
const auditPrompt = (i, extra) => `Read "${A.prompts}/auditor.md" and follow it exactly.${extra ? '\n\n' + extra : ''}\n\n${CTX}\nINDEX=${i}`
const res = await pipeline(Array.from({ length: n }, (_, i) => i), i => call(auditPrompt(i), { label: `audit:${i}`, phase: 'Audit', schema: AUDIT_SCHEMA }))
const unsaved = res.map((r, i) => (!r || !r.saved) ? i : null).filter(x => x !== null)
if (unsaved.length) {
  log(`retrying ${unsaved.length} auditors that did not save`)
  await parallel(unsaved.map(i => () => call(auditPrompt(i, 'A previous attempt did not save its verdict. Make sure save-audit-verdict succeeds.'), { label: `audit-retry:${i}`, phase: 'Audit', schema: AUDIT_SCHEMA })))
}
const sum = await runCmd(`${PY} "${A.lit}" audit-summary --run "${A.run}"`, 'audit-summary', 'Audit')
if (sum) log(`audit: ${sum.ok} ok, ${sum.fix} to fix, ${sum.remove} to remove, ${sum.missing} without verdict`)

// ---------------------------------------------------------------- Edit
phase('Edit')
if (!sum || (sum.fix + sum.remove) === 0) return { audit: sum, edited: false }
const ed = await call(`Read "${A.prompts}/audit-editor.md" and follow it exactly.\n\n${CTX}\nLANGUAGE=${LANG}`,
  { label: 'audit-edit', phase: 'Edit', schema: EDIT_SCHEMA })
return { audit: sum, edit: ed }
