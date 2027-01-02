# Checkpoint custodian

An HMAC checkpoint (`adl checkpoint`) authenticates a ledger prefix: ledger id, entry
count and head hash. It does not show that the prefix is the latest one. A ledger cut
back to entry 150, presented with the checkpoint once issued for entry 150, verifies.

The custodian is a separate process that owns the checkpoint key and remembers the latest
commitment it accepted for each ledger. A verifier that asks the custodian rejects that
older checkpoint. The code is `decision_ledger/custody.py`, standard library only.

## Threat model

The adversary controls the agent process and its files: it can edit, truncate, replace or
rebuild the ledger, keep old checkpoints, and use the producer token. It cannot read or
write the custodian's state directory or run code as the custodian's user.

The custodian is trusted to:

- keep the key secret and its state directory intact;
- answer truthfully about the latest commitment;
- supply `committed_at` from a correct clock.

The custodian is not trusted for, and does not claim:

- the truth of a record. It checks that records continue the chain, not that they describe
  what happened;
- completeness. An action the agent never recorded is invisible to it;
- the identity of the actor named in a record;
- anything about records that were not committed yet.

The verifier must run outside the agent's control and must reach the real custodian.
Give it the auditor token.

What this gives, under those assumptions: once records 1..n are committed, a ledger that
no longer contains exactly those records as its prefix fails `adl custody verify`, and no
later commit can replace them.

## Running it

```sh
adl custody init /var/lib/adl-custody        # prints producer_token=... and auditor_token=... once
adl custody serve /var/lib/adl-custody       # prints: LISTENING http://127.0.0.1:8787

# producer side
adl custody commit run.jsonl --ledger-id run-42 --url http://127.0.0.1:8787 --token-file producer.token

# auditor side
adl custody verify run.jsonl --ledger-id run-42 --url http://127.0.0.1:8787 --token-file auditor.token
adl custody status --ledger-id run-42 --url http://127.0.0.1:8787 --token-file auditor.token
```

The token file must be owner-only. Without `--token-file` the token is read from
`ADL_CUSTODY_TOKEN`. It cannot be given as an argument. `serve --port 0` picks a free port
and reports it in the `LISTENING` line. SIGTERM and SIGINT stop the service; a commit being
written is finished first. The access log goes to stderr and holds time, method, path and
status, so it does contain ledger ids.

| Exit code | Meaning |
|---|---|
| 0 | done, or verified |
| 1 | verification failed, commit refused, ledger unknown, or the custodian's journal failed verification |
| 2 | usage, permission, authentication, network or other operational error |

### As a different OS user

The separation comes from the operating system. A custodian run by the same user as the
agent protects nothing, because that user can read the key.

```sh
useradd --system --create-home --home-dir /var/lib/adl adl-custody
sudo -u adl-custody adl custody init /var/lib/adl/state
sudo -u adl-custody adl custody serve /var/lib/adl/state
```

Store the producer token in a file owned by the agent's user, mode 0600, and the auditor
token in one owned by the auditor's. The agent's user must not have root or sudo rights,
or be able to modify the Python installation that the custodian runs.

### In a container

```dockerfile
FROM python:3.13-slim
COPY . /src
RUN pip install --no-cache-dir /src && useradd --uid 61001 custodian \
    && install -d -o custodian -g custodian -m 0700 /var/lib/adl
USER custodian
VOLUME /var/lib/adl
ENTRYPOINT ["adl", "custody"]
```

```sh
docker build -t adl-custody -f Dockerfile.custody .
docker run --rm -v adl-state:/var/lib/adl adl-custody init /var/lib/adl/state
docker run -d --name custodian -v adl-state:/var/lib/adl -v /etc/adl-tls:/tls:ro -p 8787:8787 \
    adl-custody serve /var/lib/adl/state --host 0.0.0.0 --tls-cert /tls/cert.pem --tls-key /tls/key.pem
```

This recipe has not been run in this repository's tests. The agent must have access neither
to the volume nor to the Docker socket. The TLS key must be readable by uid 61001.

### Transport

Plain HTTP is accepted only on a loopback address. For any other address use
`--tls-cert` and `--tls-key`, with `--cafile` on the client for a private CA.
`--insecure-allow-remote-http` removes that check; tokens then cross the network in clear
text, and anyone who can alter the traffic can also forge the answers. The client warns
about none of this: it uses the URL it is given. It ignores proxy settings and does not
follow redirects.

Loopback HTTP does not authenticate the server. If the custodian is down, another local
user can bind its port, collect tokens and give false answers. Use TLS on hosts where
that matters.

## State directory

The directory is mode 0700 and its files 0600, owned by the user running the custodian.
The service does not start otherwise.

| File | Content |
|---|---|
| `key` | 32 random bytes. Signs v1 checkpoints and journal records, under different domain strings |
| `tokens.json` | SHA-256 of the producer and auditor tokens |
| `journal.jsonl` | one canonical JSON line per accepted commit; append-only |

A journal record:

| Field | Meaning |
|---|---|
| `version` | 1 |
| `serial` | 1, 2, 3, ... over all ledgers |
| `ledger_id`, `entries`, `head` | the commitment |
| `prev_entries`, `prev_head` | the commitment it extends; 0 and 64 zeros for a ledger's first |
| `committed_at` | UTC, custodian's clock |
| `prev_mac` | `mac` of the previous journal line; 64 zeros on the first |
| `mac` | HMAC-SHA256(key, `agent-decision-ledger/custody-journal/v1` + NUL + canonical JSON of the other fields) |

The record is written and fsynced before the commit is acknowledged. The service holds an
exclusive `flock` on the journal, so a second custodian on the same directory does not start.

At start the journal is replayed. Every MAC, the serial sequence, the `prev_mac` links and
each ledger's own sequence of commitments must check, or the service refuses to start and
names the line. A missing journal is also an error: `init` creates it empty.

If a journal write fails while running, the custodian removes the partial record and
refuses further commits (503) until it is restarted. Reads continue, and `/v1/health`
returns 503.

A crash in the middle of a write can leave an incomplete final line. Such a record was
never acknowledged. The custodian still refuses to start, because it cannot tell a crash
from an edit; the operator must look at the line and remove it.

## Protocol

JSON over HTTP, one request per connection. `Authorization: Bearer TOKEN` on everything
except health. `{id}` is the percent-encoded UTF-8 ledger id, 1 to 256 characters.

| Request | Role | Result |
|---|---|---|
| `GET /v1/health` | none | `ok`, `service`, `api_version` |
| `POST /v1/ledgers/{id}/commit` | producer | the new commitment |
| `GET /v1/ledgers/{id}/latest` | either | the latest commitment |
| `POST /v1/ledgers/{id}/check-checkpoint` | either | `authentic`, `fresh`, `latest_entries` |
| `GET /v1/ledgers/{id}/history` | auditor | `ledger_id`, `commits` (journal records, oldest first) |

A commitment has `ledger_id`, `entries`, `head`, `serial`, `committed_at` and `checkpoint`,
the last being a v1 checkpoint that `adl verify --checkpoint` accepts once saved as a
canonical JSON line (`decision_ledger.checkpoint.write_checkpoint` does that).

**Commit.** The body is `{"from_entries": k, "from_head": h, "records": [...]}`, where the
records are raw ledger lines without the newline. The custodian:

1. requires (k, h) to equal its own latest commitment, or (0, 64 zeros) if it has none;
2. checks each record's shape and canonical encoding, that its sequence number is the next
   one, that `prev_hash` links to the preceding hash starting from the head *it* retained,
   and recomputes the hash;
3. appends one journal record and answers.

It holds only the count and head, not the records, and its work depends on the size of the
delta. An empty `records` list with a matching base returns the current commitment and
writes nothing. A refusal changes nothing.

**Check-checkpoint.** `authentic` means issued under this key for this ledger id. `fresh`
means it also equals the latest commitment. A verifier without the key uses this to reject
an authentic but superseded checkpoint. The answer holds at the time it is given.

Errors are `{"code": ..., "message": ...}`:

| Status | Code | Extra fields |
|---|---|---|
| 400 | `bad_request`, `bad_ledger_id` | |
| 401, 403 | `unauthorized`, `forbidden` | |
| 404 | `unknown_ledger`, `not_found` | |
| 405, 411 | `method_not_allowed`, `length_required` | |
| 409 | `stale_base` | `latest`: `entries`, `head` |
| 413 | `body_too_large` (8 MiB), `too_many_records` (5000) | |
| 422 | `continuity` | `sequence` of the first bad record, `reason` (`malformed_line`, `sequence_gap`, `hash_mismatch`), `detail` |
| 500, 503 | `internal`, `custodian_unavailable` | |

## Client

`CustodyClient(url, token, cafile=None, timeout=30.0)` in `decision_ledger.custody`.

`commit_file(path, ledger_id, batch=500)` asks for the latest commitment (k, h), then
checks the local file under a shared lock. If the file has fewer than k records, or record
k does not hash to h, it raises `CustodyDivergedError` and sends nothing. Otherwise it
sends records k+1 onwards in batches. It does not verify records before k. If a batch is
refused, earlier batches stay committed. If another client commits the same ledger
meanwhile, it asks again and continues.

`verify_file(path, ledger_id)` recomputes the whole local chain and compares it with the
latest commitment. `ok` is true only if the chain is valid, holds at least k entries, and
its hash at k is the committed one. Otherwise `reason` is:

| Reason | Meaning |
|---|---|
| `chain_broken` | the local chain does not verify; `first_break` says where |
| `behind_commitment` | fewer entries than committed: rollback or truncation |
| `prefix_mismatch` | the chain is valid but its first k entries are not the committed ones |
| `unknown_ledger` | nothing was ever committed under this id |

`uncommitted_entries` is the number of verified local entries after k. These are not
protected.

## Limits

- **Symmetric key.** Whoever holds the key can mint checkpoints and journal records. The
  scheme gives no proof to a third party who does not trust the custodian. There are no
  asymmetric signatures, no KMS integration and no key or token rotation.
- **The custodian's storage and clock are trusted.** Root on its host, or its own user,
  can rewrite everything.
- **The journal's own tail is not protected.** Removing whole lines from the end, or
  restoring an older copy of the state directory, leaves a journal that verifies. The
  custodian then starts with an older commitment and would accept a fork from it. To
  detect this, record `serial` and `mac` from `history` elsewhere. This is not a
  transparency log.
- **The uncommitted suffix is not protected.** Entries after the latest commitment can be
  changed or removed unnoticed. Exposure depends on how often you commit.
- **Continuity is not truth.** A compromised agent holding the producer token can commit
  false but consistent records.
- **Tokens are not scoped to a ledger.** Any producer token holder can commit to any
  ledger id, including claiming a new id first or extending a ledger with junk. The honest
  ledger then diverges, and there is no operation to undo a commit.
- **Ledger ids are chosen by the caller.** Starting over under a new id is not detected.
  The verifier must know which id to expect.
- **One custodian, no replication.** While it is down nothing can be committed or checked.
  There is no rate limit or connection limit.
- **Bursts of clients.** Only five connections can wait to be accepted. If more clients connect at the same
  moment, Linux delays some by a second or more and resets others after they have sent their request. On a
  machine with two CPUs no commit was lost with 8 clients at once, 9 of 160 with 16, and 143 of 320 with 32
  ([bench/governed/](../bench/governed/README.md#bursts-of-clients)); other machines will differ. The client does not
  try again. A commit without an answer may or may not have been accepted; `adl custody status` shows which.
  Commits by a few producers, or one after the other, are not affected.
- **Oversized records.** A record that does not fit in one 8 MiB request cannot be
  committed, and neither can anything after it.
- **fsync** is as strong as the platform makes it. On macOS it does not force the drive's
  own cache to storage.
- **POSIX only** for the custodian (Linux and macOS).
- Two OS users or two containers on one machine are privilege separation, not separate
  administrative domains.
