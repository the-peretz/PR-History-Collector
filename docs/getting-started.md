# First collection

## Through the browser

Start with [portal setup](../README.md#run-the-private-portal). After signing in, choose **Try demo** on **Overview**. Read three sample reviews, simulate approval and check the suggested test for the next PR. Exit to discard the exercise. It needs no GitHub or model credentials.

For a real repository, administrators can choose **Set up GitHub App** on **Overview** to follow the setup guide in **Providers**.

1. Install a GitHub App on a single repository you can archive. Use the read permissions listed below and [mount the private key](../deploy/docker/README.md#mount-the-github-app-key).
2. In **Providers**, confirm that the key is present. Save the App ID, installation ID and history window. Leave the model and search providers disabled.
3. Choose **Add repository** and enter the actual owner/name. On **Overview**, select it, choose **Collect** and click **Start run**.
4. Open **Runs** to check the outcome. For a repository with recent merged PRs, list the first few JSON paths privately with the command below. A successful collection can be empty if no merges fall inside the window.

```sh
docker compose exec -T portal sh -c 'find /history/private/prs -name "*.json" | head'
```

On **Runs**, expand an active collection to see progress after the first page. A fresh backfill can estimate time remaining. For older jobs, browse the pages under **Stored runs**.

When you enable [mining](providers.md#mine-and-approve-review-rules), open **Rules** and compare the supporting PRs with the proposed guidance. Confidence and support are clues for review. Verify each rule yourself before approving. [Download approved guidance](development/portal-api.md#interpreting-results) and inspect it before adding it to a repository.

Compose keeps history in a named volume. The following standalone CLI path has its own storage and configuration.

## Collect locally

From the checkout root install the CLI with `uv sync --locked --python 3.12`. The first sync needs network access.

Install the GitHub App on the selected repositories. Give it read access to
metadata, pull requests, contents, issues, checks and commit statuses for the
queries and diffs. The organization permission "Members: read" is optional.
Without it, teams requested for review are left out of the records. Use a trusted POSIX filesystem with file locking and atomic
rename. The collector creates `./data` with mode `0700`. Existing storage
directories must belong to the current user and deny group and other access.
Use a private parent directory and avoid symlinks.

After syncing dependencies, export the settings shown in [.env.example](../.env.example).
The CLI reads the environment directly and does not load `.env` files.
Keep the key outside the checkout. For example, with the App and installation
IDs already exported as `GITHUB_APP_ID` and `GITHUB_INSTALLATION_ID`, run

```sh
export GITHUB_PRIVATE_KEY_PEM="$(cat "$HOME/.config/pr-collector/app.pem")"
export REPOS=example/widgets,example/tools
uv run --offline --frozen pr-collector
```

`uv run --offline --frozen python -m collector` is equivalent. The offline flag
applies to uv. The collector still contacts GitHub. Use `SINCE_MONTHS` to change
the default 36-month window (30 days per month). Raising it later makes the next
run collect the older PRs too. Set `FULL_BACKFILL=true` to include every merged
PR.


Look for records under `./data/prs` and Markdown under `./data/kb`. See [output and recovery](providers.md#output-and-recovery) for file names and retry behavior.
