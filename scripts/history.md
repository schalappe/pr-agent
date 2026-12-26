# Retrospective review corpus

Use a private working directory and umask 077. These are offline operator tools. They do
not contact GitHub, post comments, dispatch CI or run commands from a historical journal.
Use the fork's locked Python environment from its repository root.

## Collect and qualify

1. Run `python -m scripts.history_export /path/to/checkout owner/repo manifest.json` on
   the machine with the old .git/review directory. The exporter reads round metadata,
   original labels and the beginning of the original PR summary. Inspect the private
   manifest before transfer. Never transfer logs, prompts, arbitrary scripts or credentials.
2. On the worker use a disposable, independent bare clone containing the exact commits,
   including the review heads, corrections and merge bases. Supply missing objects via a
   private Git pack. Use a full first-parent tip SHA as TIP. Do not fetch an old branch by
   name and assume it still points at the reviewed commit.
3. Run `python -m scripts.history_origins BARE TIP leads.json --selection selected.json`
   to inspect the last 300 first-parent changes by default. This looks for fixes with tests,
   traces replaced lines to a merged edit, then selects candidates where that file still
   matches the pre-fix version. Up to 12 changed ranges per file are examined. Blame is a
   lead only. Repeat the test against the preceding parent to check for earlier failures.
4. Run each applicable probe with manifest.json and again with selected.json, with distinct
   output filenames. No network, user home or socket is mounted in the disposable test namespace.
   These probes require Linux bubblewrap, prlimit and timeout. Use the existing read-only
   frontend dependencies, backend compiled classes and Gradle module cache. Java uses
   Temurin 25 and JUnit Platform 6.1.3. It compiles the changed unit against that snapshot.
   For multi-file cases, use --reference with a unique branch in the private manifest.
   Supply the usual round fields plus files (production Java paths with the diagnosed path first),
   one Java test in tests, optional backend modules to rebuild in modules, and optionally
   reference_intent for the original contract. Keep commit IDs and diagnoses in the manifest.
   The normal Java probe skips integration and PostgreSQL classes. No server, Gradle task,
   container, application slot or external database is started.

```sh
python -m scripts.history_replay BARE manifest.json bun.jsonl --deps NODE_MODULES --bun BUN_BINARY
python -m scripts.history_java BARE manifest.json java.jsonl --backend BACKEND --cache GRADLE_MODULES
python -m scripts.history_java BARE manifest.json reference.jsonl --backend BACKEND --cache GRADLE_MODULES --reference BRANCH
```

Qualification looks for a named new test, two assertion failures and two passes after replacing
the relevant production source. Compilation errors and unavailable dependencies do not qualify.
A passing focused assertion says nothing about unrelated regressions or the rest of the build.
In particular, reused dependencies can differ from the original build.

## Import

Use the approved, operator-controlled inputs only. The probe outputs are local attestations.
The importer checks identity and test content. They do not have the same provenance as
signed babysitpr receipts. Inspect test names and the original diagnoses before admitting them.
Keep the replay criteria private and separate from reviewer inputs. The criteria JSON maps
the first eight characters of each family digest to groups of alternative literal fragments.
For example, `[["cancel", "discard"], ["resubmit", "same value"]]` requires one match from
each group in one finding. Missing or empty criteria in a reviewed file quarantine the case.
Unreviewed imports without a criteria file use heuristic matching and belong in staging only.

```sh
python -m scripts.history_import BARE manifest.json TIP bun.jsonl java.jsonl reference.jsonl \
  --criteria criteria.json --leads leads.json --origin-proofs recovered.jsonl --root STAGING
```

After validation repeat with the same inputs without --root to use the private worker corpus.
Do not place post-merge proofs among ordinary review proofs. Set parent_reproduced to the
earlier revision if the same test also fails there. Missing evidence of the original review
cannot establish that it missed the issue. Disputes without independent signed dismissal
stay contested. Intermediate snapshots known to fail another check stay out of clean controls.

Entries are keyed by repository, reviews and normalized finding family. Only one pair per
family is sampled. The branch partition is frozen across reimports and kept close to 25%
holdout. Retain the same evidence and partition when comparing configurations. Metadata is
stored in corpus.db, source objects and patches in private bare Git. Back up both together.

## Measure

`python -m scripts.history_bench STAGING results.jsonl --repeat 3` runs up to five queued
reviews. Set BABYSIT_BENCH_BUDGET to an absolute private file containing the available CLI
call count before starting. Never reset a budget on retry. Resume with identical flags and
output file. Use --select with eight-character family prefixes for the reserved subset.
--rules and --summaries are offline experimental inputs. Do not give the proposal generator
holdout data. Keep prompts, scoring rules and protocol versions separate. Measure time
including queueing. Record other blockers on corrected files separately from recurrences
of the target. Inspect the evidence before claiming any false positive or proposing promotion.
Only owner approval can change production instructions.
