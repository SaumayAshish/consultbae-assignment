# Task 2 — n8n workflow: LLM skill-category tagger

`skill_tagger.workflow.json` is the export. Import it with **Workflows → ⋯ →
Import from File**.

## What it does

```
Schedule (02:00) ─┐
Manual trigger  ──┴─► Config ─► GET /api/people/untagged ─► Split Out (one item per person)
                                                                    │
                                                    ┌───────────────┴───────────────┐
                                                    ▼                               │
                                       Classify skills with LLM                     │
                                    (OpenAI Chat Model + structured                 │
                                     output parser, temperature 0)                  │
                                          │ success        │ error                  │
                                          ▼                ▼                        │
                                 Normalise LLM output   Rule-based fallback ◄────────┘
                                          └────────┬───────┘
                                                   ▼
                                            Collect batch (one array)
                                                   ▼
                                       POST /api/people/tags  ──►  Run summary
```

Each person is classified into `automation-heavy`, `web-dev`, `data`, `hybrid`
or `unclear`, and the category, a confidence and a one-line rationale are
written back onto their row in `person` — the same merged record built in
Task 1. The tag then shows up in the app's **Merged database** view.

## Running it

1. Start the app so the API is reachable:
   ```bash
   python -m src.pipeline build
   python -m app.server            # :5000
   ```
2. Import the workflow.
3. Open the **Config** node and set:
   * `base_url` — `http://host.docker.internal:5000` if n8n is in Docker,
     `http://localhost:5000` if it is not, or your ngrok/Render URL for cloud n8n.
   * `api_key` — must match `CB_API_KEY` (default `dev-key-change-me`).
4. Open **OpenAI Chat Model** and attach a credential.
5. **Execute workflow**.

## The LLM node has no credential in the export — on purpose

The credential slot is `REPLACE_ME`, because API keys do not belong in a public
repo. That means an unmodified import will fail at the LLM node, so the node is
set to `onError: continueErrorOutput` and its error branch runs a deterministic
keyword classifier instead.

That is not a workaround for the demo; it is the behaviour I would want in
production. A nightly job over thousands of people should not abandon the batch
because a provider rate-limited one request, and every person should end up with
*some* category and an honest `skill_category_source` (`n8n-llm` vs
`rule-fallback`) saying how they got it. The node also retries twice with a 2 s
backoff before giving up.

Swapping OpenAI for a free provider is two clicks — delete the
**OpenAI Chat Model** node and drop in **Google Gemini Chat Model** or
**Ollama Chat Model**, then reconnect it to the `ai_languageModel` input of
*Classify skills with LLM*.

## Guardrails inside the flow

| Risk | Guard |
|---|---|
| Model invents a `person_id` and the wrong row gets overwritten | `Normalise LLM output` takes the id from the **source item**, never from the model |
| Model returns a category outside the vocabulary | Anything not in the enum becomes `unclear`; the API rejects it a second time server-side |
| Model returns `"confidence": "high"` | Coerced to a number, clamped to 0–1, non-numeric becomes 0 |
| One HTTP request per person | `Collect batch` folds everything into a single POST |
| The same person tagged twice in one run | de-duplicated by `person_id` in `Collect batch` |

## Proof it runs

`last_execution_evidence.json` is the trimmed output of a real execution on
n8n 2.35.3 (imported via `n8n import:workflow`, executed via the REST API):
56 people fetched, LLM node errored on the missing credential, all 56 routed
down the fallback branch, all 56 written back, `still_untagged: 0`.

## Testing the Code nodes without opening n8n

n8n Code nodes are JavaScript inside a JSON blob, where a typo is invisible
until you press Execute. `verify_code_nodes.mjs` extracts the *actual* `jsCode`
from the export, stubs n8n's `$input` / `$(...)` helpers, and asserts the
contract:

```bash
node n8n/verify_code_nodes.mjs                          # offline, fixtures
node n8n/verify_code_nodes.mjs --live --key=YOUR_KEY     # against the running app
```

It is a test harness for the flow, not a replacement for it.
