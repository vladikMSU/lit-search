export const meta = {
  name: 'lit-search-round0',
  description: 'Systematic literature search: parallel facet x source searchers (passes A and B, Asta), dedup, title triage, dual blind screening, completeness critic',
  whenToUse: 'Phase 1 of the lit-search skill, after protocol.md and plan.json exist in the run directory',
  phases: [
    { title: 'Search', detail: 'one agent per facet x source task, two independent passes' },
    { title: 'Dedup', detail: 'merge, enrich abstracts' },
    { title: 'Triage', detail: 'title-only triage when the queue is large' },
    { title: 'Screen', detail: 'two blind screeners per chunk, OR rule' },
    { title: 'Merge', detail: 'decisions, recall estimate' },
    { title: 'Critic', detail: 'what is missing -> supplementary search round' },
  ],
}

// args: { run, py, lit, prompts, tasks:[{id, facet, sources[], seed_queries[], max_queries, notes, type}],
//         round=0, date_from, date_to, chunk_size=30, triage_threshold=600, max_screen=2500,
//         critic=true, critic_max_tasks=8, max_queries=20 }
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
if (!A.run || !A.lit || !A.prompts || !Array.isArray(A.tasks)) {
  throw new Error('args must include run, lit, prompts and tasks[] (see SKILL.md)')
}
const PY = A.py || 'python'
const CH = A.chunk_size || 30
const TRI = A.triage_chunk || 100
const CTX = `RUN=${A.run}\nPY=${PY}\nLIT=${A.lit}\nCall the CLI exactly as: ${PY} "${A.lit}" <command> ... (always quote paths).`

const SEARCH_SCHEMA = {
  type: 'object',
  properties: {
    task: { type: 'string' }, queries_run: { type: 'integer' },
    sources_used: { type: 'array', items: { type: 'string' } },
    errors: { type: 'array', items: { type: 'string' } },
    vocabulary_found: { type: 'array', items: { type: 'string' } },
    uncovered_angles: { type: 'array', items: { type: 'string' } },
    notes: { type: 'string' },
  },
  required: ['task', 'queries_run', 'errors', 'notes'],
}
const JSON_LINE_SCHEMA = {
  type: 'object',
  properties: { ok: { type: 'boolean' }, json: { type: 'string', description: 'the final JSON line printed by the command, verbatim' }, error: { type: 'string' } },
  required: ['ok', 'json'],
}
const SCREEN_SCHEMA = {
  type: 'object',
  properties: { chunk: { type: 'integer' }, screener: { type: 'string' }, include: { type: 'integer' }, uncertain: { type: 'integer' }, exclude: { type: 'integer' }, saved: { type: 'boolean' } },
  required: ['chunk', 'screener', 'saved'],
}
const CRITIC_SCHEMA = {
  type: 'object',
  properties: {
    assessment: { type: 'string' },
    tasks: {
      type: 'array',
      items: {
        type: 'object',
        properties: { id: { type: 'string' }, facet: { type: 'string' }, sources: { type: 'array', items: { type: 'string' } }, seed_queries: { type: 'array', items: { type: 'string' } }, notes: { type: 'string' } },
        required: ['id', 'facet', 'sources', 'seed_queries'],
      },
    },
  },
  required: ['assessment', 'tasks'],
}

function parseJson(r, what) {
  if (!r || !r.ok) { log(`${what} failed: ${r && r.error}`); return null }
  try { return JSON.parse(r.json) } catch (e) { log(`${what}: could not parse ${r.json}`); return null }
}

async function runCmd(cmd, label, phaseName, note) {
  const r = await call(
    `${CTX}\n\nRun exactly this command with the Bash tool (timeout 600000 ms; if it exceeds 10 minutes, run it in the background and wait for it):\n${cmd}\n\n${note || ''}\nDo not run anything else and do not interpret results. Return ok=true and the final JSON line it printed verbatim in "json"; if it failed, ok=false and the error text.`,
    { label, phase: phaseName, schema: JSON_LINE_SCHEMA, effort: 'low' })
  return parseJson(r, label)
}

function searchPrompt(t, round) {
  if (t.type === 'asta') {
    return `Read "${A.prompts}/asta.md" and follow it exactly.\n\n${CTX}\nTASK=${t.id}\nROUND=${round}\nQUERIES=${JSON.stringify(t.seed_queries || [])}\nNOTES=${t.notes || ''}`
  }
  return `Read "${A.prompts}/searcher.md" and follow it exactly.\n\n${CTX}\nTASK=${t.id}\nROUND=${round}\nFACET=${t.facet}\nSOURCES=${(t.sources || []).join(', ')}\nSEED_QUERIES=${JSON.stringify(t.seed_queries || [])}\nMAX_QUERIES=${t.max_queries || A.max_queries || 20}\nDATE_FROM=${A.date_from || ''}\nDATE_TO=${A.date_to || ''}\nNOTES=${t.notes || ''}\n\nIMPORTANT: pass --round ${round} and --task ${t.id} on every search command.`
}

async function screenRound(round) {
  // Dedup (barrier: needs every search result)
  const dd = await runCmd(`${PY} "${A.lit}" dedup --run "${A.run}" --round ${round}`, `dedup:r${round}`, 'Dedup',
    'It can take several minutes because it fetches missing abstracts.')
  if (!dd) return { error: 'dedup failed' }
  log(`round ${round}: ${dd.new_unique} new unique records (queue ${dd.queue_total}, seen ${dd.seen_total})`)
  let queue = dd.queue_total
  if (!queue) return { dedup: dd, merge: null }

  // Title triage for large queues
  let tri = null
  if (queue > (A.triage_threshold || 600)) {
    const nT = Math.ceil(queue / TRI)
    log(`round ${round}: ${queue} candidates > threshold, title triage in ${nT} chunks`)
    await pipeline(Array.from({ length: nT }, (_, i) => i), c => call(
      `Read "${A.prompts}/triage.md" and follow it exactly.\n\n${CTX}\nROUND=${round}\nCHUNK=${c}\nCHUNK_SIZE=${TRI}`,
      { label: `triage:r${round}c${c}`, phase: 'Triage', schema: SCREEN_SCHEMA }))
    tri = await runCmd(`${PY} "${A.lit}" triage-apply --run "${A.run}" --round ${round} --chunk-size ${TRI} --max-queue ${A.max_screen || 2500} --allow-missing`,
      `triage-apply:r${round}`, 'Triage')
    if (tri) {
      queue = tri.queue_after
      log(`round ${round}: triage removed ${tri.triaged_out}; ${queue} go to full screening` + (tri.deferred_unscreened ? `; ${tri.deferred_unscreened} DEFERRED unscreened (cap)` : ''))
    }
  }

  // Dual blind screening, OR rule
  const n = Math.ceil(queue / CH)
  const results = await pipeline(Array.from({ length: n }, (_, i) => i), c => parallel(['A', 'B'].map(s => () => call(
    `Read "${A.prompts}/screener.md" and follow it exactly.\n\n${CTX}\nROUND=${round}\nCHUNK=${c}\nSCREENER=${s}\nLENS=${s === 'A' ? 'strict' : 'conceptual'}`,
    { label: `screen:r${round}c${c}.${s}`, phase: 'Screen', schema: SCREEN_SCHEMA }))))
  // retry chunks where a screener failed to save
  const failed = []
  results.forEach((pair, c) => ['A', 'B'].forEach((s, j) => { if (!pair || !pair[j] || !pair[j].saved) failed.push([c, s]) }))
  if (failed.length) {
    log(`round ${round}: retrying ${failed.length} screening jobs that did not save`)
    await parallel(failed.map(([c, s]) => () => call(
      `Read "${A.prompts}/screener.md" and follow it exactly. A previous attempt for this chunk did not save; make sure save-screen succeeds with ALL keys.\n\n${CTX}\nROUND=${round}\nCHUNK=${c}\nSCREENER=${s}\nLENS=${s === 'A' ? 'strict' : 'conceptual'}`,
      { label: `screen-retry:r${round}c${c}.${s}`, phase: 'Screen', schema: SCREEN_SCHEMA })))
  }
  const merge = await runCmd(`${PY} "${A.lit}" merge-screen --run "${A.run}" --round ${round}`, `merge:r${round}`, 'Merge')
  if (merge) log(`round ${round}: +${merge.new_includes} included (total ${merge.included_total}); disagreements ${merge.disagreements}`)
  return { dedup: dd, triage: tri, merge }
}

const round = A.round || 0
phase('Search')
log(`${A.tasks.length} search tasks`)
const searches = await parallel(A.tasks.map(t => () => call(searchPrompt(t, round), { label: `search:${t.id}`, phase: 'Search', schema: SEARCH_SCHEMA })))
const errs = searches.filter(Boolean).flatMap(s => (s.errors || []).map(e => `${s.task}: ${e}`))
if (errs.length) log(`search errors: ${errs.length} (first: ${errs[0]})`)
const r0 = await screenRound(round)

const recallCmd = `${PY} "${A.lit}" recall --run "${A.run}"`
let critic = null, r1 = null
if (A.critic !== false && r0.merge) {
  phase('Critic')
  critic = await call(
    `Read "${A.prompts}/critic.md" and follow it exactly.\n\n${CTX}\nSEARCH_SUMMARIES=${JSON.stringify(searches.filter(Boolean).map(s => ({ task: s.task, queries: s.queries_run, vocabulary: s.vocabulary_found, uncovered: s.uncovered_angles, notes: s.notes })))}\nMAX_TASKS=${A.critic_max_tasks || 8}\nTASK_ID_PREFIX=S`,
    { label: 'completeness-critic', phase: 'Critic', schema: CRITIC_SCHEMA })
  if (critic && critic.tasks && critic.tasks.length) {
    const sround = round + 50 // supplementary rounds get their own number so queues never mix
    log(`critic: ${critic.tasks.length} supplementary tasks -> round ${sround}`)
    await parallel(critic.tasks.map(t => () => call(searchPrompt(t, sround), { label: `search:${t.id}`, phase: 'Critic', schema: SEARCH_SCHEMA })))
    r1 = await screenRound(sround)
  } else {
    log('critic: no gaps worth a supplementary round')
  }
}
const recall = await call(`${CTX}\nRun: ${recallCmd}\nReturn its full JSON output verbatim in "json" with ok=true.`, { label: 'recall', phase: 'Merge', schema: JSON_LINE_SCHEMA, effort: 'low' })

return {
  round,
  searches: searches.filter(Boolean).map(s => ({ task: s.task, queries: s.queries_run, errors: (s.errors || []).length, uncovered: s.uncovered_angles })),
  failed_search_tasks: A.tasks.filter((t, i) => !searches[i]).map(t => t.id),
  main: r0,
  critic: critic ? { assessment: critic.assessment, tasks: (critic.tasks || []).map(t => t.id) } : null,
  supplementary: r1,
  recall: recall && recall.json,
}
