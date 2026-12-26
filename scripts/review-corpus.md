# Private review corpus

Run from the fork root with its locked Python environment, the existing service account
and its GitHub read access. Install the two pairs of user units alongside the review hook.

```sh
install -m 600 scripts/review-{corpus,benchmark}.{timer,service} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now review-corpus.timer review-benchmark.timer
.venv/bin/python -m scripts.corpus_bench report
```

The collector reads the existing authenticated journal each minute. It releases the read
transaction before doing network I/O. It verifies signed reviews, fetches immutable commits
to a private bare Git repository, reconstructs the failing tree with only the committed
regression applied and checks the same named assertion, command, working directory, changed
line, corrected tree and final verification. The collector never executes a test or shell
command from evidence. Test results are attestations by enrolled conductors. They cannot
guarantee causality or exclude flaky failures. Archive failures retry after five minutes.
Unpushed or unreachable objects remain unavailable. Keep branches pushed through land.
The server retains source and metadata under ~/.config/babysitpr/corpus. Restrict backups
as for the private repository. There is no automatic expiration or public dashboard.

The dashboard.html and dashboard.json files distinguish:
- uncertain (missing proof), reproduced (waiting on full verified merge), probable (manual),
  confirmed (automated pair), dismissed (signed independent challenge at identical SHA).
- Must Catch and Must Stay Clean replays, plus independently dismissed False Positives.
  One family per repository, domain, cause and trigger per suite. Source control means reduced
  fixtures. Source journal means an archived production-file diff and neutral ticket intent.
  A total revert or binary/oversized patch may lack a replayable side. Matching is a heuristic
  on file, line and diagnosis terms. Check misses manually before drawing conclusions.
- Historical ticket regressions require an origin witness from implement, first-parent diff,
  authenticated prior history and GitHub merge confirmation. File overlap stays under inspection.
- Role attribution preserves dissent and unknown legacy provenance. Only prior proved cases
  whose final proof is missing count as lost. Older unresolved reports are listed separately.
  Live signed review seconds are distinct from offline elapsed times. Neither measures user delivery time.

Every 15 minutes the scheduler checks the UTC 02:00–06:00 window and fork/model/rule changes.
The first daytime install arms the next night. One reserved batch per UTC day, including failures.
A change after the batch waits for the next budget. New builds replay matching previous cases
when available. Metrics compare common inputs, without running old binaries. Sunday runs three
repetitions per arm. A rotating sample limits cost. Default caps are 18 CLI launches on weekdays
and Saturday, 145 on Sunday including the optimizer and retries. Configure BABYSIT_DAILY_CALLS
and BABYSIT_WEEKLY_CALLS in the service environment (zero disables the corresponding batch).
A pass requires idle capacity and normal quota, uses one slot and yields between calls.
In-flight inference cannot be preempted. Parallel manual experiments have different timing.
Disable the timers with systemctl --user disable --now review-{corpus,benchmark}.timer.
Stop an active benchmark separately with systemctl --user stop review-benchmark.service.

Weekly prompt proposals use only training failures. Holdout families never enter the optimizer.
Only complete comparisons with a gain, no losses, correct reserved pairs and at most 20 seconds
additional median latency qualify for consideration. Inspect proposal.json and dashboard.json.
After explicit owner approval only, run:
```sh
.venv/bin/python -m scripts.corpus_bench approve --variant <exact-variant-id>
```
The next review loads approved.txt. Restore its previous version to roll back.

See [retrospective evidence](history.md) for private historical imports, isolated probes and paired measurements.
