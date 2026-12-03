export const meta = {
  name: 'lit-search-read',
  description: 'Full-text reading of the included papers (one agent each), mechanical quote/id verification with repair, themed synthesis with cited claims (then judge.js)',
  whenToUse: 'Phase 3 of the lit-search skill, after search (and snowball) have settled the included set',
  phases: [
    { title: 'Read', detail: 'one reader per included paper, verbatim quotes' },
    { title: 'Verify', detail: 'ids resolve to the same work; quotes are in the text; repair once' },
    { title: 'Synthesize', detail: 'theme plan, one writer per theme, claims tied to evidence ids' },
  ],
}

// args: { run, py, lit, prompts, language='ru', max_read=0 (0 = all), min_tier=0 (read only tier >= N), skip_read=false,
//         recent_quota=0 (with max_read: at least N papers from the last 3 years among those read), recent_since=<year>,
//         reread=[] (keys to read again, e.g. after a full text became available; their evidence must be deleted first),
//         reread_round=1 (increase it for every new batch of rereads, otherwise cached readers are replayed),
//         stop_after_read=false (return after the Read phase, e.g. to fetch more full texts; resume later),
//         synth_mode='full'|'append' (append: plan new sections / addenda only for new_keys, for an existing report),
//         new_keys=[] (append mode; default only_read),
//         only_read=[] (fresh run that reads just these keys and synthesises from ALL evidence on disk; use it
//         instead of resumeFromRunId after rereads: the resume cache matches exact prompts, so earlier rereads
//         would be read yet again) }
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
const LANG = A.language || 'ru'
const CTX = `RUN=${A.run}\nPY=${PY}\nLIT=${A.lit}\nCall the CLI exactly as: ${PY} "${A.lit}" <command> ... (always quote paths).`
const JSON_LINE_SCHEMA = { type: 'object', properties: { ok: { type: 'boolean' }, json: { type: 'string' }, error: { type: 'string' } }, required: ['ok', 'json'] }
const KEYS_SCHEMA = { type: 'object', properties: { keys: { type: 'array', items: { type: 'string' } } }, required: ['keys'] }
const READ_SCHEMA = {
  type: 'object',
  properties: { key: { type: 'string' }, eligibility: { type: 'string', enum: ['include', 'exclude', 'unclear'] }, basis: { type: 'string' }, n_findings: { type: 'integer' }, relevance: { type: 'integer' }, exclusion_reason: { type: ['string', 'null'] }, saved: { type: 'boolean' } },
  required: ['key', 'eligibility', 'saved'],
}
const THEMES_SCHEMA = {
  type: 'object',
  properties: {
    outline: { type: 'string' },
    themes: { type: 'array', items: { type: 'object', properties: { id: { type: 'string' }, title: { type: 'string' }, scope: { type: 'string' }, keys: { type: 'array', items: { type: 'string' } }, addendum_of: { type: 'string' }, place_after: { type: 'string' } }, required: ['id', 'title', 'scope', 'keys'] } },
  },
  required: ['outline', 'themes'],
}
const SECTION_SCHEMA = {
  type: 'object',
  properties: {
    section: { type: 'string' }, path: { type: 'string' },
    claims: { type: 'array', items: { type: 'object', properties: { id: { type: 'string' }, text: { type: 'string' }, evidence: { type: 'array', items: { type: 'string' } } }, required: ['id', 'text', 'evidence'] } },
  },
  required: ['section', 'path', 'claims'],
}
const VERDICT_SCHEMA = {
  type: 'object',
  properties: { verdict: { type: 'string', enum: ['supported', 'partial', 'unsupported'] }, reason: { type: 'string' }, fix: { type: 'string', description: 'how to reword the claim so the evidence supports it, if partial/unsupported' } },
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

// ---------------------------------------------------------------- Read
phase('Read')
const tierFlag = (A.min_tier ? ` --min-tier ${A.min_tier}` : '') +
  (A.max_read && A.recent_quota ? ` --limit ${A.max_read} --recent-quota ${A.recent_quota}` + (A.recent_since ? ` --recent-since ${A.recent_since}` : '') : '')
const listed = await call(`${CTX}\nRun: ${PY} "${A.lit}" list-included --run "${A.run}" --keys-only${tierFlag}\nReturn the JSON array it prints as "keys" (all of them, in order).`, { label: 'list-included', phase: 'Read', schema: KEYS_SCHEMA, effort: 'low' })
let keys = (listed && listed.keys) || []
if (A.max_read && keys.length > A.max_read) {
  log(`reading the top ${A.max_read} of ${keys.length} included papers (cap); the rest are reported as not read in full`)
  keys = keys.slice(0, A.max_read)
}
log(`${keys.length} papers to read in full`)
const readerPrompt = (k, extra) => `Read "${A.prompts}/reader.md" and follow it exactly.${extra ? '\n\n' + extra : ''}\n\n${CTX}\nKEY=${k}`
let reads = []
if (!A.skip_read) {
  const REREAD = new Set(A.reread || [])
  const rereadNote = (A.reread_round || 1) <= 1
    ? 'A full text of this paper has become available since an earlier abstract-only reading: run fulltext again, read the text in full and save the evidence again.'
    : `REREAD round ${A.reread_round}: this paper is read again because full-text retrieval and the procedure for papers without a full text (secondary sources) have changed. Follow reader.md from the start (run fulltext again) and save the evidence again.`
  const toRead = (A.only_read && A.only_read.length) ? A.only_read.slice() : keys  // may go beyond the reading cap
  if (toRead.length !== keys.length) log(`reading only ${toRead.length} of ${keys.length} papers (only_read); the others keep their evidence`)
  reads = await pipeline(toRead, k => call(readerPrompt(k, REREAD.has(k) ? rereadNote : ''), { label: `read:${k}`, phase: 'Read', schema: READ_SCHEMA }))
  const unsaved = toRead.filter((k, i) => !reads[i] || !reads[i].saved)
  if (unsaved.length) {
    log(`retrying ${unsaved.length} readers that did not save`)
    await parallel(unsaved.map(k => () => call(readerPrompt(k, 'A previous attempt did not save evidence. Make sure save-evidence succeeds.'), { label: `read-retry:${k}`, phase: 'Read', schema: READ_SCHEMA })))
  }
}

if (A.stop_after_read) {
  log('stopping after the Read phase as requested (stop_after_read)')
  return { stopped_after_read: true, papers_to_read: keys.length }
}

// ---------------------------------------------------------------- Verify + repair
phase('Verify')
let ver = await runCmd(`${PY} "${A.lit}" verify --run "${A.run}"`, 'verify', 'Verify')
const bad = ver && ver.failed ? Object.entries(ver.failed).filter(([k, v]) => v.bad_quotes && v.bad_quotes.length && !v.meta) : []
if (bad.length) {
  log(`${bad.length} papers have quotes that are not in the text; sending them back to readers once`)
  await parallel(bad.map(([k, v]) => () => call(readerPrompt(k,
    `REPAIR: verification found that quotes ${v.bad_quotes.join(', ')} of this paper do not appear in the text. Re-open the text, replace each failing quote with a passage copied character-for-character (or drop the finding if no passage supports it), and save the complete evidence again.`),
    { label: `repair:${k}`, phase: 'Verify', schema: READ_SCHEMA })))
  ver = await runCmd(`${PY} "${A.lit}" verify --run "${A.run}"`, 'verify-2', 'Verify')
}
const metaFailed = ver && ver.failed ? Object.entries(ver.failed).filter(([k, v]) => v.meta).map(([k]) => k) : []
if (metaFailed.length) log(`${metaFailed.length} papers FAILED identifier checks and must not be cited: ${metaFailed.slice(0, 5).join(', ')}`)

// ---------------------------------------------------------------- Synthesize
phase('Synthesize')
const APPEND = A.synth_mode === 'append'
const NEW_KEYS = A.new_keys || A.only_read || []
const modeLine = APPEND ? `\nMODE=append\nNEW_KEYS=${JSON.stringify(NEW_KEYS)}` : ''
const themes = await call(`Read "${A.prompts}/theme-planner.md" and follow it exactly.\n\n${CTX}\nLANGUAGE=${LANG}\nDO_NOT_CITE=${JSON.stringify(metaFailed)}${modeLine}`,
  { label: 'theme-planner', phase: 'Synthesize', schema: THEMES_SCHEMA })
if (!themes || !themes.themes || !themes.themes.length) throw new Error('theme planner returned no themes')
log(`${themes.themes.length} themes`)
const sections = await pipeline(themes.themes, t => call(
  `Read "${A.prompts}/section-writer.md" and follow it exactly.\n\n${CTX}\nLANGUAGE=${LANG}\nSECTION_ID=${t.id}\nSECTION_TITLE=${t.title}\nSCOPE=${t.scope}\nKEYS=${JSON.stringify(t.keys)}\nOUTLINE=${themes.outline}\nDO_NOT_CITE=${JSON.stringify(metaFailed)}${t.addendum_of ? `\nADDENDUM_OF=${t.addendum_of}` : ''}`,
  { label: `write:${t.id}`, phase: 'Synthesize', schema: SECTION_SCHEMA }))
const claims = sections.filter(Boolean).flatMap(s => s.claims.map(c => ({ ...c, section: s.section })))
log(`${claims.length} claims written; judge them with judge.js`)

// Judging and the report run in judge.js (separate runs: a workflow may start at most 1000 agents, and a
// review produces hundreds of claims, each judged three times).
return { papers_to_read: keys.length, themes: themes.themes.length, sections: sections.filter(Boolean).length,
  claims: claims.length, next: APPEND ? "run judge.js with report_mode='update'" : 'run judge.js (repeat while it returns remaining > 0)' }
