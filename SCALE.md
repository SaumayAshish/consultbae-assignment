# Task 5 — 5,000 gig workers, one weekend

*What breaks first, in the order it breaks.*

The app in this repo is a single Flask process writing SQLite on a container's
local disk, doing a synchronous ffmpeg decode inside the request. Every one of
those four choices is correct at 20 submissions and wrong at 5,000. Below is
what I would actually change before sending the link, ordered by what fails
soonest rather than by what is most interesting.

## The shape of the load

5,000 workers over a weekend is not 5,000 ÷ 48 hours = 29/hour. Broadcasts
spike: expect roughly half the traffic in the first three hours after the
message goes out, and a second bump on Sunday evening. Plan for a peak of
**~15 concurrent submissions and ~600/hour**, not the average. At a 60-second
clip and 64 kbps Opus that is about **0.5 MB per submission, ~2.5 GB total** —
storage volume is not the problem. Concurrency is.

---

## 1. The filesystem disappears — *breaks immediately, loses data silently*

Render/Railway free tiers have ephemeral disks. A restart, a redeploy, or the
free-tier idle-spindown wipes `data/audio/` and `db/consultbae.db`. The app
comes back up looking healthy, with the merged database rebuilt from the CSVs
and every recording gone. This is the worst failure mode in the list because
nothing errors.

**Change:** audio to object storage (S3/R2/GCS), database to managed Postgres.
Better still, **presigned direct-to-S3 uploads** — the browser PUTs straight to
the bucket and the server only ever receives the resulting key. That removes the
file body from the web tier entirely, which also fixes items 2 and 3.

## 2. SQLite under concurrent writes — *breaks at ~10 concurrent submitters*

SQLite allows one writer at a time. WAL mode plus a 5 s busy timeout (both set
in `app/server.py`) buys some headroom, but at 15 concurrent inserts writers
start timing out and returning 500s to workers who have just recorded 60
seconds of audio and will not do it twice.

**Change:** Postgres. The schema ports as-is apart from `INTEGER PRIMARY KEY` →
`BIGSERIAL` and the partial unique indexes, which Postgres supports natively.
The `person` / `source_record` / `person_source` split was designed for this —
nothing in the merge logic assumes SQLite.

## 3. ffmpeg runs inside the request — *breaks at ~8 concurrent submissions*

A full decode of a 60 s clip takes 0.3–1.5 s of **CPU**, and it happens while
the worker's browser waits. On a 0.5-vCPU free instance, eight simultaneous
submissions queue behind each other, the request times out at 30 s, the worker
retries, and now there are sixteen.

**Change:** accept the upload, write the row with `status = 'pending'`, return
202 immediately, and process metadata in a worker (RQ/Celery, or a Lambda
triggered by the S3 put). The submissions view already renders per-field nulls,
so it degrades to "analysing…" without a redesign. Cap concurrent ffmpeg
processes explicitly — unbounded parallel ffmpeg is how you OOM a small box.

## 4. Duplicates — *the operational problem, not the technical one*

Three separate kinds, and they need different answers:

* **Same file submitted twice** (double-tap Submit, retry after a timeout).
  Already handled: SHA-256 of the bytes is unique-checked before insert. Cheap
  and exact. Should also be idempotency-keyed at the API level so a retried
  request returns the original submission id rather than a 409.
* **Same person submitting several genuinely different recordings.** Not an
  error — the schema allows many submissions per `person_id`. What is needed is
  a policy: latest wins, best-quality wins, or all kept. That is a product
  decision and should be explicit before launch, not discovered afterwards.
* **A worker who is already in the database submitting under a slightly
  different name.** Phone is the join key and it is normalised through the same
  `clean_phone` the pipeline uses, so `+91 90000 00146` and `09000000146` land
  on the same person. But a mistyped digit creates a new person silently.
  At 5,000 people I would add an **OTP** — it verifies the phone, deduplicates
  the identity, and stops abuse, all with one mechanism.

## 5. Browser reality — *breaks for a predictable slice of workers*

Gig workers are on mid-range Android phones on mobile data, which means:

* `getUserMedia` requires **HTTPS** — no TLS, no microphone, no error the user
  understands. Non-negotiable for launch.
* iOS Safari records `audio/mp4`, not `audio/webm`. The client already probes
  `MediaRecorder.isTypeSupported`, and the server accepts both — but this needs
  testing on a real iPhone, not assuming.
* A 60 s upload on flaky 4G will fail part-way. Needs **resumable/chunked
  upload**, or at minimum a client that keeps the blob in memory and offers a
  retry instead of discarding the recording on error.
* Some workers will not grant microphone permission at all. The file-upload path
  is the fallback and must stay prominent.

## 6. Abuse and cost

The endpoint is unauthenticated and accepts 25 MB uploads. One bored person with
`curl` fills the bucket overnight. Before launch: OTP-gated submission, rate
limit per phone and per IP, hard cap on duration server-side (reject anything
over ~3 minutes at probe time, before storing), and a Cloudflare/WAF layer.

Cost at this size is genuinely small — ~2.5 GB in object storage is cents, and
the compute is a few hundred CPU-seconds. The expensive mistake would be
processing audio through a paid transcription/LLM API per submission without a
quality gate; the `quality_score` already in the pipeline is the right place to
put that gate, so obvious junk never reaches a paid API.

## 7. Observability

At 20 submissions you read the table. At 5,000 you cannot. Minimum before
launch: structured logs with a request id, a counter of submissions by
`quality_label`, alerting on the rate of `extraction_error IS NOT NULL`, and a
dead-letter queue for failed processing jobs. Without this, a codec that ffmpeg
cannot read fails quietly for 400 people from one phone model and nobody notices
until Monday.

---

## What I would actually do before launch

Ranked by risk-reduction per hour of work:

1. **Postgres + S3, presigned direct upload.** Fixes 1, 2 and most of 3. Half a day.
2. **HTTPS and a real iPhone test.** Half an hour, and without it a chunk of
   workers simply cannot submit.
3. **Async metadata extraction with a job queue.** Two hours, removes the
   timeout cliff.
4. **OTP on the phone field.** Fixes identity, duplicates and abuse in one
   change. Half a day.
5. **Soak test: 200 concurrent submissions of a 60 s clip.** Two hours, and it
   is the only way to know which of the above I got wrong.

## What I would deliberately *not* do

* Not transcode on upload — store the original, transcode later if needed. A
  transcode in the hot path is another way to fail at exactly the wrong moment.
* Not shard, cache or microservice anything. 5,000 submissions over a weekend
  is a small number; the failures above are all about *concurrency and
  durability*, not scale, and treating them as a scale problem would add moving
  parts that themselves become the next thing to break.
