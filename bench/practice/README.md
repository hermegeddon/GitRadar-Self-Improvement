# Practice set

Twenty ideas and, for each, the repos that already do it — found by the builder with
GitHub's own best-match search, not taken from any exam. `found_by` and `phrases`
record the queries a person could have typed, so every expected repo can be traced
back to a search.

- `ideas.json` — written by `bench/practice_find.py`.
- `results.json` — the last measurement, written by `bench/practice_run.py`.

Run it against your own settings (the file names a data and index location, so it
is deliberately not in here):

```
python3 bench/practice_run.py --settings ~/.config/gitradar/settings.json
```

`--inject-queries` stands the practice file's own short phrases in for the local
model's, which is how finding can be measured while the model is down. Without it
the run uses whatever the phrase lane does, and says so in each answer.

These twenty ideas were chosen by the people who built the idea check, so they show
whether the pipeline finds repos that exist on your own setup; they are a quick
health check, not a score.

Use `--suite PATH` to select a practice file and `--split all|dev|held_out|control`
to choose a partition. `splits.json` keeps related answers together.
For paired measurements select a complete practice split and append all eight controls.
Give each run its own file, for example:

    python3 bench/practice_run.py --settings settings.json --split dev --include-controls --out before.json

Repeat for the candidate using `--out after.json`, then compare:

    python3 bench/eval_gate.py --baseline before.json --candidate after.json --min-net-wins 1 --max-seconds 60

Wins and MRR@20 use the best expected rank for each practice idea. The gate
checks control regressions separately. Use `--min-mrr-delta FLOAT` for an
additional lower bound on the change in MRR.

Run `python3 bench/eval_gate.py --json` for the offline gate. The eight famous-repo
controls in `canaries.json` replay synthetic multi-query search lists through the
index's production `vote_order`, checking the expected answers in its top twenty.

### Sanity canary interface

The gate calls `run_sanity_check(target=..., outcomes=..., signals=..., now=...)`
offline. The target is a canonical subject key. Outcomes is an in-memory outcomes
document, signals maps repository keys to partial signal rows, and now is an ISO
UTC datetime string ending in `Z`. The returned report exposes top-level strict
booleans `eligible_positive` and `stale_recheck_suggested`, and a
`repo_or_child_matches` list of objects shaped like `{"finding": "owner/repo"}`.
An expected empty bucket requires an empty list. Once Phase 2 provides the
implementation, run the gate with `--require-executed` to reject schema-only verification.
