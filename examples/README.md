# Replay four code reviews offline

Run this from the repository root on macOS or Linux with [uv](https://docs.astral.sh/uv/).
The first run may download Python and locked dependencies. Once installed, add
`--offline` after `uv run` to keep uv offline too. The demo itself needs no
credentials, network, model or running services.

```sh
uv run --frozen python examples/demo.py --output demo-history
```

Choose a new directory under an existing parent. The command refuses to reuse
an existing path. For a repeat run or a missing parent directory, see
[Offline demo output](../docs/troubleshooting.md#offline-demo-output).

Expected output:

```text
sample/shop · 4 pull requests · 2 candidates · none approved
  Set a timeout on outbound HTTP requests. (#42, #43, #44)
  Add a regression test for each bug fix. (#41, #42, #43)
Saved demo-history/candidates.json
```

Compare [the synthetic reviews](data/prs.json) with [their precomputed observations](data/observations.json).
The script writes the PRs to a local archive and checks each observation against
the stored PR numbers using `History`. The real `cluster_rules` function groups
matching requests supported by at least three distinct PRs. Inspect `evidence_prs`
in `demo-history/candidates.json` and read the corresponding reviews under
`demo-history/prs/org=sample/repo=shop/year=2026/`. This exercise skips model extraction
and never approves a rule or posts a comment.
For a worked example of why three distinct PRs matter, see
[Trace a candidate to its review evidence](../docs/mining.md#trace-a-candidate-to-its-review-evidence).

Remove the generated files when finished.

```sh
rm -r demo-history
```

For real repositories, follow [First collection](../docs/getting-started.md).
