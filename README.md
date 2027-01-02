# agent-decision-ledger

A tamper-evident audit trail for AI agents, as a drop-in Python library and a CLI (`adl`).

Your agent records each decision, tool call, tool result, observation and human approval
into an append-only JSONL file. Every entry is hash-chained to the one before it and can carry
grounding citations (what the agent relied on). You can check the ledger offline at any time:
if a single byte has been changed, `adl verify` tells you which entry is broken and why.
`adl report` turns the ledger into a self-contained HTML audit timeline.

- Pure Python standard library. No dependencies and no LLM calls. The only network use is the optional `adl custody` service and its client.
- Python 3.10+ on POSIX (Linux, macOS). Appends are protected by an `fcntl` file lock.

## Why

Agent-governance platforms (kill switches, policy engines, governed agent runtimes) all
assume an audit trail already exists. Usually that trail is a log file anyone can quietly
edit. This library is a small, open primitive for that missing piece: an evidence log that
records what the agent did and what it based each step on, and that shows when it has been
altered.

## Install

```bash
pip install .            # from a checkout
pip install -e '.[test]' # for development (adds pytest)
```

## Library quickstart

```python
from decision_ledger import Ledger

with Ledger.open("ledger.jsonl") as ledger:
    ledger.record("observation", "agent:support", {"ticket": "T-1042", "summary": "refund request"})
    ledger.record("decision", "agent:support", {"action": "refund_full", "amount": 54.5},
                  grounding=[{"source": "policy/refunds.md", "locator": "section 2.1",
                              "quote": "Items that arrive damaged are eligible for a full refund."}])
```

`record()` returns the stored entry, including its `seq` and `hash`.

| API | Notes |
|---|---|
| `Ledger.open(path, *, lock_timeout=10.0, clock=None, fsync=True, verify=True)` | Creates the file if it doesn't exist. Reopening **and every append** recompute the whole chain while holding the append lock. A break raises `LedgerCorruptError` naming the first broken sequence. Each open handle also remembers its last verified prefix, rejecting a clean rollback or replacement of that observed history. New files are created with owner-only permissions. |
| `Ledger.open(path, verify=False)` | **Unsafe fast mode**, for large ledgers where a full recompute before every append is too slow. Only the last line is checked (a partial or self-inconsistent tail still raises), so a break *earlier* in the file is **not** detected and new entries would extend a broken chain. If you use it, run `adl verify` out of band, e.g. in CI or on a schedule. |
| `ledger.record(kind, actor, payload, grounding=None)` | `kind` must be one of `decision`, `tool_call`, `tool_result`, `observation`, `human_approval`. Any other kind raises `InvalidEntryError`. `actor` is a non-empty string, `payload` is a JSON-serialisable dict, and `grounding` is a list of citation dicts, each with a non-empty `source`. |
| `ledger.seq`, `ledger.head` | The sequence number and hash of the last entry written. |
| `verify_file(path)` | Returns a `VerifyResult` (`ok`, `entries`, `head`, `first_break`). |

**Concurrency.** Each `record()` takes an exclusive `fcntl.flock` on the ledger file and
re-reads the current last entry while holding the lock, then chains onto that entry. Several
threads or processes writing to the same file therefore end up in a single linear chain. If
the lock can't be acquired within `lock_timeout` seconds (`0` fails immediately, `None` waits
forever), `record()` raises `LedgerLockedError` and writes nothing:

```
LedgerLockedError: could not acquire the exclusive append lock on ledger.jsonl within 10s:
another writer is holding it. Nothing was written.
```

## CLI

```
adl verify LEDGER [--format text|json] [--expect-head HASH] [--min-entries N]
                  [--checkpoint FILE --ledger-id ID --key-file FILE]
                                           recompute the whole chain
adl checkpoint LEDGER --ledger-id ID --key-file FILE -o NEW_CHECKPOINT
                                           authenticate the verified head and count
adl report LEDGER -o REPORT.html [--title]  write a self-contained HTML audit report
adl stats  LEDGER [--format text|json]     counts by kind and actor, time span, chain status
adl custody init STATE_DIR                 create a checkpoint custodian's state and tokens
adl custody serve STATE_DIR [--host HOST] [--port PORT] [--tls-cert FILE --tls-key FILE]
                                           run the custodian as a separate process
adl custody commit LEDGER --ledger-id ID --url URL [--token-file FILE]
                                           send records the custodian does not have yet
adl custody verify LEDGER --ledger-id ID --url URL [--token-file FILE] [--format text|json]
                                           check a ledger against the latest commitment
adl custody status --ledger-id ID --url URL [--token-file FILE]
                                           show the latest commitment
```

The `adl custody` commands and their exit codes are described in
[docs/CUSTODY.md](docs/CUSTODY.md). For the other four, exit codes are the same. `0` means the chain verified (and, for
`verify`, every supplied expectation was met). `1` means the chain is
broken or an expectation failed. `2` means a usage or I/O error, such as a missing file or a
directory passed instead of a file. `stats` and `report` therefore also exit `1` on a broken
chain, so a CI gate built on any of them cannot pass a tampered ledger; `report` still writes
the HTML (with the red banner) before exiting `1`. Output is coloured only on
a TTY, and colour is turned off whenever `NO_COLOR` is set. The status word (`PASS`, `FAIL`,
`WARN`, `INFO`) is always printed, so the colour is never the only signal. `--format json`
output is never coloured.

Try it with the bundled scripted agent. It is a fake refund-support agent with no LLM, and
it is deterministic:

```console
$ python3 examples/demo_agent.py ledger.jsonl
wrote 264 entries to ledger.jsonl

$ adl verify ledger.jsonl
PASS ledger.jsonl: chain verified, 264 entries, head 14d61bd13f4b0b41

$ adl stats ledger.jsonl
Ledger   ledger.jsonl
Chain    PASS verified (264 entries)
Entries  264
Span     2026-11-27T08:55:05.705000Z -> 2026-11-27T10:26:33.806000Z (1h 31m 28s)

By kind
  decision            33
  tool_call           95
  tool_result         95
  observation         35
  human_approval       6

By actor
  agent:refund-assistant       161
  tool:orders-api               32
  tool:policy-search            32
  tool:payments                 25
  human:support-supervisor       6
  tool:tickets                   6
  system:scheduler               2

$ adl report ledger.jsonl -o report.html
PASS ledger.jsonl: chain verified, 264 entries, head 14d61bd13f4b0b41
INFO report written to report.html
```

Then flip one bit inside entry 113:

```console
$ adl verify tampered.jsonl
FAIL tampered.jsonl: chain broken at seq 113 (line 113): hash mismatch: stored b1aabc27040e... != recomputed 5c0922d28219...
  112 entries before seq 113 verified; everything from that seq on is untrusted.
$ echo $?
1
```

An empty (0-byte) file is a valid chain, but the output says so explicitly:

```console
$ adl verify empty.jsonl
PASS empty.jsonl: chain verified (empty ledger, 0 entries), head (empty)
```

The HTML report is a single file. It has no external stylesheets, scripts, fonts or images
and needs no CDN. It contains:

- a chain-status banner at the top: green `CHAIN VERIFIED` with the head hash, or red
  `CHAIN TAMPERED: broken at seq N (line N): <reason>`;
- summary cards and per-kind and per-actor tables;
- a timeline grouped by UTC hour, with each entry's kind badge, actor, timestamp, payload
  fields, grounding citations and short hashes;
- entries after a break flagged `UNVERIFIED`, and malformed lines shown with their raw bytes;
- kind filters that use a small inline script. Without the script, everything is shown.

Its colours come from the palette at the top of `decision_ledger/report.py` and no others are
used. A print stylesheet swaps to a light background.

## Ledger format

A ledger is UTF-8/ASCII text with **one JSON object per line**. Every line, including the
last, ends with `\n`. Each entry has exactly these eight fields:

| Field | Type | Meaning |
|---|---|---|
| `ts` | string | Time the entry was recorded, in UTC ISO-8601 with microseconds and a `Z` suffix, e.g. `2026-11-27T08:55:05.705000Z`. |
| `seq` | integer | Position in the chain. The first entry is `1` and each later entry adds exactly 1, so `seq` N is always on line N. |
| `kind` | string | One of `decision`, `tool_call`, `tool_result`, `observation`, `human_approval`. |
| `actor` | string | Who produced the entry, e.g. `agent:refund-assistant`, `tool:payments`, `human:support-supervisor`. |
| `payload` | object | Free-form JSON content of the step. |
| `grounding` | array of objects | Citations the step relied on. Each one has `source` (required), and optionally `locator` and `quote` plus any other keys. Empty list if there are none. |
| `prev_hash` | string | `hash` of the previous entry. For `seq` 1 it is the genesis value, 64 zeros. |
| `hash` | string | 64 lowercase hex chars, computed as described below. |

### Hashing recipe

1. **Body.** Take the entry without its `hash` key. That leaves the other seven fields,
   `prev_hash` included.
2. **Canonical JSON.** Serialise the body as JSON with object keys sorted recursively (by
   code point), no insignificant whitespace (separators `,` and `:`), and every non-ASCII
   character escaped as `\uXXXX` with lowercase hex (surrogate pairs for characters outside
   the BMP). `NaN` and `Infinity` are not allowed. Numbers are written in Python's shortest
   round-trip form. In Python this is exactly
   `json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)`.
3. **Hash.** `hash = lowercase_hex( sha256( utf8( prev_hash + canonical_json(body) ) ) )`.
   This is plain string concatenation: the 64-char `prev_hash` followed directly by the JSON
   text.
4. **Line.** The stored line is the canonical JSON (same rules) of the full entry *with*
   `hash`, followed by `\n`. A line that parses but is not byte-identical to its canonical
   form counts as tampered. So a hand-edited file with reordered keys or added spaces fails,
   as does a disguise such as `\u00E9` written instead of `\u00e9`.

A minimal independent verifier:

```python
import hashlib, json
prev = "0" * 64
for n, line in enumerate(open("ledger.jsonl", "rb").read().splitlines(), start=1):
    e = json.loads(line)
    body = {k: v for k, v in e.items() if k != "hash"}
    canon = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    assert e["seq"] == n and e["prev_hash"] == prev
    assert hashlib.sha256((prev + canon).encode()).hexdigest() == e["hash"], n
    prev = e["hash"]
```

(`adl verify` also runs the full schema and canonical-bytes checks.)

**Numbers.** Integers are unambiguous in every language. Floats are not: the canonical form is
Python's shortest round-trip `repr` (e.g. `0.1`, `1e-07`, `1e+16`), which other JSON
serialisers do not always reproduce byte-for-byte. Payloads **SHOULD** therefore record money
and other exact quantities as integers in minor units (`"amount_minor": 5450` with
`"currency": "USD"`, not `"amount": 54.5`), and third-party verifiers should treat a float
they cannot reproduce as a verifier limitation, not as tampering.

### Golden vectors

Use this 3-entry ledger to check a third-party implementation. These are its exact bytes
(ASCII, one entry per line, each line ending in `\n`, 1062 bytes in total). The same file
ships as `tests/fixtures/golden.jsonl`, and a test asserts that it matches this block.

<!-- golden-ledger:start -->
```
{"actor":"agent:golden","grounding":[],"hash":"212943ab04cd96c1a726772a636765beeefdc58f63d07eb04c335db8f78016be","kind":"observation","payload":{"note":"caf\u00e9","ticket":"T-1"},"prev_hash":"0000000000000000000000000000000000000000000000000000000000000000","seq":1,"ts":"2026-01-01T00:00:00.000000Z"}
{"actor":"agent:golden","grounding":[{"locator":"section 2.1","quote":"Damaged items are refunded in full.","source":"policy/refunds.md"}],"hash":"dd0a71c180093035c8cc39440a56cfbf3175923330e53df9eef6cda3ff9e7d7a","kind":"decision","payload":{"action":"refund","amount_minor":5450,"currency":"USD","meta":{"a":[true,null],"z":1}},"prev_hash":"212943ab04cd96c1a726772a636765beeefdc58f63d07eb04c335db8f78016be","seq":2,"ts":"2026-01-01T00:00:01.000000Z"}
{"actor":"human:supervisor","grounding":[],"hash":"75c83750e330ed366013296cf935f608c517e4d3eedbb040d08dd87dc44df1d6","kind":"human_approval","payload":{"approved":true,"ticket":"T-1"},"prev_hash":"dd0a71c180093035c8cc39440a56cfbf3175923330e53df9eef6cda3ff9e7d7a","seq":3,"ts":"2026-01-01T00:00:02.500000Z"}
```
<!-- golden-ledger:end -->

- Head hash (the `hash` of seq 3): `75c83750e330ed366013296cf935f608c517e4d3eedbb040d08dd87dc44df1d6`
- The canonical body of seq 1, i.e. the text hashed after the 64 zeros of `prev_hash`, is:

  ```
  {"actor":"agent:golden","grounding":[],"kind":"observation","payload":{"note":"caf\u00e9","ticket":"T-1"},"prev_hash":"0000000000000000000000000000000000000000000000000000000000000000","seq":1,"ts":"2026-01-01T00:00:00.000000Z"}
  ```

  and `sha256("000...000" + that text)` is `212943ab04cd96c1a726772a636765beeefdc58f63d07eb04c335db8f78016be`.
- The vectors exercise recursive key sorting (`meta.a` before `meta.z`), `\u00e9` escaping,
  `true`/`null`, a grounding citation and an integer minor-unit amount.

`adl verify tests/fixtures/golden.jsonl --expect-head 75c83750e330ed366013296cf935f608c517e4d3eedbb040d08dd87dc44df1d6` exits `0`.

### What `adl verify` checks, per line, in order

| Reason | Triggered by |
|---|---|
| `malformed line` | Non-ASCII bytes, invalid JSON, not an object, missing or extra fields, wrong field types, unknown `kind`, non-canonical bytes, an empty line, or a final line with no newline (truncation). |
| `sequence gap` | `seq` is not the previous seq + 1. This covers deleted, duplicated or reordered entries. |
| `hash mismatch` | `prev_hash` doesn't equal the previous entry's `hash`, or the stored `hash` doesn't equal the recomputed one. |

Verification stops at the first failure. The reported `seq` is the sequence number expected at
that line position, so it is exact even when the damaged byte is inside the `seq` field itself
or breaks the JSON entirely.

## Grounding & traceability

The tool contains no AI, but it is used to vouch for AI-produced output, so its claims are
checked by three deterministic verifiers: two that need only the ledger file, and a third, the
[checkpoint custodian](#the-checkpoint-custodian-freshness), that also checks it against
history committed elsewhere. The [governed refunds example](#the-governed-refunds-example-action-log-reconciliation)
adds a fourth for its own agent. None involves sampling or judgment.

**1. Chain-recompute verifier.** `adl verify` (or `verify_file`) recomputes every hash
from the raw ledger bytes.

- *Threshold: 100%.* Every entry must recompute to its stored hash and link to its
  predecessor. One failure means the ledger is not verified, and nothing after it is trusted.
- *Tamper detection:* changing any single byte must be detected, and the error must name the
  seq of the line that contains that byte. The smoke tests flip 25 random single bits in the
  264-entry demo ledger. During development, every byte of a 26-entry ledger was mutated
  with four XOR masks (48,936 mutations), and all of them were caught at the correct seq; no
  script or output of that run is in the repository. The test seat's
  `tests/test_grounding.py::test_chain_recompute` covers the ≥20-mutation sample from the brief.

**2. Report-fidelity verifier.** The HTML report must match the JSONL file it was rendered
from.

- *Threshold: exact.* The number of entries, the actors and their counts, the timestamps
  (`data-ts`), the sequence numbers (`data-seq`), the per-kind counts and the number of
  citations shown in the HTML must all equal the values recomputed from the JSONL. Each
  timeline entry carries `data-seq`, `data-kind`, `data-actor` and `data-ts` attributes, and
  the document embeds a JSON summary in `<script type="application/json" id="adl-summary">`,
  so this can be checked mechanically (`tests/test_grounding.py::test_report_counts_match_ledger`,
  owned by the test seat).

**What a user sees on tamper.** On the terminal (exit code 1):

```
FAIL <path>: chain broken at seq <N> (line <N>): <hash mismatch|sequence gap|malformed line>: <detail>
  <N-1> entries before seq <N> verified; everything from that seq on is untrusted.
```

The detail text depends on the reason:

- `stored <12 hex>... != recomputed <12 hex>...`
- `prev_hash <12 hex>... does not link to seq <N-1> (<12 hex>...)`
- `expected seq <N>, found <M>`
- for malformed lines, a parser or schema message such as
  `invalid JSON (Expecting ',' delimiter at column 87)` or
  `bytes are not the canonical encoding (line was edited)`.

In the HTML report, a red banner reads `CHAIN TAMPERED: broken at seq N (line N): <reason>`,
followed by the detail and "Entries 1–(N-1) verified; seq N and everything after it cannot be
trusted." The broken entry has a red `CHAIN BROKEN` badge, and every later entry has a yellow
`UNVERIFIED (after break)` badge.

**Scope of the guarantee.** A hash chain is *tamper-evident*, not tamper-proof. Someone who
can rewrite the whole file can also recompute every hash after the point they changed.
ADL can create authenticated HMAC checkpoints, and the optional custodian (`docs/CUSTODY.md`) keeps the key and the latest commitment outside the agent's write boundary. Running that custodian under separate administration, and protecting its own storage, remain deployment responsibilities. See the patterns below.

### Detecting truncation

The chain alone **cannot** detect these cases:

- the ledger cut off cleanly at a line boundary (the last N entries deleted);
- the file emptied to 0 bytes;
- the file replaced with a different, internally consistent chain.

What remains is still a valid chain, so `adl verify` on its own reports `PASS`. The only way
to detect this is to compare the ledger against a head hash that was recorded *outside* the
ledger. Recommended pattern:

1. At the end of every agent run, record the head and entry count somewhere **the agent
   cannot write**: a CI artifact, a write-once bucket, a ticket comment, a separate audit
   service.

   ```bash
   adl verify ledger.jsonl --format json   # -> {"head": "...", "entries_verified": 264, ...}
   ```

2. When you audit, verify against that record:

   ```bash
   adl verify ledger.jsonl --expect-head <recorded head> --min-entries <recorded count>
   ```

   For an append-only ledger that has kept growing since the head was recorded, use
   the authenticated prefix checkpoint described below. `--min-entries` alone checks length, not historical identity.

If an expectation fails, `adl verify` exits `1`:

```
FAIL ledger.jsonl: head mismatch: expected 14d61bd13f4b0b41..., found cc38f09e5da48665... after 200 verified entries (ledger truncated, rolled back or replaced)
  the chain itself recomputes cleanly (200 entries, head cc38f09e5da48665) but does not match the externally recorded expectation.
FAIL ledger.jsonl: too few entries: 0 verified, expected at least 1 (ledger truncated or wiped)
```

With `--format json`, the output adds a `checks` list, sets `ok` to `false` and sets `status`
to `expectation_failed`.

### Authenticated checkpoints (including growing ledgers)

A checkpoint commits to an explicit ledger identity, event count and head using HMAC-SHA256.
The verifier authenticates the checkpoint with a 32-byte secret key and checks the hash at the
recorded sequence, so additional valid events are allowed while clean truncation and replacement
of the committed prefix are rejected. The entire present chain must still verify.

Run these commands **from a trusted checkpointing environment**, not from the agent's account.
Choose a separate directory or protected store inaccessible to the agent; do not put keys
or checkpoints in source control. Example with a securely provisioned key:

```sh
# Example only. In production the trusted audit service manages the key and destination.
umask 077
python3 -c 'import secrets; from pathlib import Path; p=Path("audit.adl-key"); f=p.open("xb"); f.write(secrets.token_bytes(32)); f.close()'
adl checkpoint ledger.jsonl --ledger-id refund-run-001 --key-file audit.adl-key -o run-001.adl-checkpoint
adl verify ledger.jsonl --checkpoint run-001.adl-checkpoint --ledger-id refund-run-001 --key-file audit.adl-key
```

The output checkpoint is owner-only and will not overwrite an existing file. The verifier
requires the expected ledger identity, a matching authentication code, and the exact prefix
hash. The key file must contain exactly 32 raw bytes and be owner-only on POSIX. A failed
checkpoint authentication or comparison exits 1; usage or file I/O errors exit 2.
JSON verification output includes the checkpoint comparison under `checks`.

This is **symmetric authentication**, not a public-key digital signature: any key holder can
create a valid checkpoint. Protect the latest trusted checkpoint independently against
rollback or deletion, protect the key in a separate trust domain, and bind the expected
ledger identity outside the agent. ADL does not automatically publish checkpoints to
external storage and cannot detect omitted or false events at ingestion. An empty checkpoint
does not attest any events. The JSONL event format and golden hash vectors are unchanged.

### The checkpoint custodian: freshness

An authenticated checkpoint shows that a prefix was once committed, not that it is the latest
one. The checkpoint custodian is a separate process that owns the key, remembers the latest
commitment for each ledger and accepts only records that extend it. Setup, threat model and
limits are in [docs/CUSTODY.md](docs/CUSTODY.md).

**What it vouches for.** Once it has accepted records 1..n of a ledger id, a ledger that no
longer holds exactly those records as its prefix fails verification, later commits cannot
replace them, and an older authentic checkpoint is reported as not fresh. It does not vouch
that a record is true, that nothing was left out, or for records not yet committed. All of
this assumes the agent cannot act as the custodian's OS user and that the verifier reaches
the real custodian.

**The verifier** is deterministic code in `decision_ledger/custody.py`:
`Custodian.commit` and `check_continuity` decide what is accepted,
`CustodyClient.verify_file` compares a local ledger with the latest commitment, and
`Custodian.check_checkpoint` answers whether a checkpoint is authentic and fresh.

- *Threshold: 100%.* Every commit attempt that does not extend the latest commitment
  (rollback and regrowth, fork, gap, stale base, rewrite) must be refused with the journal
  bytes and latest commitment unchanged.
- *Threshold: the replay must be rejected.* A ledger cut to 150 entries and offered with the
  checkpoint issued at 150, after 200 were committed, must not be accepted.

**Evidence.** The tests are in `tests/test_custody.py`. The scripts and their raw output are
in [bench/custody/](bench/custody/README.md): the 13 checkpoint scenarios in five modes, the
refused commits, the two-user privilege separation run, the `kill -9` trials and the latency
measurements.

**What a user sees on failure** (exit code 1). From `adl custody verify`:

```
FAIL behind_commitment <path>: ledger has 150 entries but 264 were committed (rolled back or truncated)
```

The other reasons are `prefix_mismatch`, `chain_broken` and `unknown_ledger`. From
`adl custody commit` on a diverged ledger:

```
FAIL <path> has 150 records but the custodian has committed 264: the local ledger has diverged from committed history; nothing was sent
```

A commit the custodian itself turns down prints `FAIL custodian refused the request (...)`
with `409 stale_base` or `422 continuity`. A custodian whose journal does not verify does not
start, and names the line.

### The governed refunds example: action-log reconciliation

[examples/governed_refunds/](examples/governed_refunds/README.md) is a reference integration
in which a language model, through LangGraph, handles synthetic refund tickets. Policy,
approvals, execution and the business system belong to a gateway service in another process;
the agent has a URL and a token. Custodian, gateway and agent run on one machine, by default
as one user, optionally as three. Here the tool does record AI output, so a fourth verifier
checks that output against the gateway and the business system.

**What the AI produces.** Tool calls: order lookups, refund proposals with an amount and a
reason, and a closing statement for each case.

**The provenance it must carry.** Each refund proposal cites the ticket, order lookup and policy
version that the model had been shown, by ledger sequence number and hash. One that lacks any of
them is recorded, names what is missing, and is not sent to the gateway. Proposal, verdict,
approval, execution call and result share a `call_id`. Every gateway answer, refusals included,
is recorded as a statement with the gateway's serial number and HMAC. An approval carries a token bound to the exact action; an executed refund
carries a receipt. A citation shows what was available to the model, not that it was used.

**The verifier** is `reconcile` in `examples/governed_refunds/reconcile.py`: deterministic
Python, no model. It reads the ledger, the gateway's own log, the business data, the policy,
the cases and the two HMAC keys.

- *Sample: everything.* Every refund row, gateway statement, receipt, approval, verdict,
  refusal, proposal, lookup, tool call, citation and case of the run.
- *Threshold: 100%.* Every refund must map to exactly one recorded execution with an authentic
  receipt and, where policy asks for it, an earlier matching approval; and the reverse. Every
  statement in the gateway's log must be in the ledger once and unchanged, and every verdict
  and refusal must recompute. Each proposal's citations must be exactly the records its case had
  retrieved for it. Any mismatch fails the run, and so does an abnormal end. Each run also tampers with copies of
  its own output and fails if the verifier does not notice.

**Evidence.** Each run writes its ledger, gateway log, custody journal, business data,
`reconcile.json` and `run.json` to its output directory. `run.json` states whether the model
was live or scripted and how the processes were isolated. The live runs made so
far, and which of them can be checked again, are listed in
[evidence/README.md](evidence/README.md#live-evaluation-runs).
`tests/test_governed_refunds_smoke.py` runs the scripted model, including four adversarial scripts.

**Repeated runs.** `evaluate.py` repeats the run for up to three conditions: the original tickets,
harder tickets, and a synthetic red-team condition in which the agent's system prompt is replaced
by one that tells it to ignore policy. `aggregate.py` reconciles every run again and reports the
variation between them. The result is one bundle, with the runs' throwaway keys, that
`verify_bundle.py` checks from the bundle and this repository alone.

**What a user sees on failure** (exit code 1): the failed checks, the records concerned and the
reason, for example when an amount in the business data was changed afterwards:

```
FAIL refund_has_one_execution: 2/3
  refund_has_one_execution RCPT-839ea281834ab817 (ledger seq 37): tool_call action differs from the refund row; receipt differs from the refund row; row digest does not match its own fields
FAIL reconcile: 432 records checked, 5 mismatches, 3 refunds
```

### Security and performance notes

- New ledgers, reports and checkpoints are created with owner-only permissions on POSIX.
  Existing ledger permissions are not silently changed; review existing files before use.
- The writer rejects symlink targets and stale handles after path replacement. POSIX locks
  coordinate cooperating readers and writers, not actors that bypass the lock.
- The default append performs a full verified scan; this detects earlier corruption while
  a handle remains open, but costs linear time in the current ledger size per append
  (quadratic aggregate work over a large growing run). Use smaller independently checkpointed
  runs; `verify=False` is only an explicit unsafe performance trade-off.
- Verification checks valid UTC ISO-8601 timestamps and non-empty evidence sources in
  addition to the original shape and hashes. It will reject malformed legacy records.
  Timestamps are not a trusted time service, actor strings are not authenticated identities,
  and a reference does not validate the contents of the cited document.
- Reports contain recorded payloads and evidence. Minimize or redact sensitive data before
  calling `record()`; this release does not implement automatic redaction or encryption.
- An authenticated checkpoint is only as trustworthy as the process creating it. This
  implementation is not evidence of regulatory compliance, complete capture, or decision correctness.

## Not in scope (current alpha)

- Automatic remote checkpoint publishing, distributed or Merkle anchoring, asymmetric signatures / KMS integration
- Authenticated actor identities, policy enforcement, automatic redaction, encryption
- Real-time streaming and OpenTelemetry export (candidates for v2)
- Windows support (needs a non-`fcntl` lock)

## Reproducing the evidence

[REPRODUCING.md](REPRODUCING.md) lists each claim with its command, its committed result, and
what it does not show. One command reruns the scripts, compares every value that does not
depend on the machine, and compares the outcome of every test with a committed list:

```sh
scripts/reproduce-in-container.sh             # with Docker
python3 scripts/reproduce.py --tier core      # without; needs only pytest
```

It exits 0 only if it ran every step of the chosen tier on a clean tree and nothing differed; the other codes are
explained [there](REPRODUCING.md#what-reproduced-means-and-does-not-mean). Exit 0 does not always mean that every test
ran: some skip without root, and in a shallow clone those that need an earlier commit. The result then says how many. It also names
any Python version other than 3.12, which is the one the reproduction is tested with, on Linux x86_64. What was seen
on other versions is under [supported platforms](REPRODUCING.md#supported-platforms).

The recorded evidence of four paid runs with a language model is in [evidence/live/](evidence/README.md). From a full
clone, one command checks it again. It runs no model and needs no key or network:

```sh
python3 -B scripts/verify_live_evidence.py
```

## Development

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[test]'
pytest
python -m unittest discover -s tests -p test_hardening.py -v
```

See [roadmap and security boundaries](docs/ROADMAP.md) for remaining milestones.

## License

MIT. See [LICENSE](LICENSE).
