"""Standalone browser smoke test. Requires Chrome and Playwright."""

import os
import json
import secrets
import socket
import tempfile
import threading

from pathlib import Path
import uvicorn
from portal.api import create_app
from playwright.sync_api import sync_playwright

with tempfile.TemporaryDirectory() as tmp, socket.socket() as sock:
    for key in list(os.environ):
        if key.startswith(
            ("PORTAL_", "GITHUB_", "AI_", "OIDC_", "STORAGE_", "S3_", "KB_", "AWS_", "GATEWAY_", "INGESTION_")
        ):
            del os.environ[key]
    os.environ.update(PORTAL_STATE_DIR=tmp, DATA_DIR=tmp + "/data")
    archives = Path(tmp, "data", "_runs")
    archives.mkdir(parents=True, mode=0o700)
    archives.parent.chmod(0o700)
    for n in range(101):
        (archives / f"example-{n:03}.json").write_text(json.dumps({"repos": ["example/widgets"], "kind": "index"}))
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    app = create_app(lambda *args: True)
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]})
    thread.start()
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", args=["--disable-gpu", "--renderer-process-limit=1"])
            try:
                page = browser.new_page(viewport={"width": 1360, "height": 900})
                errors = []
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.set_default_timeout(10000)
                page.goto("http://127.0.0.1:" + str(sock.getsockname()[1]))
                for k, v in dict(
                    username="sample",
                    password=secrets.token_urlsafe(),
                    secret=Path(tmp, "bootstrap.secret").read_text().strip(),
                ).items():
                    page.fill("[name=" + k + "]", v)
                page.click("#auth button")
                page.wait_for_selector("#overview")
                page.goto(page.url + "#repositories")
                page.reload()
                page.wait_for_selector("#repositories")
                page.keyboard.press("Tab")
                assert page.locator("#skip:focus").count() == 1
                page.keyboard.press("Enter")
                assert page.locator("#title:focus").count() == 1
                assert page.url.endswith("#repositories")
                assert page.locator("nav [aria-current]").get_attribute("href") == "#repositories"
                page.keyboard.press("Tab")
                assert page.locator("#reload:focus").count() == 1
                page.click('nav a[href="#overview"]')
                page.wait_for_selector("#overview")
                requests = []
                page.on("request", lambda request: requests.append(request.url))
                page.set_viewport_size({"width": 375, "height": 800})
                page.click("#tryDemo")
                page.click("#simulate")
                page.check("#checklist input")
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                page.click("#exitDemo")
                page.click("#tryDemo")
                assert page.locator("#checklist").is_hidden()
                page.keyboard.press("Escape")
                assert not requests and page.evaluate("localStorage.length") == 0
                assert page.inner_text("#count") == "0"
                page.set_viewport_size({"width": 1360, "height": 900})
                page.click("#add")
                page.fill("[name=repo]", "example/widgets")
                page.press("[name=repo]", "Enter")
                page.wait_for_selector("dialog", state="hidden")
                for key in ["repositories", "runs", "rules", "costs", "audit", "providers", "help", "overview"]:
                    page.click('nav a[href="#' + key + '"]')
                    page.wait_for_selector("#" + key, state="visible")
                    if key == "providers":
                        page.click("#setup summary")
                        assert "GITHUB_PRIVATE_KEY_PEM" in page.inner_text("#ready")
                        page.click("#enterIds")
                        assert page.locator("[name=GITHUB_APP_ID]:focus").count() == 1
                        page.click("#verifyRepo")
                        assert page.is_checked("[name=verify]")
                        page.click("#cancel")
                        for provider, missing in (("gateway", "GATEWAY_BASE_URL"), ("bedrock", "AWS_REGION")):
                            page.click(f'[data-probe="{provider}"]')
                            page.locator(f"#{provider}Result").get_by_text(missing).wait_for()
                    if key == "rules":
                        rule = dict(
                            id="test",
                            rule="<img src=x>",
                            category="tests",
                            confidence="low",
                            evidence_prs=[1, 2, 3],
                            support=3,
                        )
                        doc = dict(
                            repo="example/widgets",
                            approved=True,
                            generated_at="today",
                            rules_hash="a" * 64,
                            rules=[rule, dict(rule, id="test2")],
                        )
                        page.route("**/api/rules?*", lambda route: route.fulfill(json=[doc]))
                        page.click("#approved")
                        page.locator("#quality").get_by_text("3 distinct evidence PRs").wait_for()
                        assert "Low 2" in page.inner_text("#quality")
                        assert "6 total support" in page.inner_text("#quality")
                        assert not page.locator("#candidate img").count()
                        for target in ("agents", "claude", "cursor"):
                            href = "/api/repos/example/widgets/rules/export/" + target + "?rules_hash=" + "a" * 64
                            assert page.locator(f'#candidate a[href="{href}"]').count() == 1
                        doc["approved"] = False
                        page.click("#approved")
                        page.get_by_role("button", name="Approve rules").wait_for()
                        assert not page.locator("#candidate a").count()
                    if key == "runs":
                        page.get_by_role("button", name="Older runs").click(timeout=3000)
                        page.locator("#records details").first.wait_for()
                        assert page.locator("#records details").count() == 1
                        page.get_by_role("button", name="Newer runs").click()
                        page.locator("#records details").nth(99).wait_for()
                    if key == "audit":
                        page.locator("#events").get_by_text("save repository", exact=False).first.wait_for()
                    if key == "costs":
                        page.locator("#expenses strong").first.wait_for()
                    if key == "repositories":
                        for label in ("0 PRs · Rules ", "Collection · No runs", "Mining · No runs"):
                            page.locator("#list").get_by_text(label).first.wait_for()
                    if key == "help":
                        page.wait_for_selector("#help-architecture")
                        page.set_viewport_size({"width": 375, "height": 800})
                        for topic in ("mining", "mcp", "recovery", "health"):
                            page.click('#chapters a[href="#help-' + topic + '"]')
                            page.wait_for_selector("#help-" + topic)
                            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                        page.go_back()
                        page.wait_for_selector("#help-recovery")
                        page.set_viewport_size({"width": 1360, "height": 900})
                    print(key, "ok")
                assert not errors, errors
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(6)
        assert not thread.is_alive()
