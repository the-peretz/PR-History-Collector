# Roadmap

The [changelog](CHANGELOG.md) separates shipped releases from changes in the checkout. These milestones describe targets. A check remains open until someone records the result.

| Milestone | What to verify |
| --- | --- |
| [0.1.2](https://github.com/the-peretz/PR-History-Collector/milestone/1) | Run the weekly dependency and image scans. Verify signed inventories for both image platforms. Use only the keyboard to skip the portal navigation and reach the page content. |
| [0.2.0](https://github.com/the-peretz/PR-History-Collector/milestone/2) | On filesystem and S3 archives, compare indexed PR lookups and counts with a full scan. Page through a fixed run history without gaps or duplicates. Compare cost estimates with the sum for the selected repositories. |
| [0.3.0](https://github.com/the-peretz/PR-History-Collector/milestone/3) | Complete the synthetic walkthrough without credentials. Follow guided GitHub App setup, check model connectivity and track collection to completion. Verify that exports include only approved guidance and reject stale approvals. |
| [1.0.0](https://github.com/the-peretz/PR-History-Collector/milestone/4) | Complete every [live readiness check](docs/deployment.md#readiness-checks-before-10) in isolation. Record outcomes and recovery times for the release candidate. |

## Before 1.0

- Collect a disposable repository through a live GitHub App. Repeat unchanged, merge one PR and confirm exactly one new record. Interrupt and resume a backfill without losing records.
- Mine and retrieve a known fixture with each supported model provider within budget. Confirm the advisor displays approved guidance and excludes an unapproved candidate.
- Verify OIDC reader and administrator permissions and reject an unassigned user. Restart the portal during a cluster job and confirm a single result. Check worker permissions and remove trial resources after testing.
- Upgrade a restored backup, then roll back the image and data together. Compare repository scope, checkpoints, records and approval hashes after each step.

## Before distributing packages and images

- Review bundled dependencies and [notices](docs/development/attribution.md) for each artifact.
- Repeat the [release checks](docs/development/validation.md) on the tagged revision.

Additional forges, cloud platforms and a public plugin SDK are deferred. Share use cases in [Discussions](https://github.com/the-peretz/PR-History-Collector/discussions).
