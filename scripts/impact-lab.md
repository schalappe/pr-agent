# Offline impact calibration

The live reviewer stays on the frozen V1 deployment. This comparison uses PR-Agent's stdin provider,
the configured Codex CLI and its shared admission queue. No PR is created or updated. All samples are
functional changes in archived files. The replay does not run CI, GitHub transport or repository checks.

## Freeze the cases before running a model

Keep the private manifest, proof database and model output outside this repository. For each historically
reproduced family record its full ID, branch, old and fix SHAs, original split, SHA-256 of the UTF-8
cases.data value as proof, prior_exposure=true, partition, label and written reason. Use version 1 and
record the baseline commit. A test failure alone establishes neither severity nor realistic frequency.

- Use catch for material wrong outcomes, silent loss or a core workflow failure with a credible trigger.
- Use ignore for an inconsequential difference or an unrealistic combination without material harm.
- Use uncertain when reachability, causality or business impact cannot be established. Skip both versions.
- Score every included correction as a clean control. Count unrelated blockers separately from a recurrence.

Historical train stays development. Historical holdout stays audit. Neither is blind. Do not select or
change a prompt using audit results. Freeze a separate prior.json with arrays of known family IDs, target
identifiers and commits. For future validation, call prospective(db, prior) on a read-only corpus connection.
It excludes previously measured families, their PRs and reused revisions. Review each new candidate's
impact before inclusion. Leave labels and expected diagnoses out of the model input.

## Run

Use the installed environment from an isolated checkout with the same model for all profiles.
Create a new private campaign directory and a finite shared call counter once. Never reset on resume.

```sh
umask 077
export PYTHONPATH=$PWD
export BABYSIT_BENCH_BUDGET="$CAMPAIGN/calls"
test -e "$BABYSIT_BENCH_BUDGET" || printf '100\n' > "$BABYSIT_BENCH_BUDGET"
"$PYTHON" -m scripts.impact_lab "$MANIFEST" "$CAMPAIGN/minimal.jsonl" minimal
```

Use a dedicated filename per profile, partition, load and code revision. Resume using the same command.
An invalid response, missing file, unavailable quota or interrupted run cannot count as a clean review.
Check the expected number of observations before computing metrics. Never pool partial runs.

- v1 replays the prior independent roles and pinned contract excerpts with the same functional scope.
- minimal uses one generic review of a diff without specialized guidance, examples or answers.
- trace adds one sentence about following a routine operation. context restores V1 excerpts only.
- Each development variant runs on the same inputs in the same order. Keep the simpler one on a tie.
- For a frozen variant, use --partition all --repeat 3 for repeatability. For load only, use the same
  --limit 10 at widths 1, 3, 5 and 10. Groups are synchronized bursts. Incomplete final groups are smaller.
  Queue time for V1 is maximum wait across passes. Time from submission to validated result includes queueing.

The metrics function computes candidate hits, paired success, latency and control blocks. Inspect the
actual trigger and effect for every candidate hit. Matching words can describe a different incident.
Measure consistency separately from correctness. A miss on all three runs is consistent but unsuccessful.
Treat corrected-side blockers as review cost until adjudicated. Do not assume all are false positives.

## Release criteria

Preliminary targets are median 30 s, p95 90 s, queue median 5 s, and healthy operation under five
concurrent submissions. Test a burst of ten for recovery. Require all critical incidents, at least 90%
of material incidents, at least 90% repeatable correct results, and at most 10% adjudicated false blocks.
Track low-impact findings separately. Reject any loss on a critical case. No profile in this tool can
promote itself. Require fresh independent cases before any deployment decision.

During calibration BABYSIT_WEEKLY_CALLS=0 suspends the weekly optimizer. The daily measurements and
collector remain enabled. The temporary per-user systemd override loads impact-lab.env. To restore the
previous weekly policy, remove only 80-impact-lab.conf under review-benchmark.service.d and run
`systemctl --user daemon-reload` after closing calibration.

### Scope sensitivity

A sliced diff can omit updated callers. For a separate diagnostic add `--production` with the minimal profile.
Include both sides only when each has up to eight changed source files totaling at most 96,000 diff bytes.
Use the exporter's production-source extensions and test exclusions. This covers the selected source changes,
not the complete PR with configuration, resources and tests. Do not mix the results with sliced replays.

## Whole-change candidate

Run in the offline checkout with the same environment as above. The live service retains its own
agreement rules. This candidate never posts, changes a draft, approves or merges.

```sh
python -m scripts.pr_candidate /path/to/checkout origin/develop HEAD --summary "PR description"
python -m scripts.whole_bench "$MANIFEST" "$INTENT" "$OUT/historical.jsonl" --width 5
python -m scripts.pr_trials "$OUT" --load "$MANIFEST" "$INTENT" --pin "$CRITICAL_FAMILY" --widths 3 5 10
python -m scripts.pr_trials "$OUT" --fresh "$SNAPSHOTS" "$PRIOR"
```

Set BABYSIT_BENCH_BUDGET to an absolute counter file for a campaign. The worker shares the existing
queue and charges each actual Codex invocation including retries and chunks. One review uses one
admission slot, with chunks processed sequentially. PR-Agent splits the diff at a 192,000 token
budget and allows up to six chunks. Treat a failed pass, invalid evidence or missing path as an
incomplete review. Investigate it separately before resuming the exact same experiment. A resume
fills missing results and has different arrival patterns, so restart load trials from empty files.

The candidate uses the merge base and immutable head, including changed tests, resources and callers.
Generated lock files, openapi.json, binaries and metadata-only changes are listed separately. Deleted
patches and a changed-path inventory accompany the diff as context. There must be a reviewable new side.
No unchanged source, ticket-specific hints, answers, reviewer feedback or local working files are added.
Use only the original description, truncated to 2,400 characters. INTENT maps old SHAs to that description
for both sides of each pair. A missing description stays empty. Multiple diagnoses at the same revision
share one review, while matching and manual adjudication remain per diagnosis. Do not equate path
coverage with understanding, or a keyword match with the historical trigger.

The first functional pass is normally enough. A critical finding or explicit --dispute triggers a fresh
pass with the same input and no access to the first findings. Both passes may use the same model.
The evidence list removes exact duplicates. Each pass records its indices. Disagreement keeps the
finding for adjudication. An explicit dispute always requires a human decision, even on two empty reports.
The JSON blocked field is the outcome. Process success alone only indicates completion.

For an unlabelled trial, build SNAPSHOTS as a private JSON array of records from a trusted checkout.
For each target use the original PR summary or the opening commits, never subsequent review feedback.

```python
from scripts.pr_candidate import checkout

case, scope = checkout(repo_path, base_ref, head_ref, summary)
entries.append(dict(target=target, case=case, scope=scope))
```

Use the canonical owner/repo#number as target. Reject previously seen targets and commits before
sending anything. Store the frozen prior separately and record the newly exposed heads and targets
in the next prior. Each unlabelled revision runs three times. Compare decisions, latency and the actual
diagnoses separately. These observations cannot establish recall. Keep private patches outside Git and
remove transient snapshots after the campaign.

Load trials use a fixed cohort of ten distinct revisions, including both sides of every pinned family,
then the shortest remaining changes by reviewable diff bytes. Width three ends with a smaller batch.
Width ten measures a burst against the existing worker limit. Use a separate output directory per trial.

## V3 · review-round in PR-Agent

V1 denotes the historical panel. V2 denotes the simple whole-change candidate.
The earlier measurements file named mesures-v3.csv used the experiment number. It contains
the V2 architecture. The new V3 is explicitly selected with --profile v3. No service is switched.

The frozen functional prompts in review_round.toml come from skills/review-round/gate.ts in the
original review skill before the introduction of babysitpr. They preserve reviewTask, the incremental RE_REVIEW_TASK, the review goal, the production
severity rules, comparison with the removed lines, the realistic trigger and introduction proof,
pattern grouping and the ten Power of Ten verification bullets. They use PR-Agent's supplied diff
instead of requesting tool reads. The YAML adapter maps the old why field to issue_content and
retains only critical and major findings. The benchmark excludes the security checklist, external
language manuals, repository-specific guides, unverified checks and extra ticket retrieval.
The archived description, changed paths and deleted patches match V2. PR-Agent owns chunking.
There is one reviewer per chunk. Only an explicit dispute requests a second opinion in V3.

Run from the lab checkout with the private absolute budget file and model environment set.
Use the same installed Codex CLI, medium effort, and no publication. A successful process
may still report blocked=true.

```sh
python -m scripts.pr_candidate /path/to/checkout origin/develop HEAD --profile v3 --summary "PR description"
python -m scripts.pr_candidate /path/to/checkout "$PREVIOUS" HEAD --profile v3 --incremental --judged "$REJECTIONS"
python -m scripts.round_bench "$MANIFEST" "$INTENT" "$OUT" --pin "$CRITICAL_FAMILY" --branches "$SNAPSHOTS" "$OLD_PRIOR"
python -m scripts.round_bench "$MANIFEST" "$INTENT" "$OUT" --slices-only
```

For --incremental the first ref must be the previously reviewed ancestor. Supply any rejected
findings and their reasons in the optional --judged text file. Do not mix these measurements
with initial review times. The benchmark evaluates both versions of a corrected PR from the
original base, then repeats just the initial material cases twice. This avoids revealing which
files proved the regression. Repeated branch snapshots from an earlier experiment are paired
controls, never fresh labels. Use the original prior for that replay only.

The separate --slices-only comparison matches the development excerpts and their ordering.
Each fixture uses a slice identifier in scope.base because two excerpts may share a head.
Compare V1 against this subset only. The historical panel had extra source context and role
routing, so differences include those costs. Report recall only after comparing real triggers
and consequences. A blocked correction can have an unrelated finding. Never promote on timing alone.
