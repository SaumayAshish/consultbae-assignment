#!/usr/bin/env node
/**
 * Test harness for the Code nodes inside skill_tagger.workflow.json.
 *
 * This is NOT the Task 2 solution -- the solution is the n8n workflow itself,
 * shown running in n8n in the video. This script exists because n8n's Code
 * nodes are JavaScript stored inside a JSON blob, where a typo is invisible
 * until you click Execute. It pulls the *actual* jsCode out of the exported
 * workflow, stubs n8n's `$input` / `$(...)` helpers, runs it against real rows
 * from the API, and asserts the output matches the contract that
 * POST /api/people/tags enforces.
 *
 * Usage:
 *   node n8n/verify_code_nodes.mjs                       # offline, fixture data
 *   node n8n/verify_code_nodes.mjs --live --key=KEY      # against the running app
 */
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const wf = JSON.parse(readFileSync(join(HERE, 'skill_tagger.workflow.json'), 'utf8'));
const codeOf = (name) => {
  const n = wf.nodes.find((x) => x.name === name);
  if (!n) throw new Error(`node "${name}" not found in the exported workflow`);
  return n.parameters.jsCode;
};

const args = process.argv.slice(2);
const LIVE = args.includes('--live');
const BASE = (args.find((a) => a.startsWith('--base=')) || '--base=http://localhost:5000').split('=')[1];
const KEY = (args.find((a) => a.startsWith('--key=')) || '--key=dev-key-change-me').split('=')[1];
const VALID = ['automation-heavy', 'web-dev', 'data', 'hybrid', 'unclear'];

const FIXTURE = [
  { person_id: 1, full_name: 'Tanvi Gupta', city: 'Bengaluru', experience_years: 4.2,
    skills: ['n8n', 'LangChain', 'REST APIs', 'MongoDB', 'SQL'] },
  { person_id: 2, full_name: 'Isha Chopra', city: 'Pune', experience_years: 5.4,
    skills: ['React', 'JavaScript', 'MySQL'] },
  { person_id: 3, full_name: 'Sneha Mishra', city: 'Pune', experience_years: 1.4,
    skills: ['MySQL', 'Docker', 'Selenium', 'Pandas'] },
  { person_id: 4, full_name: 'Nobody Here', city: 'Delhi', experience_years: null, skills: [] },
];

/** Minimal stand-in for the n8n Code-node sandbox. */
function runCodeNode(js, items, { nodeData = {}, mode = 'each' } = {}) {
  const wrap = (arr) => arr.map((j) => ({ json: j }));
  const $input = { all: () => wrap(items), first: () => wrap(items)[0] };
  const $ = (name) => {
    if (!(name in nodeData)) throw new Error(`stub has no data for node "${name}"`);
    const w = wrap(nodeData[name]);
    return { all: () => w, first: () => w[0] };
  };
  const $json = items[0];
  const fn = new Function('$input', '$', '$json', `"use strict";\n${js}`);
  const out = fn($input, $, $json);
  if (!Array.isArray(out)) throw new Error('a Code node must return an array of items');
  return out.map((o) => o.json);
}

let failures = 0;
const check = (label, cond, detail = '') => {
  console.log(`  ${cond ? 'PASS' : 'FAIL'}  ${label}${detail ? ' — ' + detail : ''}`);
  if (!cond) failures++;
};

// ---------------------------------------------------------------- fetch input
let people = FIXTURE;
if (LIVE) {
  const res = await fetch(`${BASE}/api/people/untagged?limit=200&force=1`,
    { headers: { 'X-API-Key': KEY } });
  if (!res.ok) throw new Error(`GET /api/people/untagged -> ${res.status}`);
  const body = await res.json();
  people = body.data;
  console.log(`\nLive mode: ${people.length} people from ${BASE}\n`);
} else {
  console.log('\nOffline mode: 4 fixture people\n');
}

// ------------------------------------------------- 1. Rule-based fallback node
console.log('Node: "Rule-based fallback"');
const tagged = runCodeNode(codeOf('Rule-based fallback'), people);

check('one output item per input item', tagged.length === people.length,
  `${tagged.length} vs ${people.length}`);
check('every person_id preserved',
  tagged.every((t, i) => t.person_id === people[i].person_id));
check('every category is in the API vocabulary',
  tagged.every((t) => VALID.includes(t.category)),
  [...new Set(tagged.map((t) => t.category))].join(', '));
check('every confidence is within 0..1',
  tagged.every((t) => t.confidence >= 0 && t.confidence <= 1));
check('every result carries a rationale', tagged.every((t) => t.rationale.length > 10));

if (!LIVE) {
  const by = Object.fromEntries(tagged.map((t) => [t.person_id, t.category]));
  check('automation-heavy skill list classifies as automation-heavy',
    by[1] === 'automation-heavy', by[1]);
  check('React/JavaScript-led list classifies as web-dev', by[2] === 'web-dev', by[2]);
  check('empty skill list classifies as unclear', by[4] === 'unclear', by[4]);
}

// ------------------------------------------------------- 2. Collect batch node
console.log('\nNode: "Collect batch"');
const collected = runCodeNode(codeOf('Collect batch'), tagged, { mode: 'all' });
check('collapses to a single item', collected.length === 1);
check('carries every result through', collected[0].results.length === tagged.length);
check('reports a category histogram',
  Object.keys(collected[0].by_category || {}).length > 0,
  JSON.stringify(collected[0].by_category));

// duplicate guard
const dupes = runCodeNode(codeOf('Collect batch'), [...tagged, ...tagged], { mode: 'all' });
check('de-duplicates repeated person_ids', dupes[0].results.length === tagged.length,
  `${dupes[0].results.length} after feeding ${tagged.length * 2}`);

// ------------------------------------------- 3. Normalise LLM output node
console.log('\nNode: "Normalise LLM output"');
const llmish = people.map((p) => ({
  output: { person_id: 999999, category: 'AUTOMATION-HEAVY', confidence: 5,
            rationale: 'model said so' },
}));
const normalised = runCodeNode(codeOf('Normalise LLM output'), llmish,
  { nodeData: { 'Split into one item per person': people } });
check('ignores a hallucinated person_id and uses the source row',
  normalised.every((n, i) => n.person_id === people[i].person_id));
check('lower-cases and validates the category',
  normalised.every((n) => n.category === 'automation-heavy'));
check('clamps an out-of-range confidence to 1',
  normalised.every((n) => n.confidence === 1));

const junk = runCodeNode(codeOf('Normalise LLM output'),
  [{ output: { category: 'brilliant engineer', confidence: 'high' } }],
  { nodeData: { 'Split into one item per person': [people[0]] } });
check('maps an invented category to "unclear"', junk[0].category === 'unclear');
check('maps a non-numeric confidence to 0', junk[0].confidence === 0);

// ------------------------------------------------- 4. round-trip to the API
if (LIVE) {
  console.log('\nWriting the batch back through POST /api/people/tags');
  const res = await fetch(`${BASE}/api/people/tags`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-API-Key': KEY },
    body: JSON.stringify(collected[0].results),
  });
  const body = await res.json();
  check('API accepted the batch', res.ok && body.ok, JSON.stringify(body).slice(0, 160));
  check('API updated every row', body.updated === tagged.length,
    `updated ${body.updated} of ${tagged.length}`);
  check('API rejected nothing', (body.rejected || []).length === 0);
}

console.log(`\n${failures === 0 ? 'All checks passed.' : failures + ' CHECK(S) FAILED.'}\n`);
process.exit(failures === 0 ? 0 : 1);
