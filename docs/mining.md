# Mining run history

Follow the [model configuration and approval instructions](providers.md#mine-and-approve-review-rules)
before mining. Each successful repository prints one JSON line with its candidate
hash, extraction counts, consolidation outcome, token usage and estimated USD cost.

Mining also writes a record for each repository attempt to `_runs/<run-id>.json`
in the history store. Grant the miner write access to this prefix for reporting.
If a report write fails, the miner warns and continues. Check the repository's
`rules/org=<owner>/repo=<name>/state.json` for retry eligibility.

| Run status | Meaning |
| --- | --- |
| `running` | Mining started. A crash or a killed process can leave this record open. |
| `succeeded` | A new candidate is ready for human review. With a `rules` count of zero, nothing reached the minimum support and the earlier candidate is unchanged. |
| `failed` | Mining hit an error or was interrupted. Check the batch counts, consolidation outcome and publication flag. |
| `skipped_locked` | The repository was busy. Run the command again after the lease clears. |
| `spend_halted` | The next model request exceeded the remaining budget and was never sent. |

Each record identifies the repository in `repos` and has `kind` set to `mine`.
The `counts` object includes PR records processed, batches attempted and failed,
consolidation outcome, rule count and whether the candidate was written.
`batches_reused` counts batches answered from
[saved results](providers.md#mine-and-approve-review-rules), which send no
request and add no tokens or cost to this run.
Failed extraction or consolidation stops publication. Fix the problem before
running `rules-miner retry`, which reprocesses saved PRs with a fresh budget
and reuses saved batches.
Completed repositories skipped during retry produce no new run records.

## Trace a candidate to its review evidence

The [offline demo](../examples/README.md) uses four synthetic reviews and
precomputed observations. Run it from the repository root with a fresh
output directory:

```sh
uv run --frozen python examples/demo.py --output my-first-demo
```

The summary includes `Set a timeout on outbound HTTP requests. (#42, #43, #44)`.
In `my-first-demo/candidates.json`, the corresponding candidate is
`other-1`, with `support: 3`, `evidence_prs: [42, 43, 44]` and
`confidence: "low"`.

Open the JSON files named `42.json`, `43.json` and `44.json` under
`my-first-demo/prs/org=sample/repo=shop/year=2026/`. Their reviews are also
in [the bundled synthetic PR records](../examples/data/prs.json):

| PR | Review evidence |
| --- | --- |
| #42 | "set a timeout on the quote request" |
| #43 | "Set an HTTP timeout here too." |
| #44 | "Give the carrier request a timeout so it can't hang indefinitely." |

The matching entries in [observations.json](../examples/data/observations.json)
assign the same rule and category (`other`) to those three PR numbers.
The demo uses these precomputed observations rather than asking a model
to extract the requests.

The [clusterer](../src/rules_miner/clusterer.py) defaults to a minimum support
of three distinct PRs. It groups matching observations by category and
normalized rule text, and counts their PR numbers as a set. Repeating
the timeout observation from #42 three times would still give support of
one, which is below the threshold and produces no candidate. Seeing the
same request on #43 and #44 brings the support to three and produces a
low-confidence candidate. The confidence labels become medium at five
distinct PRs and high at ten; they reflect recurrence, not model accuracy.

The demo does not approve these candidates or post guidance. Review the
underlying evidence before approving anything from a real mining run.

## Interpreting model usage

Input and output token counts include all completed model calls for that
repository, including consolidation. For priced models, `generation_estimate`
uses the configured per-million token rates. The estimate can differ from your
invoice. An uncertain model request leaves the cost null because the provider
might have billed it. Local models without configured pricing also report null
and can return zero token counts when usage is unavailable.

## Optional CloudWatch metrics

Set `MINER_METRICS=true` to enable reporting. Explicit `INGESTION_PROVIDER=bedrock`
also enables it. Local jobs leave both unset by default. Grant
`cloudwatch:PutMetricData` for the `PRCollector` namespace in the configured
AWS region. Each finished attempt sends applicable metrics together.

| Metric | Value |
| --- | --- |
| `MinerSpendUSD` | Positive generation estimate in USD, omitted when unknown or zero |
| `BatchesFailed` | Number of failed extraction batches, including budget stops during extraction |
| `MinerSkippedLocked` | One when another writer holds the lease |
| `MinerSpendHalt` | One when the invocation budget prevents a request |

Use the Sum statistic. Missing samples can indicate no events, interrupted jobs
or delivery failures. Delivery errors log a warning and leave the mining outcome
unchanged. Check run reports for consolidation errors and unknown costs.

The invocation budget covers generation across the selected repositories.
Retry starts a new budget. It can repeat paid calls for consolidation and for
batches that changed or were not saved. The optional Terraform
monthly budget tracks billed AWS costs across the account or the Amazon
Bedrock service, including other workloads. It emails on actual and forecast
thresholds. Billing can lag and alerts cannot stop spending.

## Evaluating without publication

`rules-miner-eval` prints usage for training and judging together and writes
no run, candidate or saved batch. A valid training set with no supported rules reports
zero coverage and skips judging. Missing training records, invalid model
responses and failed calls stop evaluation. Check the number of held-out
asks before interpreting recall. With no asks, the reported zero provides
no evidence of performance.
