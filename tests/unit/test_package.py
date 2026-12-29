from importlib.metadata import distribution


def test_collector_entry_point():
    dist = distribution("pr-collector")
    assert dist.version == "0.1.2"
    entries = {e.name: e.value for e in dist.entry_points if e.group == "console_scripts"}
    assert entries == {
        "portal-api": "portal.api:main",
        "portal-web": "portal.api:main",
        "review-advisor": "review_advisor.advisor:main",
        "mcp-server": "mcp_server.server:main",
        "pr-index": "knowledge_base.__main__:main",
        "rules-miner": "rules_miner.__main__:main",
        "rules-miner-eval": "rules_miner.holdout:main",
        "pr-collector": "collector.__main__:main",
    }


def test_project_metadata():
    metadata = distribution("pr-collector").metadata
    assert metadata["Summary"]
    assert metadata["Description-Content-Type"] == "text/markdown"
    assert metadata["License-Expression"] == "Apache-2.0"
    assert "LICENSE" in metadata.get_all("License-File")
    urls = dict(item.split(", ", 1) for item in metadata.get_all("Project-URL", []))
    assert urls["Homepage"] == "https://the-peretz.github.io/PR-History-Collector/"
    assert urls["Repository"] == "https://github.com/the-peretz/PR-History-Collector"
