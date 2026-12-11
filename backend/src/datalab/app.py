"""Builds the DataLab web app: API, agent tools, and (later) the web UI."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
import threading
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel

from datalab import __version__, datalock, db, updates
from datalab.api.access import RequireOwner, owner_rules
from datalab.api.code import build_code_router
from datalab.api.conversations import build_conversations_router
from datalab.api.docker import build_docker_router
from datalab.api.exports import build_exports_router
from datalab.api.files import Previews, build_files_router, build_preview_router
from datalab.api.github import GitHubServices, build_github_router
from datalab.api.inputs import build_inputs_router
from datalab.api.knowledge import KnowledgeServices, build_knowledge_router
from datalab.api.pipelines import PipelineServices, build_pipelines_router
from datalab.api.processed import build_processed_router
from datalab.api.provenance import ProvenanceServices, build_provenance_router
from datalab.api.safety import build_safety_router
from datalab.api.settings import SettingsServices, build_settings_router
from datalab.api.sql import SqlServices, build_sql_router
from datalab.api.support import SupportServices, build_support_router
from datalab.api.textguard import RefuseNonText
from datalab.api.workflows import WorkflowServices, build_workflows_router
from datalab.auth.github_web import GitHubWebSignIn, PerPersonGitHub
from datalab.auth.routes import mount_github_sign_in
from datalab.auth.sessions import WebSessions
from datalab.auth.tokens import token_key
from datalab.auth.users import User, Users
from datalab.config import Settings
from datalab.credentials import (
    SERVER_GITHUB_CLIENT_SECRET,
    SERVER_TOKEN_KEY,
    model_api_key,
    oracle_password,
    server_secret,
)
from datalab.data.access_log import AccessLog
from datalab.data.agent_tools import AgentTokenMiddleware, build_agent_tools
from datalab.data.autocatalog import CatalogAutoBuild, CatalogState
from datalab.data.catalog import Catalog
from datalab.data.catalog_gaps import CatalogGapFill
from datalab.data.catalog_source import CatalogSource, Origin
from datalab.data.oracle import ExtractResult, OracleDatabase, QueryFailed
from datalab.data.service import Database, DataService
from datalab.data.sql_drafts import SqlDrafts
from datalab.dropbox.service import ProcessedData
from datalab.exports import DestinationStore
from datalab.knowledge.suggestions import KbSuggestions
from datalab.practice_db import PracticeDatabaseKeeper
from datalab.relay import build_relay_router
from datalab.relay.policy import model_allowed
from datalab.releases import HourlyCheck, UpdateChecker
from datalab.repos.github import GitHubAuth
from datalab.repos.sign_in_sync import RepoSyncOnSignIn
from datalab.safety import SafetyCheck
from datalab.safety.canary import Canaries
from datalab.sessions import helper
from datalab.sessions.approvals import Approvals
from datalab.sessions.compute import engine_for, high_compute
from datalab.sessions.containers import remove_all_session_containers
from datalab.sessions.helper import ResearchHelper
from datalab.sessions.inputs import AttachmentStore
from datalab.sessions.manager import SessionManager
from datalab.sessions.plans import PlanDesk, PlanStore
from datalab.sessions.store import ConversationStore
from datalab.sessions.titles import TitleWriter
from datalab.sessions.tokens import SessionTokens
from datalab.update_gate import UpdateGate, UpdateGateMiddleware
from datalab.updater import Updater, busy_reason
from datalab.web import (
    ApiProtection,
    BrowserSession,
    CookieRules,
    SessionActivityOut,
    SignInGate,
    add_session_routes,
    mount_web_ui,
)
from datalab.windows_vm import DockerDoctor

log = logging.getLogger(__name__)

VERSION = __version__

# Hosts the agent-tools endpoint answers to: the local browser, and the
# gateway container reaching the host.
_MCP_HOSTS = ["127.0.0.1:*", "localhost:*", "host.docker.internal:*"]


@dataclass
class Services:
    settings: Settings
    data: DataService
    catalog: Catalog
    tokens: SessionTokens
    access_log: AccessLog
    conversations: ConversationStore
    sessions: SessionManager


def create_app(
    settings: Settings,
    *,
    database: Database | None = None,
    catalog: Catalog | None = None,
    model_client: httpx.AsyncClient | None = None,
    model_key: Callable[[], str] = model_api_key,
    manage_containers: bool = True,
    browser: BrowserSession | None = None,
    protect_api: bool = True,
    web_dist: Path | None = None,
    recovery: updates.Recovery | None = None,
    practice_database: PracticeDatabaseKeeper | None = None,
    docker_doctor: DockerDoctor | None = None,
) -> FastAPI:
    require_data_folder_lock(settings)
    connection = db.connect(settings.database_file)
    access_log = AccessLog(connection, settings.data_dir / "logs" / "audit.jsonl")
    loads_catalog = catalog is None
    # Read from where it comes from (catalog_source.py): the settings' folder,
    # the knowledge base's clone, or DataLab's own; again after each sync.
    catalog_source: CatalogSource | None = None
    if catalog is None:
        catalog = Catalog([])
        catalog_source = CatalogSource(settings, catalog)
        catalog_source.load()
    allowed = settings.oracle.allowed_schemas if settings.oracle else frozenset()
    # Connects on first use (and again after a new password is saved).
    lazy: _LazyOracle | None = None
    if database is None:
        database = lazy = _LazyOracle(settings)
    # Practice DataLab's own catalog is built the first time it reaches the database.
    catalog_build = (
        catalog_auto_build(
            settings, catalog, lazy.build_catalog, on_built=access_log.record_catalog_build
        )
        if lazy is not None and loads_catalog
        else None
    )
    # The real DataLab: what the database has that the knowledge base's
    # catalog doesn't yet, read once a day (catalog_gaps.py).
    gap_fill = (
        CatalogGapFill(catalog_source, lazy.build_catalog)
        if lazy is not None and catalog_source is not None and catalog_source.fills_from_database
        else None
    )
    data = DataService(
        database,
        access_log,
        settings.limits,
        allowed,
        catalog,
        catalog_build=catalog_build,
        catalog_source=catalog_source,
    )
    if practice_database is not None:
        # Practice only (cli._serve): once its database is up, connect again
        # and build the catalog if it hasn't been.
        if settings.profile != "practice":
            raise ValueError("Only the practice DataLab looks after a synthetic database.")
        practice_database.on_ready = lambda: _practice_database_ready(lazy, catalog_build)
    tokens = SessionTokens()
    conversations = ConversationStore(connection)
    attachments = AttachmentStore(connection)
    approvals = Approvals()
    # On the lab's server everyone shares its memory: fewer conversations
    # working at once, stopped sooner when idle ([server]).
    server_limits = (
        {
            "max_running": settings.server.max_running,
            "idle_seconds": settings.server.idle_minutes * 60,
        }
        if settings.server
        else {}
    )
    sessions = SessionManager(
        settings,
        conversations,
        tokens,
        attachments=attachments,
        approvals=approvals,
        **server_limits,
    )
    services = Services(settings, data, catalog, tokens, access_log, conversations, sessions)

    research_helper = ResearchHelper(settings, tokens, approvals, conversations.append)
    research_helper.turn_running = sessions.turn_running
    sessions.helper = research_helper
    plans = PlanStore(connection)
    sessions.plans = plans
    plan_desk = PlanDesk(approvals, plans, conversations.append)
    plan_desk.turn_running = sessions.turn_running
    plan_desk.current_turn = sessions.current_turn
    plan_desk.queries_so_far = access_log.for_session
    # The SQL Playground chat's proposed queries (propose_sql), checked as the editor checks.
    sql_drafts = SqlDrafts(
        conversations,
        catalog,
        lambda: settings.oracle.allowed_schemas if settings.oracle else frozenset(),
        access_log,
    )
    sql_drafts.turn_running = sessions.turn_running
    # Suggested Knowledge updates (suggest_kb_update): recorded in the
    # conversation, never written to the knowledge base.
    kb_suggestions = KbSuggestions(conversations, access_log)
    kb_suggestions.turn_running = sessions.turn_running
    # The lab's processed data (its Dropbox folder; practice's synthetic one).
    processed = ProcessedData(settings, connection, access_log)
    sessions.processed = processed
    # One GitHub sign-in for both lab repos: only one object may refresh its
    # tokens, since each refresh replaces the refresh token. On the lab's
    # server, each person's own, from their sign-in to DataLab: the services
    # hold a stand-in that acts as whoever the request is for (auth/).
    users = Users(connection) if settings.server is not None else None
    if users is not None:
        users.ensure_local()
    github_web = _github_sign_in(settings, connection, users) if users is not None else None
    github: GitHubAuth | None = None
    if settings.repos.client_id:
        github = (
            PerPersonGitHub(github_web, settings.repos.client_id)
            if settings.server is not None
            else GitHubAuth(settings.repos.client_id)
        )
    # Built here, before the agent tools, whose check_workflow uses the
    # workflows' check (they're included below, in their place).
    pipelines = build_pipelines_router(
        PipelineServices(settings, connection, conversations, sessions, auth=github)
    )
    workflows_router = build_workflows_router(
        WorkflowServices(
            settings,
            connection,
            data,
            access_log,
            catalog=catalog,
            # New workflow files are shared with the pipelines repo's Save & share.
            pipelines=pipelines.pipelines,  # type: ignore[attr-defined]
        )
    )
    agent_tools = build_agent_tools(
        data,
        catalog,
        tokens,
        research_helper,
        plan_desk,
        check_workflow_text=workflows_router.runner.check_text,  # type: ignore[attr-defined]
        drafts=sql_drafts,
        suggestions=kb_suggestions,
        processed=processed,
    )
    agent_tools_app = agent_tools.streamable_http_app(
        streamable_http_path="/mcp",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=_MCP_HOSTS
        ),
    )

    # Long read timeout: model responses stream for as long as a turn runs.
    model_http = model_client or httpx.AsyncClient(
        timeout=httpx.Timeout(connect=15, read=900, write=60, pool=15)
    )

    titles = TitleWriter(model_http, settings.model_base_url, model_key, settings.allowed_models)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if manage_containers:
            # Containers from a previous run that didn't shut down cleanly.
            await remove_all_session_containers(settings.profile, settings.data_dir)
            if high_compute(settings) is not None:
                # And on the high-compute machine (its tunnel may be down: then later).
                with contextlib.suppress(Exception):
                    await remove_all_session_containers(
                        settings.profile, settings.data_dir, engine_for(settings, "high")
                    )
            await helper.remove_leftovers(settings)
        # Turns the last run stopped in the middle of, if it didn't close cleanly.
        sessions.end_cut_off_turns()
        # And the queries it was running, for chat, the Playground and workflows,
        # and the processed-data files it was fetching.
        access_log.end_cut_off_queries()
        access_log.end_cut_off_loads()
        # DataLab's own catalog, if it has none yet. In the background: the
        # database may not be up yet (then it's tried again at the first query).
        # Practice builds it once its database is up (practice_database.on_ready).
        building = (
            asyncio.create_task(asyncio.to_thread(catalog_build.ensure))
            if catalog_build is not None and practice_database is None
            else None
        )
        if practice_database is not None:
            # In the background: pages open while it starts, and say so.
            practice_database.start()
        if gap_fill is not None:
            gap_fill.start()
        reaper = asyncio.create_task(sessions.reap_idle_forever())
        # Support reports still waiting to reach the lab's repository: tried once.
        retrying = asyncio.create_task(asyncio.to_thread(support_router.retry_pending))  # type: ignore[attr-defined]
        async with agent_tools.session_manager.run():
            yield
        reaper.cancel()
        retrying.cancel()
        if gap_fill is not None:
            gap_fill.stop()
        if building is not None:
            building.cancel()
        await sessions.close_all()
        await titles.aclose()  # before the model client and database close
        await model_http.aclose()
        connection.close()

    # Every route's ids are checked against who owns them (api/access.py).
    app = FastAPI(
        title="DataLab",
        version=VERSION,
        lifespan=lifespan,
        dependencies=[Depends(RequireOwner(owner_rules(connection)))],
    )
    app.state.services = services
    app.state.sql_drafts = sql_drafts
    app.state.kb_suggestions = kb_suggestions
    app.router.routes.extend(agent_tools_app.routes)

    def model_status(session_id: str, data: dict) -> None:
        # Conversations show how their model requests are going; helpers and
        # safety-check sessions only log it.
        if conversations.get(session_id) is not None:
            conversations.append(session_id, "model_status", data)

    app.include_router(
        build_relay_router(
            tokens,
            model_key,
            settings.model_base_url,
            model_http,
            settings.allowed_models,
            on_status=model_status,
            watch_turn=sessions.watch_turn,
        )
    )

    listing: dict[str, Any] = {}

    async def approved_models() -> list[str]:
        """Approved models U-M GPT offers, asked at most every five minutes."""
        if listing and time.monotonic() - listing["at"] < 300:
            return listing["models"]
        try:
            # The keychain can show a prompt: never on the event loop.
            key = await asyncio.to_thread(model_key)
            response = await model_http.get(
                f"{settings.model_base_url.rstrip('/')}/models",
                headers={"authorization": f"Bearer {key}"},
                timeout=15,
            )
            listed = [m.get("id") for m in response.json().get("data", [])]
        except Exception:  # no key yet, no VPN, U-M down: the picker shows the default
            return []
        models = sorted(m for m in listed if model_allowed(m, settings.allowed_models))
        listing.update(at=time.monotonic(), models=models)
        return models

    app.include_router(
        build_conversations_router(
            conversations,
            sessions,
            settings.default_model,
            access_log,
            models=approved_models,
            allowed_models=settings.allowed_models,
            titles=titles,
            processed_ready=lambda: processed.status().problem,
            processed_offered=lambda: processed.status().source != "off",
            settings=settings,
        )
    )
    app.include_router(build_processed_router(processed))
    previews = Previews()
    app.state.previews = previews
    server = settings.server
    app.include_router(
        build_files_router(
            conversations, sessions, previews, base=server.base_path if server else ""
        )
    )
    app.include_router(
        build_preview_router(previews, (server.public_url, server.base_path) if server else None)
    )
    app.include_router(build_code_router(conversations, sessions))
    app.include_router(
        build_inputs_router(settings, conversations, attachments, sessions, access_log)
    )
    destinations = DestinationStore(connection)
    app.include_router(
        build_exports_router(
            settings, conversations, destinations, sessions, attachments, access_log
        )
    )
    canaries = Canaries()
    app.include_router(canaries.router())
    safety = SafetyCheck(settings, tokens, canaries, model_key=model_key, previews=previews)
    app.state.canaries = canaries
    app.state.safety = safety
    app.include_router(build_safety_router(safety, settings.data_dir / "logs" / "safety-last.json"))
    # The areas still being built. Each gets what it needs here, once, and
    # otherwise changes only its own module (and registers any session hooks
    # or mounts from there).
    sql_router = build_sql_router(
        SqlServices(settings, data, catalog, access_log, destinations, drafts=sql_drafts)
    )
    # Each person's own SQL Playground (api/sql.py OwnPlayground).
    app.state.playgrounds = sql_router.playgrounds  # type: ignore[attr-defined]
    access_log.who = _who(connection, conversations, app.state.playgrounds)
    app.include_router(sql_router)
    app.include_router(build_github_router(GitHubServices(settings, github)))
    knowledge_router = build_knowledge_router(
        KnowledgeServices(
            settings,
            connection,
            conversations,
            sessions,
            auth=github,
            suggestions=kb_suggestions,
            # The catalog comes from the knowledge base: read again after a sync.
            on_sync=catalog_source.refresh if catalog_source is not None else None,
        )
    )
    app.include_router(knowledge_router)
    app.include_router(workflows_router)
    app.include_router(pipelines)
    app.include_router(
        build_provenance_router(ProvenanceServices(conversations, sessions, access_log))
    )
    # Checking GitHub for a newer release happens here in the host process
    # only (`datalab serve` asks once at start, if `updates.check_on_start`,
    # and starts the hourly check).
    update_checker = UpdateChecker(settings)
    app.state.update_checker = update_checker

    def request_shutdown() -> bool:
        # `datalab serve` sets this; without it (tests), nothing restarts.
        shutdown = getattr(app.state, "shutdown", None)
        if shutdown is None:
            return False
        shutdown()
        return True

    # Closed by the updater once it starts changing things: from then on
    # nothing new may start (update_gate.py).
    gate = UpdateGate()
    updater = Updater(
        settings,
        update_checker,
        busy=lambda: busy_reason(connection, sessions.any_busy, gate.in_flight),
        stop_sessions=sessions.close_all,
        shutdown=request_shutdown,
        gate=gate,
    )
    # Not while an update is being installed, or DataLab is restarting into it.
    app.state.hourly_update_check = HourlyCheck(
        update_checker, busy=lambda: updater.running() or gate.closed_for is not None
    )
    app.include_router(
        build_settings_router(
            SettingsServices(
                settings,
                connection,
                turn_running=sessions.is_busy,
                model_http=model_http,
                model_key=model_key,
                password_changed=lambda: _password_changed(lazy, catalog_build),
                recovery=recovery,
                checker=update_checker,
                updater=updater,
                practice_database=practice_database,
                practice_busy=lambda: _practice_busy(sessions.any_busy, connection),
            )
        )
    )
    # Send feedback's support reports (api/support.py).
    support_router = build_support_router(
        SupportServices(settings, connection, destinations, github)
    )
    app.include_router(support_router)
    # Docker on Windows: how it stands, and the fixes the page offers (api/docker.py).
    docker_doctor = docker_doctor or DockerDoctor()
    app.state.docker_doctor = docker_doctor
    if manage_containers:
        # A turn sent while Docker Desktop is closed or starting waits for it.
        sessions.docker = docker_doctor
    app.include_router(
        build_docker_router(
            settings,
            docker_doctor,
            # The fix restarts Docker Desktop, which would stop what's working.
            # (Not gate.in_flight: that counts this very request.)
            working=lambda: busy_reason(connection, sessions.any_busy) is not None,
        )
    )
    app.add_middleware(RefuseNonText)
    app.add_middleware(AgentTokenMiddleware, tokens=tokens)
    app.add_middleware(UpdateGateMiddleware, gate=gate)
    browser = browser or BrowserSession(settings.port)
    # On the lab's server, people sign in with GitHub and each browser's
    # sign-in is kept (auth/); on a person's computer, the launcher's link.
    sign_in_gate: SignInGate = browser
    web_sessions: WebSessions | None = None
    if settings.server is not None and users is not None:
        web_sessions = WebSessions(
            connection,
            users,
            hours=settings.server.session_hours,
            idle_minutes=settings.server.session_idle_minutes,
        )
        sign_in_gate = web_sessions
    app.state.browser = sign_in_gate
    if settings.on_server:
        from datalab.server_listen import ListenerSplit

        # Added before ApiProtection, so it runs after it: a refused route
        # still gets the security headers.
        app.add_middleware(ListenerSplit, bridge_port=settings.port)
    app.add_middleware(
        ApiProtection,
        session=sign_in_gate,
        enforce=protect_api,
        public_origin=settings.server.public_url if settings.server else None,
        **({"signed_out": "Sign in with GitHub."} if settings.server else {}),
    )

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": VERSION,
            "profile": settings.profile,
            # "desktop" or "server": the signed-out page offers GitHub on a server.
            "deployment": settings.deployment,
            "database_configured": settings.oracle is not None,
            "catalog_tables": len(catalog),
            "catalog_schemas": catalog.schemas,
            # Coarse on purpose: health is the one route that needs no sign-in.
            # The details (they can name the database user) are at /api/catalog/status.
            "catalog_state": catalog_state(catalog, catalog_build),
            # Practice only: how its synthetic database stands (details in Settings).
            "practice_database": practice_database.phase if practice_database else None,
        }

    @app.get("/api/catalog/status")
    def catalog_status() -> CatalogStatusOut:
        """Why the catalog is empty and what happens next (signed in only)."""
        return CatalogStatusOut(
            state=catalog_state(catalog, catalog_build),
            tables=len(catalog),
            detail=catalog_problem(settings, catalog, catalog_build, catalog_source),
            source=catalog_source.expected if catalog_source is not None else None,
            from_database=(
                DatabaseGapsOut(
                    tables=catalog_source.gaps.tables,
                    columns=catalog_source.gaps.columns,
                    read_at=catalog_source.database_read_at,
                    problem=gap_fill.problem,
                )
                if gap_fill is not None and catalog_source is not None
                else None
            ),
        )

    def activity() -> SessionActivityOut:
        try:
            run = connection.execute(
                "SELECT 1 FROM workflow_runs WHERE status IN ('queued', 'running') LIMIT 1"
            ).fetchone()
        except sqlite3.Error:
            run = None
        return SessionActivityOut(agent_turn=sessions.any_busy(), workflow_run=run is not None)

    site_base = settings.server.base_path if settings.server else ""
    cookie = (
        CookieRules(path=f"{site_base}/", secure=True, samesite="lax")
        if settings.server
        else CookieRules()
    )
    add_session_routes(
        app,
        sign_in_gate,
        activity,
        cookie=cookie,
        deployment=settings.deployment,
        on_sign_out=_on_sign_out(github_web, access_log) if settings.server else None,
    )
    if web_sessions is not None:
        mount_github_sign_in(
            app,
            github_web,
            web_sessions,
            base=site_base,
            cookie=cookie,
            audit=access_log,
            on_sign_in=RepoSyncOnSignIn(
                knowledge_router.knowledge,  # type: ignore[attr-defined]
                pipelines.pipelines,  # type: ignore[attr-defined]
            ),
        )
    # Last, so the web UI's catch-all route never shadows the API.
    mount_web_ui(
        app,
        browser,
        web_dist,
        base=site_base,
        # The real server's only way in is GitHub; practice keeps the
        # one-time link (in its service log) for testing.
        link=settings.server is None or settings.profile == "practice",
        web_sessions=web_sessions,
        cookie=cookie,
    )
    return app


def _on_sign_out(github_web: GitHubWebSignIn | None, audit: AccessLog) -> Callable[[User], None]:
    """Signing out of the lab's shared DataLab: logged, and the person's
    GitHub tokens forgotten (they sign in again next time)."""

    def signed_out(user: User) -> None:
        audit.record_sign_in("sign_out", user.login, user.id)
        if github_web is not None:
            github_web.sign_out(user)

    return signed_out


def _who(
    connection: sqlite3.Connection, conversations: ConversationStore, playgrounds
) -> Callable[[str], tuple[int, str] | None]:
    """Whose a query's session is (the access log's `who`): a conversation's
    owner, a Playground's person, or a workflow run's starter."""

    def who(session_id: str) -> tuple[int, str] | None:
        owner = conversations.owner_of(session_id)
        if owner is None and session_id.startswith("pg_"):
            owner = playgrounds.user_of(session_id)
        if owner is None:
            row = connection.execute(
                "SELECT owner_id FROM workflow_runs WHERE id = ?", (session_id,)
            ).fetchone()
            owner = row[0] if row else None
        if owner is None:
            return None
        row = connection.execute("SELECT login FROM users WHERE id = ?", (owner,)).fetchone()
        return (owner, row[0]) if row else None

    return who


def _github_sign_in(
    settings: Settings, connection: sqlite3.Connection, users: Users
) -> GitHubWebSignIn | None:
    """The server's GitHub sign-in, once its client secret and token key are
    in place (credentials.py); until then, the sign-in page says so."""
    secret = server_secret(SERVER_GITHUB_CLIENT_SECRET)
    key = server_secret(SERVER_TOKEN_KEY)
    if not (secret and key and settings.repos.client_id):
        log.warning("GitHub sign-in isn't set up: client id, client secret or token key missing")
        return None
    try:
        return GitHubWebSignIn(
            settings, connection, users, client_secret=secret, token_key=token_key(key)
        )
    except ValueError as error:
        log.warning("GitHub sign-in isn't set up: %s", error)
        return None


def catalog_folder(settings: Settings) -> Path:
    """The catalog folder settings name, or else DataLab's own in the data
    folder (what practice DataLab builds; the real profile reads the
    knowledge base's first: catalog_source.py)."""
    return settings.catalog_dir or settings.data_dir / "catalog"


def catalog_auto_build(
    settings: Settings,
    catalog: Catalog,
    build: Callable[[], Catalog],
    *,
    on_built: Callable[[Catalog], None] | None = None,
) -> CatalogAutoBuild | None:
    """Building the catalog from the database: practice DataLab's own folder
    only, for now. A folder the lab's settings name is never written."""
    if settings.profile != "practice" or settings.catalog_dir is not None:
        return None
    if settings.oracle is None:
        return None
    return CatalogAutoBuild(catalog, catalog_folder(settings), build, on_built=on_built)


class DatabaseGapsOut(BaseModel):
    tables: list[str]
    columns: int
    read_at: str | None
    problem: str | None


class CatalogStatusOut(BaseModel):
    state: CatalogState
    tables: int
    # Why it's empty and what happens next; once it has tables, None, or why
    # the last read again didn't replace them.
    detail: str | None
    # Where it comes from here: the settings' catalog_dir, the knowledge
    # base's clone, or DataLab's own folder (catalog_source.py).
    source: Origin | None = None
    # The real DataLab: tables (SCHEMA.TABLE) and columns the database has that
    # the knowledge base's catalog doesn't yet, added from the database's own
    # catalog (catalog_gaps.py); when that was last read; why the last read
    # failed, if it did. None where the database doesn't fill the gaps.
    from_database: DatabaseGapsOut | None = None


def catalog_state(catalog: Catalog, build: CatalogAutoBuild | None) -> CatalogState:
    if build is not None:
        return build.state
    return "ready" if len(catalog) else "empty"


def catalog_problem(
    settings: Settings,
    catalog: Catalog,
    build: CatalogAutoBuild | None,
    source: CatalogSource | None = None,
) -> str | None:
    """Why the catalog is empty, and what happens next, for Settings (signed in)."""
    if len(catalog):
        # Why a read after a sync didn't replace it (too large, unreadable), if it didn't.
        return source.detail if source is not None else None
    if build is not None:
        if build.stopped:
            return (
                "DataLab stopped trying to build it, since trying again wouldn't help: "
                f"{build.problem} Fix that (for a password: datalab --profile practice "
                "setup --update), then start DataLab again."
            )
        if build.problem:
            return (
                "DataLab builds it (metadata only) once it can connect to the database; "
                f"it tries again at the next query, at most every 30 s. Last try: {build.problem}"
            )
        return "DataLab builds it (metadata only) the first time it connects to the database."
    if source is not None and source.detail:
        return source.detail
    if settings.oracle is None:
        return "No database is set up yet."
    if settings.catalog_dir is not None:
        return (
            f"The catalog folder in DataLab's settings ({settings.catalog_dir}) has no tables. "
            "Build it with: datalab catalog --from-database --out <folder>"
        )
    return (
        "Build it with: datalab catalog --from-database --out <folder>, then name that "
        "folder as catalog_dir in DataLab's settings.toml."
    )


# After practice's database is set up, the first sessions can meet a
# passing error (MarkerNotVerified): the catalog build is tried again at
# these intervals, then at the next query as usual (autocatalog.py).
CATALOG_RETRY_DELAYS = (2.0, 5.0, 10.0, 20.0, 40.0)


def _practice_database_ready(
    lazy: _LazyOracle | None,
    build: CatalogAutoBuild | None,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    _password_changed(lazy, build)
    if build is None:
        return
    for delay in (*CATALOG_RETRY_DELAYS, None):
        # Stopped (a wrong password, or truly not the synthetic database): no more tries.
        if build.ensure() or build.stopped or delay is None:
            return
        sleep(delay)
        build.try_again_soon()


def _practice_busy(
    conversations_busy: Callable[[], bool], connection: sqlite3.Connection
) -> str | None:
    """Why the practice database shouldn't be reset now: something may be reading it."""
    if conversations_busy():
        return "The agent is working in a conversation. Wait until it's done, or stop it."
    try:
        run = connection.execute(
            "SELECT 1 FROM workflow_runs WHERE status IN ('queued', 'running') LIMIT 1"
        ).fetchone()
    except sqlite3.Error:
        run = None
    if run is not None:
        return "A workflow is running. Wait until it's done, or cancel it."
    return None


def _password_changed(lazy: _LazyOracle | None, build: CatalogAutoBuild | None) -> None:
    if lazy is not None:
        lazy.reset()
    if build is not None:
        build.try_again_soon()


class DataFolderNotLocked(RuntimeError):
    """create_app was called without holding the data folder's lock."""


def require_data_folder_lock(settings: Settings) -> None:
    """Refuse to build DataLab on a data folder this process hasn't locked.

    At startup DataLab ends the turns and queries the last run left going
    and removes its containers and half-written results: with a second
    DataLab on the same folder, that would be done to one still working. So
    every caller takes the lock first (`datalock.refuse_second_instance`).
    """
    if not datalock.held(settings.data_dir):
        raise DataFolderNotLocked(
            f"DataLab needs the lock on its data folder ({settings.data_dir}) before it "
            "starts: call datalock.refuse_second_instance first."
        )


class _LazyOracle:
    """Connects on first use, so DataLab starts even before a password is saved."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._database: OracleDatabase | None = None
        self._lock = threading.Lock()

    def extract_to_csv(
        self,
        sql: str,
        binds: Mapping[str, Any],
        out_path: Path,
        *,
        max_rows: int,
        max_bytes: int,
        preview_rows: int,
        cancel: threading.Event,
    ) -> ExtractResult:
        return self._get().extract_to_csv(
            sql,
            binds,
            out_path,
            max_rows=max_rows,
            max_bytes=max_bytes,
            preview_rows=preview_rows,
            cancel=cancel,
        )

    def build_catalog(self) -> Catalog:
        """The catalog, read from the database's catalog views: metadata only."""
        oracle = self._settings.oracle
        assert oracle is not None
        # 15 s to connect; the dictionary queries get the usual round-trip limit.
        connection = self._get().connect(timeout=15)
        try:
            connection.call_timeout = int(self._settings.limits.round_trip_timeout_seconds * 1000)
            return Catalog.from_database(connection, sorted(oracle.allowed_schemas))
        finally:
            connection.close()

    def reset(self) -> None:
        """Connect with the password saved now, from the next query on."""
        with self._lock:
            self._database = None

    def _get(self) -> OracleDatabase:
        with self._lock:
            if self._database is None:
                oracle = self._settings.oracle
                if oracle is None:
                    raise QueryFailed(
                        "No database is configured. Set it up in Settings → Connections."
                    )
                self._database = OracleDatabase(
                    oracle, oracle_password(oracle), self._settings.limits
                )
            return self._database
