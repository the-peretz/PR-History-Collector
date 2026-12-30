# Troubleshooting

| Symptom | First checks |
| --- | --- |
| Portal unavailable | Run `docker compose ps`. Wait for a healthy portal. Use `127.0.0.1` and the configured host port. Recreate the service after changing the environment. |
| Bootstrap secret missing | A successful setup removes the file. Use the existing login and confirm the Compose project and state volume. OIDC-only mode disables setup. Avoid deleting the volume. |
| Missing provider settings | Verify key presence in **Providers** and mounted file permissions for UID 10001. Saved fields override environment defaults. Presence checks cannot validate credentials. |
| Collection empty or denied | Verify App installation access to the selected repository, read permissions and the merge window. Check the portal selection separately from CLI `REPOS`. |
| Log shows `repo_renamed` | The repository was renamed or transferred. Collection still follows it and stores records under the configured name. Check that the App is installed on the new location. Changing the configured name starts a separate history under the new name. |
| Busy or interrupted job | Check **Runs** before starting again. A child may outlive the API. Leave lock files in place. See [local recovery](development/portal-api.md#local-worker-recovery) and [S3 leases](providers.md#output-and-recovery). |
| Ollama unreachable from Compose | Container loopback points to that container. Use a reachable trusted HTTPS endpoint with rates and budget configured, or run the CLI on the model host. |
| Search fails | Check the reader allowlist, model, dimensions and database access. Initialize and populate pgvector first. For managed ingestion use `pr-index --status` before considering a paid retry. |
| No checklist | Confirm the repository is allowed, the current candidate is approved and the runner can reach MCP. Check [event filters and fallback behavior](providers.md#optional-pr-review-advisor). |

## Offline demo output

The [offline demo](../examples/README.md) creates only the final directory in
`--output`. If it exits with either message below, check the path:

- `demo-history already exists. Choose a new output directory.` The demo
  stopped before writing anything. Even an empty directory counts as existing.
  Keep the previous archive and choose an unused name.
- `No such file or directory` with a path like `runs/demo-history` means a
  parent is missing. Create `runs` first, not `runs/demo-history`.

For example, from the repository root, with `runs/second` still unused:

```sh
mkdir -p runs
uv run --frozen python examples/demo.py --output runs/second
```

Look for `Saved runs/second/candidates.json`. Use a different final name for
another run so you can compare the results.

Share only synthetic reproductions and scrubbed errors. Rendered Compose configuration, database URLs and request traces can reveal secrets. See [security reporting](../SECURITY.md).
