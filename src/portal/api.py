import os
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from time import time

import uvicorn
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from collector.progress import read_progress
from collector.repo_config import parse_repo
from core.history import History
from providers.storage import make_store
from rules_miner.rules_store import RepositoryBusy, approve_rules

from . import billing, exports, probes
from .auth import Auth, Input, admin, require
from .jobs import COMMANDS, enqueue, local_runner
from .kubernetes import KubernetesRunner
from .settings import environment, save, settings, storage
from .state import State, audit
from .reports import RunIndex, breakdown, candidate, repository_details, stored_run
from .visibility import check_visibility


class Repository(Input):
    repo: str
    mine: bool = False
    selected: bool = True
    verify: bool = False
    backfill: bool = False


class Run(Input):
    action: str
    repo: str
    confirm_repo: str | None = None


class Approval(Input):
    rules_hash: str


def canonical(repo):
    try:
        if not repo.isascii() or repo.count("/") != 1:
            raise ValueError
        return "/".join(parse_repo(repo))
    except ValueError:
        raise HTTPException(422, "Enter a GitHub repository as owner/name") from None


def configured(db, repo):
    row = db.execute("SELECT * FROM repos WHERE repo=?", (canonical(repo),)).fetchone()
    if not row:
        raise HTTPException(404, "Repository not configured")
    return row


@contextmanager
def configured_history(repos):
    try:
        config = storage()
        yield History(make_store(config), repos), config
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "Check storage settings and permissions") from None


@contextmanager
def history_for(repos):
    with configured_history(repos) as (history, _):
        yield history


def create_app(runner=None):
    state = State()
    index = RunIndex(state)

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            index.close()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    if runner is None:
        mode = os.getenv("PORTAL_RUNNER", "local")
        if mode not in {"local", "kubernetes"}:
            raise ValueError("Unknown PORTAL_RUNNER")
        runner = KubernetesRunner() if mode == "kubernetes" else local_runner
    if hasattr(runner, "reconcile"):
        runner.reconcile(state)
    app.state.auth = auth = Auth(state)

    @app.middleware("http")
    async def origin_check(request: Request, call_next):
        origin = request.headers.get("origin")
        expected = auth.origin or str(request.base_url).rstrip("/")
        if request.method != "GET" and (
            origin and origin != expected or request.headers.get("sec-fetch-site") == "cross-site"
        ):
            return JSONResponse({"detail": "Invalid origin"}, 403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.exception_handler(RequestValidationError)
    def invalid(request, error):
        message = "Invalid request. Check required fields and types."
        if request.url.path in {"/api/login", "/api/bootstrap"}:
            message = "Username must be 1–64 ASCII letters, digits or ._- and password must be 12–256 characters."
        return JSONResponse({"detail": message}, 422)

    auth.register(app)
    billing.register(app)

    @app.get("/healthz")
    def health():
        return {"ok": True}

    def scope():
        with state.connect() as db:
            return [row[0] for row in db.execute("SELECT repo FROM repos ORDER BY repo")]

    @app.get("/api/audit", dependencies=[Depends(admin)])
    def events(limit: int = Query(100, ge=1, le=500)):
        with state.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,))]

    @app.get("/api/repos", dependencies=[Depends(require)])
    def repositories(details: bool = False):
        if details and hasattr(runner, "reconcile"):
            runner.reconcile(state)
        with state.connect() as db:
            rows = [
                dict(repo=row["repo"], mine=bool(row["mine"]), selected=bool(row["selected"]), state=row["state"])
                for row in db.execute("SELECT * FROM repos ORDER BY repo")
            ]
        if details and rows:
            repos = [row["repo"] for row in rows]
            with configured_history(repos) as (history, config):
                with index.open(history, config) as snapshot:
                    latest = snapshot.latest
                repository_details(history, rows, latest)
        return rows

    @app.post("/api/repos")
    def upsert(body: Repository, background: BackgroundTasks, user=Depends(admin)):
        body.repo = canonical(body.repo)
        if body.verify or body.backfill:
            with state.connect() as db:
                config = settings(db)
            if body.backfill and (missing := config["missing"]["backfill"]):
                raise HTTPException(422, "Check " + ", ".join(missing))
            if body.verify:
                check_visibility(body.repo, config["values"])
        with state.connect() as db:
            if body.selected:
                db.execute("UPDATE repos SET selected=0")
            db.execute(
                """INSERT INTO repos(repo,mine,selected,state) VALUES(?,?,?,?)
                ON CONFLICT(repo) DO UPDATE SET mine=excluded.mine,selected=excluded.selected""",
                (body.repo, body.mine, body.selected, "pending_backfill" if body.backfill else "active"),
            )
            audit(
                db,
                user,
                "save repository",
                body.repo,
                f"mine={body.mine}, selected={body.selected}, verified={body.verify}",
            )
        state.publish()
        result = body.model_dump(exclude={"verify", "backfill"})
        if body.backfill:
            try:
                result["run"] = run(Run(repo=body.repo, action="backfill"), background, user)
            except HTTPException as exc:
                raise HTTPException(
                    exc.status_code, f"Repository saved. Backfill failed to start. {exc.detail}"
                ) from None
        return result

    @app.delete("/api/repos/{owner}/{name}")
    def remove(owner: str, name: str, user=Depends(admin)):
        with state.connect() as db:
            repo = configured(db, f"{owner}/{name}")["repo"]
            db.execute("DELETE FROM repos WHERE repo=?", (repo,))
            audit(db, user, "remove repository", repo)
        state.publish()
        return {"repo": repo}

    @app.post("/api/registry/publish")
    def publish(user=Depends(admin)):
        if state.registry == "disabled":
            raise HTTPException(409, "Shared registry disabled")
        with state.connect() as db:
            audit(db, user, "publish registry")
        state.publish()
        if state.registry != "published":
            raise HTTPException(503, "Publication failed. Check storage permissions.")
        return {"registry": state.registry}

    @app.get("/api/settings", dependencies=[Depends(require)])
    def options():
        with state.connect() as db:
            return dict(settings(db), registry=state.registry)

    @app.put("/api/settings")
    def update(body: dict[str, str], user=Depends(admin)):
        with state.connect() as db:
            save(db, body)
            audit(db, user, "update settings", details=", ".join(sorted(body)))
            return dict(settings(db), registry=state.registry)

    @app.get("/api/runs", dependencies=[Depends(require)])
    def runs():
        if hasattr(runner, "reconcile"):
            runner.reconcile(state)
        with state.connect() as db:
            rows = [
                dict(row)
                for row in db.execute("SELECT runs.* FROM runs JOIN repos USING(repo) ORDER BY id DESC LIMIT 100")
            ]

        for row in rows:
            if row["status"] == "running" and row["action"] in ("collect", "backfill"):
                try:
                    with history_for([row["repo"]]) as history:
                        if data := read_progress(history.store, row, int(time())):
                            row["progress"] = data
                except HTTPException:
                    # Keep run status visible when telemetry storage is unavailable.
                    pass
        return rows

    @app.get("/api/runs/{run_id}", dependencies=[Depends(require)])
    def job(run_id: int):
        if hasattr(runner, "reconcile"):
            runner.reconcile(state)
        with state.connect() as db:
            row = db.execute("SELECT runs.* FROM runs JOIN repos USING(repo) WHERE id=?", (str(run_id),)).fetchone()
            if not row:
                raise HTTPException(404, "Run unavailable")
            return dict(row)

    @app.get("/api/stored-runs", dependencies=[Depends(require)])
    def records(limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0, le=2**63 - 1)):
        if not (repos := scope()):
            return []
        with configured_history(repos) as (history, config), index.open(history, config) as snapshot:
            return snapshot.page(limit, offset)

    @app.get("/api/stored-runs/{run_id}", dependencies=[Depends(require)])
    def record(run_id: str):
        if repos := scope():
            with history_for(repos) as history:
                if row := stored_run(history, run_id):
                    return row
        raise HTTPException(404, "Run unavailable")

    @app.post("/api/runs", status_code=202)
    def run(body: Run, background: BackgroundTasks, user=Depends(admin)):
        if body.action not in COMMANDS:
            raise HTTPException(422, "Unknown action")
        with state.connect() as db:
            repo = configured(db, body.repo)
            if body.confirm_repo is not None and body.confirm_repo != repo["repo"]:
                raise HTTPException(422, "Repository confirmation must match")
            if repo["state"] != "active" and body.action != "backfill":
                raise HTTPException(409, "Complete the pending backfill first")
            if body.action.endswith("mine") and not repo["mine"]:
                raise HTTPException(409, "Enable mining for this repository")
            config = settings(db)
        if missing := config["missing"][body.action]:
            raise HTTPException(422, "Check " + ", ".join(missing))
        env = environment(body.action, repo["repo"], config)
        return enqueue(state, background, runner, body.action, repo["repo"], env, user)

    @app.get("/api/rules", dependencies=[Depends(require)])
    def catalog(repo: str | None = None, approved_only: bool = False):
        if repo is not None:
            with state.connect() as db:
                repos = [configured(db, repo)["repo"]]
        else:
            repos = scope()
        if not repos:
            return []
        with history_for(repos) as history:
            return [
                doc for name in repos if (doc := candidate(history, name)) and (not approved_only or doc["approved"])
            ]

    @app.get("/api/repos/{owner}/{name}/rules", dependencies=[Depends(require)])
    def rules(owner: str, name: str):
        with state.connect() as db:
            repo = configured(db, f"{owner}/{name}")["repo"]
        with history_for([repo]) as history:
            return candidate(history, repo)

    @app.post("/api/repos/{owner}/{name}/rules/approve")
    def approve(owner: str, name: str, body: Approval, user=Depends(admin)):
        with state.connect() as db:
            repo = configured(db, f"{owner}/{name}")["repo"]
        with history_for([repo]) as history:
            try:
                approve_rules(history, repo, body.rules_hash)
            except RepositoryBusy:
                raise HTTPException(409, "The repository is busy. Try again when its current job finishes.") from None
            except (ValueError, RuntimeError):
                raise HTTPException(409, "Refresh and review the current candidate") from None
        with state.connect() as db:
            audit(db, user, "approve rules", repo, body.rules_hash)
        return {"approved": True}

    @app.post("/api/probes/{provider}", dependencies=[Depends(admin)])
    def probe(provider: str):
        return probes.check(provider)

    @app.get("/api/repos/{owner}/{name}/rules/export/{target}", dependencies=[Depends(require)])
    def export_rules(owner: str, name: str, target: str, rules_hash: str):
        with state.connect() as db:
            repo = configured(db, f"{owner}/{name}")["repo"]
        with history_for([repo]) as history:
            return exports.download(history, repo, target, rules_hash)

    @app.get("/api/costs", dependencies=[Depends(require)])
    def costs(breakdown_requested: bool = Query(False, alias="breakdown")):
        result = breakdown([])
        if (breakdown_requested or os.getenv("INGESTION_PROVIDER") == "bedrock") and (repos := scope()):
            with configured_history(repos) as (history, config), index.open(history, config) as snapshot:
                result = snapshot.costs.copy()
        result["account_reporting"] = billing.enabled()
        return result if breakdown_requested else {"estimated_usd": result["estimated_usd"]}

    app.mount("/", StaticFiles(directory=Path(__file__).with_name("static"), html=True))
    return app


def main():
    uvicorn.run(
        create_app(),
        host=os.getenv("PORTAL_HOST", "127.0.0.1"),
        port=int(os.getenv("PORTAL_PORT", "8080")),
        workers=1,
        access_log=False,
    )
