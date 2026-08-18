# ConsultBae — AI Automation take-home

Three messy CSVs from three different systems, merged into one clean database,
with an n8n LLM automation on top and a working audio-collection app writing
into the same schema.

| Task | Deliverable | Where |
|---|---|---|
| 1 — Merge | SQLite schema + deterministic ingest/match/merge pipeline | `src/`, `python -m src.pipeline build` |
| 2 — No-code automation | n8n workflow: LLM skill-category tagger, writes back to the DB | `n8n/skill_tagger.workflow.json` |
| 3 — Audio app | Flask app: record or upload, auto-extract audio properties | `app/`, `python -m app.server` |
| 4 — Data issues | **Generated** from the pipeline, not hand-written | [`DATA_ISSUES.md`](DATA_ISSUES.md) |
| 5 — Stretch | 5,000 workers in a weekend: what breaks first | [`SCALE.md`](SCALE.md) |

**Headline numbers:** 105 source rows → **56 unique people**, 15 of them present
in all three files. **296 data-quality issues across 22 distinct problem types**,
every one logged to a table with the action taken. 73 tests pass.

---

## Setup

Requires **Python 3.11+** and **ffmpeg** (the only non-pip dependency — all audio
analysis goes through it).

```bash
# ffmpeg
sudo apt install ffmpeg          # Debian/Ubuntu
brew install ffmpeg              # macOS
winget install Gyan.FFmpeg       # Windows

git clone <this repo> && cd consultbae-assignment
python -m venv .venv && source .venv/bin/activate    # .venv\Scripts\activate on Windows
pip install -r requirements.txt

python -m src.pipeline build     # CSVs -> db/consultbae.db  (~1 s)
python -m pytest tests -q        # 73 passed
python -m app.server             # http://localhost:5000
```

Or `docker build -t consultbae . && docker run -p 5000:5000 consultbae`, which
bundles ffmpeg.

Three pages: **/** submit a recording · **/submissions** every recording with its
extracted properties · **/people** browse the merged database.

`make build report test` does the whole thing in one line.

---

## Task 1 — the merge

### The actual problem

There is no ID common to all three files, and it is worse than that — no *pair*
of the three shares a full key:

| | name | email | phone |
|---|---|---|---|
| source1 `naukri` | ✅ | ✅ | ✅ |
| source2 `gig` | ✅ | ✅ | ❌ |
| source3 `cbnexus` | ✅ | ❌ | ✅ |

source2 and source3 have **nothing** in common but a name and a city. Naukri is
the only bridge between them, and not everybody is on Naukri.

### Three passes, hardest evidence first

```
Pass 1   email identity   naukri ↔ gig        deterministic, confidence 1.0
Pass 2   phone            naukri ↔ cbnexus    deterministic, confidence 1.0
Pass 3   name + metro     gig  ↔ cbnexus      probabilistic, gated on uniqueness
```

Passes 1 and 2 are exact joins on normalised keys and do most of the work.
Because clusters merge transitively through a union-find, a person on Naukri
pulls their gig row and their CBNexus row into the same cluster for free — which
is how 15 people end up matched across all three files without pass 3 touching
them.

Normalisation before joining is what makes the exact passes work:

* **phone** — `+919000000254`, `919000000254`, `09000000254`, `9000000254` and
  `+91-9000000131` all reduce to the bare 10-digit subscriber number.
* **email** — lower-cased, and `alt.nikhil.chopra70@example.com` collapses to
  `nikhil.chopra70@example.com`. Two rows, one person.
* **city** — Bangalore/Bengaluru, Gurgaon/Gurugram, trailing whitespace, casing.
  Delhi, Noida and Gurugram are kept as distinct cities **and** grouped into a
  `Delhi NCR` metro, because "Delhi NCR" appears verbatim in source3 and cannot
  be resolved to one city. Pass 3 blocks on metro, not city — the same person is
  listed as `new delhi` in one file and `Delhi NCR` in another.

### Pass 3 refuses to guess

Name + city is where you can quietly destroy a database. The rule:

> Inside a (name, metro) block, if **any single source contributes two different
> clusters**, that name is a homonym in that city. Merge nothing, log the
> ambiguity.

This is the planted trap, and it fires exactly once:

**Arjun Mehta, Noida.** CBNexus has two of them — `9000000131` and `9000000272`.
Naukri has one, on `9000000131`, so pass 2 already pairs those. The gig roster
has an Arjun Mehta in Noida with *no phone at all* and a completely different
skill set. Nothing in the data says which of the two he is. So the pipeline
produces **three separate Arjun Mehta records** and writes
`homonym_ambiguous_match` into `data_issue`. A fuzzy matcher with a similarity
threshold would have merged all three and been confidently wrong.

The same guard keeps the two **Deepak Nair**s apart — same name, different email,
one in Bengaluru and one in Delhi.

Where pass 3 *does* fire it is on four people (Manish Bhatia, Divya Chopra,
Karan Chopra, Vikram Mehta) who appear in the gig roster and CBNexus but never
on Naukri. Each block contains exactly one cluster per source, so there is only
one possible pairing. They are stored with `match_confidence = 'probable'` rather
than being passed off as certain.

### Schema

```
source_file      one row per CSV, with a sha256 of the bytes
source_record    every row of every file, raw JSON + normalised fields.
                 Append-only. Nothing is ever deleted.
person           the golden record. DERIVED — can be dropped and rebuilt
                 byte-identically from source_record at any time.
person_source    which source rows make up a person, and WHICH RULE attached
                 each one. Start here when auditing a merge.
skill / person_skill    proper junction, not a comma string
field_conflict   every cross-source disagreement, with the value that lost
data_issue       every data-quality problem found, with the action taken
audio_submission Task 3 writes here, pointing at person
```

Two views ship with it: `v_person_full` (person + skills + audio count) and
`v_merge_audit` (every person expanded to its source rows and match rules).

Survivorship is explicit in `src/merge.py` — longest name wins (`Rohit Verma`
beats `R. Verma`), city by majority vote with CBNexus as tie-breaker, CTC from
Naukri, rate from gig, verification from CBNexus, skills unioned. Where two
sources disagree on a field they both carry, **both values are written to
`field_conflict`** before one is chosen; nothing is silently overwritten.

### Auditing a merge

```sql
SELECT * FROM v_merge_audit WHERE full_name = 'Isha Chopra';
```

shows the three source rows, which file each came from, and whether it was
attached by `email_identity`, `phone_exact` or `name_metro_unique`.

---

## Task 2 — n8n

Full detail in [`n8n/README.md`](n8n/README.md). In short: a scheduled/manual
flow pulls untagged people from the app's API, an LLM node with a structured
output parser classifies each into `automation-heavy` / `web-dev` / `data` /
`hybrid` / `unclear` with a confidence and a rationale, and the batch is written
back onto the `person` rows in a single request.

The LLM node's error output runs a deterministic keyword classifier instead of
failing the batch, so the flow completes with or without an API key and every
person records *how* they were tagged (`skill_category_source`).

Verified on **n8n 2.35.3**: imported, executed, 56 people tagged and written
back, `still_untagged: 0` — see `n8n/last_execution_evidence.json`.
`node n8n/verify_code_nodes.mjs` runs the workflow's own Code-node JavaScript
against fixtures without opening n8n.

---

## Task 3 — audio collection app

Enter name and phone, then **record in the browser** (MediaRecorder, with a live
input meter so you can see the mic is working) **or upload a file**. On submit
the app stores the audio, extracts its properties, and writes a row into the
same database from Task 1 — matching the submitter to their existing merged
person record by normalised phone number, using the same `clean_phone` the
pipeline uses. Unknown numbers create a new person flagged for review.

Extracted automatically for every submission:

| Required | How |
|---|---|
| Duration | container header, else recomputed from the decoded sample count |
| Sample rate (kHz) | ffprobe stream metadata |
| Bitrate (kbps) | container header, else file size ÷ duration |
| Loudness (dB) | mean RMS in dBFS **and** EBU R128 integrated LUFS |

| Bonus — quality | How |
|---|---|
| Noise floor | quietest analysis window (RMS trough) — the pauses in speech |
| Estimated SNR | mean RMS − noise floor |
| Clipping % | samples pinned at full scale ÷ total samples |
| Silence % | `silencedetect` at −35 dB |
| Score 0–100 + flags | every deduction traceable to one of the above |

All of it is ffmpeg — `astats`, `ebur128` and `silencedetect` in a **single
decode pass**. No librosa, no numpy, no pydub. See the stuck log for why.

Duplicate submissions are caught by SHA-256 of the file bytes before insert.

---

## Task 4 — data issues

[`DATA_ISSUES.md`](DATA_ISSUES.md) is **generated** by
`python -m src.pipeline report`, straight out of the `data_issue` table, so it
cannot drift away from what the code actually does. 296 instances, 22 types.
The ones worth naming:

| Problem | Where | What I did |
|---|---|---|
| Row with every field rotated one column right | `gig` row 19 | Detected via "the email column holds no email but another column does", rotated back, re-parsed — and it then turned out to be a duplicate of row 6 |
| Header row repeated mid-file | `cbnexus` row 15 | Quarantined, not ingested as a person named "Name" |
| `Current CTC` mixes rupees and lakhs | `naukri` | `4.2` → 420,000. The two populations are cleanly separated (max lakh-style 11.9, min rupee-style 327,287) so a threshold is safe — asserted in tests |
| `rate` mixes `1415/hr` and `15k/month` | `gig` | Normalised to INR/hour at 160 billable hours/month, original unit kept |
| Four date formats in one column | `naukri` | `07/13/2026` proves the slash format is US `mm/dd`, which settles the otherwise-ambiguous `07/03/2026` |
| Applications dated after the file was issued | `naukri` | Kept and flagged, not dropped — the data is real, the date is wrong |
| `alt.` email alias = second registration | `naukri` rows 26 & 36 | Alias prefix stripped for identity; golden record keeps the real address |
| Abbreviated given name | `R. Verma` / `Rohit Verma` | Same-surname + initial-prefix rule; the longer name survives |
| Two people, one name, one city | Arjun Mehta, Noida | **Not merged.** Logged as ambiguous |
| CTC and gig rate imply very different pay | 9 people | Both kept in `field_conflict` — a salaried CTC and a gig hourly rate are not the same quantity |
| Blank row | `gig` row 11 | Quarantined |
| Case/whitespace chaos | all three | Normalised; matching keys are case-insensitive |

Counts always reconcile: `rows in file = usable + quarantined`, and every usable
row belongs to exactly one person — both asserted in `tests/test_pipeline.py`.

---

## Tests

```bash
python -m pytest tests -q     # 73 passed
```

* `test_normalize.py` — every normaliser, including the arguable decisions
  (lakh threshold, US date order, what counts as an initial match)
* `test_pipeline.py` — end-to-end over the real CSVs. Asserts **both** failure
  directions: the Arjun Mehtas and Deepak Nairs must stay apart, Isha Chopra must
  come together across all three files. Plus: no person holds two phone numbers,
  no person holds two email identities, every usable row is claimed exactly once,
  and two consecutive builds are byte-identical.
* `test_audio.py` — fixtures synthesised with ffmpeg at runtime; asserts the four
  required properties, that LUFS is read from the summary block and not the first
  progress frame, that clipping and near-silence are caught, and that a non-audio
  file fails softly instead of 500-ing.

---

## Stuck log

### 1. Matching two files that share no key at all — and nearly over-merging

**Stuck:** source2 (gig) has emails but no phones; source3 (CBNexus) has phones
but no emails. I had joined naukri↔gig on email and naukri↔cbnexus on phone,
and then still had 16 people who never appeared on Naukri at all — 11 in the gig
roster only, 1 in CBNexus only, and 4 sitting in both files with nothing to join
them on. The obvious move was fuzzy name matching.

**What I searched:** "entity resolution without common key", "record linkage
blocking key", "python dedupe library", "rapidfuzz token_sort_ratio threshold".

**What I asked AI:** how to pick a similarity threshold for name+city matching,
and whether to use the `dedupe` library or `rapidfuzz`.

**What I rejected and why:** both suggestions, and the whole framing. A
similarity score answers "how alike are these two strings", which is not the
question — the question is "is there more than one candidate". I wrote an audit
query instead:

```sql
SELECT name_key, metro, count(DISTINCT source_id), count(*)
FROM source_record WHERE is_usable=1 GROUP BY 1,2 HAVING count(*) > 1;
```

That surfaced **Arjun Mehta in Noida three times, with two different phone
numbers in the same file and two disjoint skill sets** — two genuinely different
people. Any threshold loose enough to pair up my leftovers would also have merged
those. So the rule became a uniqueness *gate* rather than a similarity *score*:
merge only when each source contributes exactly one candidate to the block, and
log the ambiguity otherwise. Zero tuning parameters, and the decision is
explainable to a recruiter looking at a row.

**How I know it worked:** `test_pipeline.py` asserts both directions — three
distinct Arjun Mehtas, two distinct Deepak Nairs, one Isha Chopra spanning all
three files.

### 2. Every recording came back at exactly −70.0 LUFS

**Stuck:** I had chosen ffmpeg's `ebur128` filter for loudness. Every clip —
loud, quiet, silent — reported `-70.0 LUFS`, which is the R128 floor. The RMS
number from `astats` in the *same* command was varying correctly, so the decode
was fine and my parsing had to be wrong. But the string I was looking for was
right there in the output.

**What I searched:** "ffmpeg ebur128 always -70 LUFS", "ebur128 integrated
loudness summary vs realtime".

**What I asked AI:** why ebur128 would report the floor for a clip that astats
measures at −22 dB RMS.

**What actually fixed it:** dumping the raw stderr and reading it instead of
regexing it. `ebur128` prints a **progress line every 100 ms** that also contains
`I: -70.0 LUFS` — the first frame, before enough audio has been gated, always
reads −70. My regex was matching that first line. The integrated value only
exists in the block after `Summary:`. One-line fix: split on `Summary:` first,
parse only from there.

**What I rejected:** the AI's first suggestion, to switch to `pyloudnorm`. That
would have pulled in numpy + soundfile to work around a bug in twelve characters
of my own parsing, and I would not have understood the failure. `test_audio.py`
now has a regression test asserting two different clips report two different
LUFS values.

### 3. Browser recordings had no duration

**Stuck:** files uploaded from disk analysed perfectly. Recordings made in the
browser came back with `duration: null`. `ffprobe` reported `N/A`.

**What I searched:** "MediaRecorder webm duration N/A ffprobe", "webm no duration
header".

**Why it happens:** MediaRecorder writes a *live* WebM stream. The duration lives
in the Segment Info header, which is written at the *start*, before the length is
known — so it stays unset. Every "fix" on the internet is `ffmpeg -i in.webm -c
copy out.webm` to remux and rewrite the header.

**What I rejected and why:** remuxing every upload. It doubles the I/O and writes
a second copy of the file to fix a number I can get for free — I am already
decoding the audio for loudness, and `astats` reports the exact sample count.
`duration = samples / sample_rate` is more accurate than the container header
anyway. The code records which path was used in `duration_source`, so the
difference is visible rather than hidden.

**Related trap found on the way:** Opus *always* decodes at 48 kHz regardless of
what the microphone did, so the reported sample rate for a browser recording is
the decoder's, not the hardware's. The code says so in a comment rather than
pretending the number means something it does not.

### 4. (smaller) `n8n execute` from the CLI

`n8n import:workflow` accepted the file, but `n8n execute --id=...` died with
`No active execution found` and no useful log at debug level. Rather than burn
time on the CLI, I started `n8n start`, created the owner account through
`POST /rest/owner/setup`, and triggered the workflow through
`POST /rest/workflows/:id/run` with `triggerToStartFrom`. That worked first try
and gave me a full execution record — which is now committed as
`n8n/last_execution_evidence.json`. Sometimes the fastest way past a broken
entry point is a different entry point.

---

## Decisions I would defend, and their trade-offs

| Decision | Trade-off accepted |
|---|---|
| Stdlib-only pipeline (no pandas) | More lines of code; in exchange, zero dependency risk and total control over the per-cell issue log, which is the whole point of Task 4 |
| ffmpeg for all audio, no librosa | Parsing stderr is uglier than calling a function; in exchange, ~120 MB less to deploy on a free tier and one decode pass instead of three |
| Uniqueness gate instead of a fuzzy threshold | Leaves a handful of genuinely-ambiguous people unmerged; in exchange, never merges two real humans into one record |
| Both values kept on conflict | More rows in the database; in exchange, no silent data loss and every merge is reversible |
| `person` is derived and rebuildable | The build must stay deterministic; in exchange, matching rules can be changed and re-run without re-ingesting anything |
| SQLite | Breaks under concurrency (see `SCALE.md`); in exchange, the whole thing clones and runs in one command with no services to start |
