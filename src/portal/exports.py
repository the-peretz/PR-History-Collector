"""Render verified guidance as downloads. No server-side filesystem writes."""

import re

from fastapi import HTTPException, Response
from rules_miner.rules_store import approved_rules

FILES = {"agents": "AGENTS.md", "claude": "CLAUDE.md", "cursor": "review.mdc"}


def download(history, repo, target, digest):
    if target not in FILES:
        raise HTTPException(404, "Unknown export format")
    doc = approved_rules(history, repo)
    if not doc or doc["rules_hash"] != digest:
        raise HTTPException(409, "Refresh and check the current approval before exporting.")
    lines = []
    if target == "cursor":
        lines.extend(["---", "description: Approved review guidance", "alwaysApply: false", "---", ""])
    lines.extend([f"# Review guidance for {repo}", ""])
    for rule in doc["rules"]:
        text = " ".join(rule["rule"].split())
        # Keep a rule on one list line. Escape Markdown, HTML and file references.
        text = re.sub(r"([\\`*_{}\[\]()<>!|@~])", r"\\\1", text)
        evidence = ", ".join(f"#{n}" for n in rule["evidence_prs"])
        lines.append(f"- {text} (PRs {evidence})")
    return Response(
        "\n".join(lines) + "\n",
        media_type="text/plain",
        headers={"Content-Disposition": f'attachment; filename="{FILES[target]}"'},
    )
