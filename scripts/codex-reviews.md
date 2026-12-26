# Codex reviews

Run this fork with Python 3.12+, uv matching pyproject.toml and a signed-in Codex CLI.
Install with `uv sync --frozen --extra github`. For a private local smoke test use
`git diff | PR_AGENT_USE_CODEX=1 .venv/bin/python -m pr_agent.cli --stdin --json-output /tmp/review.json review`.
Without the flag the upstream CLI selects its usual handler. Codex uses the signed-in account,
its quota and remote inference. The child receives a rendered prompt on stdin in an empty
directory with shell disabled and no inherited provider keys or GitHub token. The host can set
PR_AGENT_CODEX_MODEL (default gpt-6.2-sol) and PR_AGENT_CODEX_TIMEOUT (600 seconds per call).
PR-Agent supplies diff processing, token estimates, chunking, review and Markdown rendering.

## Default for babysitpr

New requests use policy 4 on the existing v2 transport. V3 reads the original functional
review-round prompts from scripts/review_round.toml and shares the renderer with the paired
benchmark. The worker pins gpt-6.3-astra and medium effort for all V3 calls. It uses one
review pass per change with up to six serial chunks at 192,000 tokens. A disputed finding
gets two independent deep passes, each required to judge every disputed ID. Either can block.
The client verifies the signed profile, model, effort and required passes. GitHub provides
the PR description and ticket details. Deep mode adds bounded excerpts from the reviewed SHA.
An incremental pass alone never permits promotion. Use scripts.replay_review to exercise the
same V3 worker without publishing. Deploy the worker before updating clients.

## Install the v2 worker

Use one Linux account for the timer and the optional notification service. The authenticated gh account must match the operator
who requests the review, since the worker edits that account's own comment. Grant repository
read access and issue/PR comment write access. No merge or Actions permissions are needed.
Clone the fork into ~/pr-agent. Configure PATH including gh and codex in
~/.config/codex-reviews.env. Keep the environment file private. Use the same signed-in CLI
accounts under the user service.

```bash
umask 077
cfg="$HOME/.config/babysitpr"
mkdir -p "$cfg" "$HOME/.config/systemd/user"
test -f "$cfg/signing.pem" || openssl genpkey -algorithm ED25519 -out "$cfg/signing.pem"
openssl pkey -in "$cfg/signing.pem" -pubout -out "$cfg/public.pem"
```

- Put one `owner/repository operator-login` per line in `$cfg/repos`, one operator per repository.
  Install the same allowlist on the client. Use an authenticated channel to install only public.pem
  at the verification key path specified by the trusted client. Keep the private key on the server.
  Key rotation invalidates old receipts unless the original public key is restored for that history.
- On the skill host run `bun ~/.agents/skills/babysitpr/eval.ts rules > rules.txt` and install the
  resulting trusted checklists in `$cfg/rules.txt` on the worker. Refresh after checklist changes.
  The worker reads REVIEW.md and AGENTS.md at the validated merge base. PR and issue evidence,
  including maintainer comments and rejection reasons, remains untrusted.
- Optional `$cfg/owner_repository.exclude` names exact generated or binary paths, one per line
  without spaces. Check each exception separately. Missing files outside host exclusions and
  recognized generated paths fail the review. A receipt lists every exclusion.
- Install and verify the timer from the fork root.

```bash
install -m 644 scripts/codex-reviews.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now codex-reviews.timer
systemctl --user start codex-reviews.service
systemctl --user status codex-reviews.timer
journalctl --user -u codex-reviews.service -n 20
```

Enable user lingering for unattended use. Stop intake with
`systemctl --user disable --now codex-reviews.timer`. Let any in-flight job finish.
Drain v1 requests before switching. The new service consumes only v2 requests.

## Private notifications

Any enrolled machine can run implementation, verification and the review loop. Keep the
branch journal on the machine driving that branch. The worker host can drive its own loops
over loopback, including when its tailnet interface is down. Other machines reach the same
worker over Tailscale. No public ingress or GitHub webhook configuration is required.

On the worker set the tailnet IPv4 address and install the second user service.

```bash
umask 077
cfg="$HOME/.config/babysitpr"
mkdir -p "$cfg/clients"
tailscale ip -4 > "$cfg/worker.addr"
printf '{"listen":"%s"}\n' "$(cat "$cfg/worker.addr")" > "$cfg/hook.json"
install -m 644 scripts/codex-review-hook.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now codex-review-hook.service
```

Restrict TCP 8765 to trusted tailnet machines. On each implementation host with the skills
installed, run `bun ~/.agents/skills/babysitpr/hook.ts enroll` once, then use `ping` to test.
On the worker this is local. Elsewhere enrollment uses Rex to fetch the worker public key,
address and repository list and install the client's public key. An optional Rex server
name follows enroll. Remove that client's public file in clients/ to revoke notifications.
Never copy the worker signing key or another client's private key.

After posting the request, the client sends a signed timestamp, repository, comment ID and
fingerprint to /review. The listener reloads the request from GitHub and streams heartbeats
until publication. Only the signed GitHub receipt counts as review evidence. If the connection
fails the client polls GitHub and the timer picks up pending requests. Both paths share a
lock per PR and five concurrent review slots. Set BABYSIT_REVIEW_SLOTS (1–16) in the shared
codex-reviews.env file to change the ceiling. Restart the hook when idle. A Codex usage or rate
limit pauses new admissions for two minutes. Capacity then reopens one place per minute.
The original comment stays pending for the timer. Existing reviews keep running. The timer defers busy work without advancing
the repository cursor. Disable both user units to stop intake.

## Independent reviews

A PR lock spans the job. Each analysis acquires a separate shared slot, in order of initial
reviews, corrections, domain passes and final checks. Waiting for an additional pass never
holds a slot. All roles use PR-Agent, the same base rules, ticket snapshot, and revision.
Deep reviews share bounded source anchors selected from paths and related tests by name.
Missing anchors fall back to source planning. Direct callers may require additional investigation.

Legacy policy 3 only: complete prose and UI requests use one generalist. UI runs deep. Application logic adds a
separate domain session. Sensitive paths use two deep passes plus a fresh deep final pass
when neither reports a blocker. The generalist runs at medium effort and the focused passes
at low effort. An incremental result cannot authorize promotion. The signed audit records risk,
roles, opened files, elapsed and queued seconds, finding counts and blockers. The client
requires all expected roles and preserves dissent. Only matching locations, titles and triggers
are automatically coalesced, retaining the greater severity. Distinct triggers remain reviewable.

Run `PYTHONPATH=. .venv/bin/python -m scripts.review_stability results.jsonl --repeat 3` on
the configured host to replay paired reduced cases for date handling, migration and form validation.
This consumes the signed-in Codex quota. It never posts to GitHub. The case inputs contain
only synthetic patches and intent. Inspect the evidence alongside the pattern scores.
These controls measure decisions on the supplied patches, not all defects in the historical PRs.

## GitHub comments

Completed v2 reviews group major and critical findings by file. The file links point
to the reviewed commit. When several files each have a single finding, expand a
file to see the diagnosis and suggested fix. Findings on the same line share a link
and keep separate evidence. Ticket checks and coverage appear below the findings
when available. A review without major or critical findings does not authorize a merge.

The footer identifies the commit, scope, mode and review passes. The signed receipt
still ends the comment. The CLI preview and offline replay retain their original format.

## Protocol and recovery

The timer polls paginated issue comments every 30 seconds when idle, starting one day back on
first use. Each repository has an atomic cursor with a two-minute overlap. A transport failure
retains that cursor. Other repositories continue. Only an exact operator request for an open
same-repository draft with matching head, base and merge base starts a review.

The client posts a SHA-256 fingerprint and base64 JSON. Both requests and receipts are readable
by everyone who can view the PR. Keep private decisions and logs out. One ephemeral Codex process
reviews each chunk. Deep mode adds a planning call and up to six bounded read-only source excerpts
from the head tree per chunk. Incremental review uses the requested previous commit (medium for V3, low for legacy).
Full and challenge reviews use medium effort. A challenge must explicitly judge every dispute.

The CLI exports Markdown and structured JSON privately. The worker checks coverage and findings,
rechecks the draft, signs the compressed receipt, and saves the completed comment under
`$cfg/receipts` before updating the original request in place. A failed PATCH is retried from
disk. Interruptions during inference may cost another model call. Run the client again with
the same PR and round to resume. Use retry once after a failed job, which upgrades an incremental
attempt to full. A completed review can contain blockers. Only the client gate decides readiness.

## Nonpublishing checks

```bash
PYTHONPATH=. .venv/bin/python -m scripts.replay_review owner/repository 42 /tmp/review-42.json --deep
PYTHONPATH=. .venv/bin/python -m scripts.replay_review owner/repository 42 /tmp/delta-42.json --since "$BASELINE"
PYTHONPATH=. .venv/bin/python -m pytest -q tests/unittest/test_review_{worker,hook}.py
```

Replay accepts closed PRs, requires a new output file and never publishes. Protect the outputs
as repository data. The separate `scripts/codex_eval.py` adapter accepts the skill's regression
fixtures on stdin, correcting only illustrative hunk sizes before invoking PR-Agent.

## Portable review sessions

The same private listener hosts POST /journal. It authenticates a registered client, validates
its timestamp and repository and returns a signed response bound to a fresh nonce. The service
keeps the most recent checkpoint per repository and PR in ~/.config/babysitpr/journal.db.
Treat the database like a private checkout. Only enroll trusted machines belonging to the same
operator. All enrolled clients have access to all repositories in this worker's allowlist.
The user service uses umask 0077. No additional GitHub permissions or external database are needed.

A conductor reserves a PR for five minutes and renews it while waiting for review. A competing
claim during that interval fails. A new owner invalidates the old session. A client can resume
after a long local check if no other conductor claimed the PR. Saves use the expected revision,
so a concurrent or stale save cannot replace newer evidence. Release writes one last checkpoint.
Keep the key, client registry, allowlist and database across upgrades. Stop the hook only once
active reviews have finished. The timer still handles published requests during downtime.
Clients need the journal service to coordinate and approve delivery.

Checkpoint requests are limited to 4 MiB. They include review decisions, signed receipts and
verification records, never raw process logs, patches or the private signing key. Keep secrets
out of check commands and decisions. A new checkout must fetch the branch history and use the
same pinned public key. See the babysitpr skill for claim, transfer and recovery.

See [private review corpus](review-corpus.md) for collection, replay budgets and prompt approval.
