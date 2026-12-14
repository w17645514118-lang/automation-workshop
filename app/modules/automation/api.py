import asyncio
import json
import re
import os
import queue
import sqlite3
import subprocess
import threading
from contextlib import closing, suppress
from contextvars import ContextVar
from pathlib import Path
from datetime import datetime, timezone
from hashlib import sha256
from uuid import uuid4

from fastapi import APIRouter, Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import Response, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.platform.authorization import current_principal, require_discovery, require_resource
from app.platform.workspace.accounts import SESSION, identify_session
from .agent_reader import FIELD, display_outcome, file_bytes, ledger_ready
from .process_environment import TARGET_NAME, browser_env, process_alive
from . import jialing_builtin, jialing_execution, verified_write
from . import usage as automation_usage
from app.platform import workshop_usage
from .workshop import SAMPLE, Workflow, execute, generate, image_url, ledger, parse_material, parse_sop_text, recognize, order_number, select_controls, station_workflow, write_steps, requires_ai_act, model_budget

ROOT = Path(__file__).resolve().parent


execution_department = ContextVar("automation_execution_department", default=None)
_INTERRUPTED_BEFORE_WRITE = "任务中断，可重新试跑"
_INTERRUPTED_AFTER_WRITE = "任务中断，需核对目标系统写入状态"
_WRITE_OUTCOME_UNKNOWN = "已记录写入意图，结果未确认。请先核对目标系统原单，不要重跑。"
_WRITE_ALREADY_RECORDED = "已有业务单据写入记录，本次操作已拦截。请核对目标系统原单，不要重跑。"
_HISTORICAL_SOP_NATIVE = "此历史文档流程不能按内置流程实机执行或发布。请重新生成并核对草稿。"


def _uploaded_native(item):
    flow, name = item.get("flow"), item.get("source_name")
    return (isinstance(flow, dict) and flow.get("input") == "u9_dispatch"
            and isinstance(name, str) and bool(name.strip()))


def _recorded_possible_live_intent(job):
    # Older records can lack a mode; uncertainty is not proof of a simulation.
    if job.get("mode") in ("simulation", "preview"):
        return False
    events = job.get("events")
    return isinstance(events, list) and any(
        isinstance(event, dict) and isinstance(event.get("intent"), str) and bool(event["intent"])
        for event in events
    )


def _recovery_status(job):
    result = job.get("result")
    if job.get("status") != "finished" or not isinstance(result, dict):
        return None
    recorded = job.get("live_write_intent_recorded")
    if recorded is None:  # Older receipts and startup recovery use the persisted event journal.
        recorded = _recorded_possible_live_intent(job)
    if result.get("status") in {"failed", "review"} and recorded is True:
        return {"state": "verify_original", "reason_code": "LIVE_WRITE_OUTCOME_UNKNOWN",
                "automatic_retry": False, "message": _WRITE_OUTCOME_UNKNOWN}
    if result.get("status") in {"failed", "review"} and job.get("blocked_by_existing_write") is True:
        return {"state": "verify_original", "reason_code": "LIVE_WRITE_ALREADY_RECORDED",
                "automatic_retry": False, "message": _WRITE_ALREADY_RECORDED}
    if result.get("status") == "failed" and result.get("error") == _INTERRUPTED_BEFORE_WRITE:
        return {"state": "interrupted", "reason_code": "INTERRUPTED_NO_RECORDED_LIVE_WRITE",
                "automatic_retry": False, "message": "任务已中断，未记录实机写入意图。请核对本次任务后再决定是否重新试跑。"}
    return None


def check_execution_scope():
    from app.platform.admin.enforcement import launch_snapshot
    active, _ = launch_snapshot("automation")
    expected = execution_department.get()
    if expected and expected != active:
        raise HTTPException(403)


class RunCompletion:
    """Wake waiting readers after a local worker has committed terminal history."""

    def __init__(self):
        self._lock = threading.Lock()
        self._listeners = set()
        self._finished = False

    async def wait(self):
        event = asyncio.Event()
        listener = (asyncio.get_running_loop(), event)
        with self._lock:
            if self._finished:
                return
            self._listeners.add(listener)
        try:
            with suppress(TimeoutError):
                await asyncio.wait_for(event.wait(), 1.25)
        finally:
            with self._lock:
                self._listeners.discard(listener)

    def publish(self):
        with self._lock:
            self._finished = True
            listeners = tuple(self._listeners)
            self._listeners.clear()
        for loop, event in listeners:
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(event.set)


class Browser:
    def __init__(self, environment):
        self.environment = environment

    def __enter__(self):
        self.process = subprocess.Popen(
            ["node", str(ROOT / "midscene_bridge.mjs")], cwd=ROOT, env=self.environment,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", bufsize=1,
        )
        self.replies = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        try:
            self.call("open", "")
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def _read(self):
        for line in self.process.stdout:
            try:
                reply = json.loads(line)
            except ValueError:
                continue
            if isinstance(reply, dict) and type(reply.get("ok")) is bool:
                self.replies.put(reply)
        self.replies.put({"ok": False, "error": "Midscene 进程已退出"})

    def call(self, action, target, value=None):
        from app.platform.admin.enforcement import check_resource
        check_execution_scope()
        if action != "jialing" and self.environment.get("TARGET_DETERMINISTIC_UI") != "true":
            check_resource("model","default-gateway")
        try:
            request = {"action": action, "target": target, "value": value}
            budget = model_budget.get()
            if budget is not None:
                request["modelLimit"] = budget["limit"] - budget["python"]
            self.process.stdin.write(json.dumps(request) + "\n")
            self.process.stdin.flush()
            reply = self.replies.get(timeout=150)
        except (OSError, queue.Empty):
            raise RuntimeError("Midscene 未返回，请检查浏览器和公司多模态模型") from None
        self.model_requests = reply.get("modelRequests", 0)
        meter = workshop_usage.current_meter.get()
        if meter:
            records = reply.get("usageRequests", [])
            if isinstance(records, list):
                for record in records[:100]:
                    if isinstance(record, dict):
                        meter.collect(record.get("id"), record.get("model"), record.get("usage"))
            self.usage_captured = isinstance(records, list) and len(records) == self.model_requests and "usageRequests" in reply
        if budget is not None:
            budget["browser"] = max(budget["browser"], self.model_requests)
        if not reply["ok"]:
            raise RuntimeError(reply["error"])
        return reply.get("value")

    def __exit__(self, *_):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=12)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.process.stdout.close()


class Simulation:
    def __init__(self, scenario, fixtures):
        self.scenario = scenario
        self.fixtures = fixtures

    def call(self, action, target, value=None):
        if action == "web_table":
            try:
                return json.loads(self.fixtures[target])
            except (KeyError, ValueError):
                raise RuntimeError("缺少模拟表格输入") from None
        if action == "fixture_read":
            if value not in self.fixtures:
                raise RuntimeError("请填写模拟读取值：" + str(value))
            return self.fixtures[value]
        if action == "download" or (action == "read" and value in self.fixtures):
            return self.fixtures.get(value)
        if action == "read":
            return "LL-SIM-001"
        if action == "classify_u9":
            return {"approved": self.scenario == "normal", "shortage": self.scenario == "shortage",
                    "slip": "LL-SIM-001", "order": target.rsplit(" ", 1)[-1],
                    "reason": "库存不足（模拟）" if self.scenario == "shortage" else ""}
        return True


class Bindings(BaseModel):
    controls: list[dict[str,str]] = Field(max_length=180)
    steps: list[int] = Field(default_factory=list, max_length=32)
    expect_fields: dict[int,str] = Field(default_factory=dict)
    exact_steps: dict[int,str] = Field(default_factory=dict)
    context: str = Field(default="", max_length=700)


class Inputs(BaseModel):
    paperOrder: str | None = Field(default=None, max_length=50)
    image: str | None = Field(default=None, max_length=6_000_000)
    fields: dict[str, str] = Field(default_factory=dict)
    simulate: bool = False
    preview: bool = False
    auto_revise: bool = False
    scenario: str = "normal"
    expected: str = "completed"
    fixtures: dict[str, str] = Field(default_factory=dict, max_length=20)
    confirm_write: bool = False
    usage_key: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")


def upload_bytes(file, limit):
    data = file.file.read(limit + 1)
    if not data or len(data) > limit:
        raise HTTPException(413, "上传文件为空或超过大小限制")
    return data


def create_router(data_root, chat_tools=None, *, platform_app=None):
    root = Path(data_root)
    root.mkdir(parents=True, exist_ok=True)
    database = root / "automation.db"
    max_concurrent_runs = int(os.environ.get("AUTOMATION_MAX_CONCURRENT_RUNS", "10"))
    if max_concurrent_runs < 1:
        raise ValueError("AUTOMATION_MAX_CONCURRENT_RUNS must be positive")
    run_slots = threading.BoundedSemaphore(max_concurrent_runs)
    completions = {}
    router = APIRouter(prefix="/api/automation", tags=["自动化工坊"])

    @router.post("/usage/{key}")
    def automation_usage_event(key: str, event: workshop_usage.BrowserEvent, request: Request):
        from app.platform.authorization import current_principal
        from app.platform.harness.host import check_origin
        check_origin(request)
        discover_access()
        if not automation_usage.valid_key(key):
            raise HTTPException(404)
        subject = current_principal()
        if event.event == "begin":
            kind = "reuse" if event.source == "run_form" else "create"
            ident = workshop_usage.begin_for(subject, "automation", key, kind, event.source, event.elapsed_ms / 1000)
        else:
            ident = workshop_usage.lookup(subject, "automation", key)
            if ident:
                workshop_usage.write(subject.data_root, workshop_usage.note_browser, ident, event.event)
        return {"id": ident}

    def connect():
        return sqlite3.connect(database, timeout=10)

    with closing(connect()) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS items(id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS writes(scope TEXT PRIMARY KEY, run TEXT NOT NULL)")
    builtin = {
        "flow": jialing_builtin.FLOW.model_dump(), "mode": "simulation",
        "ownership": jialing_builtin.APP_ID, "builtin": True, "version": jialing_builtin.VERSION,
    }
    builtin_payload = json.dumps(builtin, ensure_ascii=False)

    with closing(connect()) as db, db:
        rows = db.execute("SELECT id,payload FROM items WHERE kind='run' AND json_extract(payload,'$.status')='running'").fetchall()
        for identifier, payload in rows:
            job = json.loads(payload)
            if process_alive(job.get("process_id")):
                continue
            has_intent = _recorded_possible_live_intent(job)
            job["status"] = "finished"
            job["result"] = {
                "status": "review" if has_intent else "failed",
                "values": {},
                "error": (_INTERRUPTED_AFTER_WRITE if has_intent else _WRITE_ALREADY_RECORDED
                          if job.get("blocked_by_existing_write") is True else _INTERRUPTED_BEFORE_WRITE),
            }
            db.execute("UPDATE items SET payload=? WHERE id=?",
                       (json.dumps(job, ensure_ascii=False), identifier))

    from app.platform.workspace.accounts import account_name
    from contextvars import copy_context

    def put(identifier, kind, body):
        if account_name.get():
            body.setdefault("account",account_name.get())
        if kind == "draft":
            body = {**body,"created_at":datetime.now(timezone.utc).isoformat()}
        with closing(connect()) as db, db:
            if kind == "run" and body.get("source") == jialing_builtin.APP_ID:
                db.execute("INSERT OR IGNORE INTO items VALUES (?, 'app', ?)",
                           (jialing_builtin.APP_ID, builtin_payload))
            db.execute("INSERT INTO items VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",
                       (identifier, kind, json.dumps(body, ensure_ascii=False)))

    def reserve_budget(owner, single=False):
        limit = int(os.environ.get("AUTOMATION_MODEL_REQUEST_LIMIT", "40"))
        with closing(connect()) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS model_usage(owner TEXT PRIMARY KEY, used INTEGER NOT NULL)")
            db.execute("INSERT OR IGNORE INTO model_usage VALUES (?,0)", (owner,))
            used = db.execute("SELECT used FROM model_usage WHERE owner=?", (owner,)).fetchone()[0]
            available = limit - used
            if available < 1:
                raise HTTPException(409, "该流程的累计模型请求额度已用完")
            reserved = 1 if single else min(available, 12)
            db.execute("UPDATE model_usage SET used=used+? WHERE owner=?", (reserved,owner))
        return reserved

    def release_budget(owner, count):
        with closing(connect()) as db, db:
            db.execute("UPDATE model_usage SET used=used-? WHERE owner=?", (count,owner))

    def get(identifier, kind):
        with closing(connect()) as db:
            row = db.execute("SELECT payload FROM items WHERE id=? AND kind=?", (identifier, kind)).fetchone()
        if not row:
            if kind == "app" and identifier == jialing_builtin.APP_ID:
                return json.loads(builtin_payload)
            raise HTTPException(404, "记录不存在")
        item=json.loads(row[0])
        if kind in ("draft", "run") and item.get("account") != account_name.get():
            raise HTTPException(404,"记录不存在")
        return item

    def discover_access():
        if platform_app is not None:
            require_discovery(current_principal(), "automation", "1")

    def formal_history_withdrawn():
        if platform_app is None:
            return False
        from app.platform.admin.enforcement import app_grant_withdrawn

        return app_grant_withdrawn(current_principal(), "automation", "1")

    def history_access(identifier, status, action="read", version_key=None, *, grant_checked=False):
        current = "final:" + identifier if status == "finished" else None
        if version_key is not None and version_key != current:
            raise HTTPException(404, "版本不存在")
        if platform_app is not None:
            if not grant_checked and formal_history_withdrawn():
                raise HTTPException(404)
            subject = current_principal()
            require_resource(subject, "automation", subject.principal_id, identifier,
                             business_version=current, action=action)

    def item_access(identifier, job, action="read", version_key=None):
        if job.get("kind") == "run":
            if platform_app is not None:
                get(job.get("source"), "app")
            history_access(identifier, job.get("status"), action, version_key)
        elif version_key is not None:
            raise HTTPException(404, "版本不存在")

    def artifact_access(identifier, kind, ref, action):
        if platform_app is not None:
            check = getattr(platform_app.state, "g1_artifact_access", None)
            if check:
                check("automation", "formal_run", identifier, "final:" + identifier, kind, ref, action)
            else:
                subject = current_principal()
                require_resource(subject, "automation", subject.principal_id, ref,
                                 business_version="final:" + identifier, action=action)

    def permitted(check, *args, **kwargs):
        try:
            check(*args, **kwargs)
        except HTTPException as exc:
            if exc.status_code not in (403, 404) and not (check is artifact_access and exc.status_code == 409):
                raise
            return False
        return True

    def checked(operation):
        try:
            return operation()
        except (ValueError, RuntimeError) as err:
            raise HTTPException(422, str(err)) from None

    def managed_site(identifier):
        if platform_app is None:
            return None
        from app.platform.admin.automation_sites import site
        from app.platform.admin.contracts import connection
        with connection(root.parent) as db:
            return site(db, identifier)

    def target_policy(identifier):
        configured = managed_site(identifier)
        if configured:
            from .verified_write import parse_policy
            return parse_policy(json.loads(configured["controls"])["policy"])
        return verified_write.configured_policy(identifier)

    def jialing_target():
        try:
            configured = browser_env(jialing_execution.TARGET, include_model=False)
        except ValueError:
            return None
        return configured if jialing_execution.enabled(configured) else None

    def jialing_metadata(item, configured, *, builtin=False):
        if item.get("profile_binding") and (not configured or
                item["profile_binding"] != jialing_execution.binding(configured)):
            configured = None
        modes = ["simulation"]
        if configured:
            modes.append("preview")
            if item.get("mode") != "preview" and configured.get("TARGET_ALLOW_WRITES") == "true":
                modes.append("live")
        return {"builtin": builtin, "version": jialing_execution.VERSION if configured or not builtin else item["version"],
                "runtime_profile": "jialing", "run_modes": modes,
                "live_steps": jialing_builtin.LIVE_STEPS}

    def app_list(include_builtin=False):
        discover_access()
        from app.platform.admin.enforcement import gate
        release = gate("automation")
        with closing(connect()) as db:
            items = db.execute("SELECT id,payload FROM items WHERE kind='app' ORDER BY rowid DESC").fetchall()
        if include_builtin and not any(key == jialing_builtin.APP_ID for key, _ in items):
            items.append((jialing_builtin.APP_ID, builtin_payload))
        result = []
        for key, raw in items:
            if release and key != release["native_ref"]:
                continue
            if key == jialing_builtin.APP_ID and not include_builtin:
                continue
            item = json.loads(raw)
            info = {"id": key, "title": item["flow"]["title"], "owner": item.get("account"), "mode": item["mode"]}
            if key == jialing_builtin.APP_ID:
                info.update(jialing_metadata(item, jialing_target(), builtin=True))
            elif item.get("runtime_profile") == "jialing":
                info.update(jialing_metadata(item, jialing_target()))
            result.append(info)
        return result

    @router.get("/apps")
    def apps(include_builtin: bool = False):
        return {"apps": app_list(include_builtin)}

    @router.get("/targets", dependencies=[Depends(discover_access)])
    def targets():
        from app.platform.admin.enforcement import check_resource
        names = sorted({match[1].lower() for key in os.environ
                        if (match := re.fullmatch(r"TARGET_([A-Z][A-Z0-9_]{0,30})_URL", key))
                        and os.environ[key]})
        choices = {name:os.getenv("TARGET_" + name.upper() + "_LABEL") or
                   ("佳尔灵 U9" if name == "jialing" else name) for name in names}
        if platform_app is not None:
            from app.platform.admin.automation_sites import candidates
            from app.platform.admin.contracts import connection
            with connection(root.parent) as db:
                choices.update(candidates(db))
        result = []
        for name, label in sorted(choices.items()):
            if permitted(check_resource, "tool", "automation-target:" + name):
                result.append({"id": name, "label": label})
        return {"targets": result}

    @router.get("/drafts")
    def drafts():
        sql = """SELECT id, json_extract(payload,'$.original'),
            json_extract(payload,'$.flow.title'),json_extract(payload,'$.target_id'),
            json_array_length(payload,'$.flow.steps'),json_extract(payload,'$.source_name'),
            json_extract(payload,'$.created_at'),json_extract(payload,'$.source_kind') FROM items WHERE kind='draft' AND json_extract(payload,'$.account') IS ? ORDER BY rowid"""
        with closing(connect()) as db:
            rows = db.execute(sql, (account_name.get(),)).fetchall()
            published = {key for key, in db.execute("SELECT id FROM items WHERE kind='app'")}
        groups = {}
        for identifier, original, title, target, steps, source, created, source_kind in rows:
            key = original or identifier
            group = groups.setdefault(key,{"id":key,"versions":[]})
            version = {"id":identifier,"number":len(group["versions"])+1,"title":title,"target_id":target or "default",
                       "step_count":steps,"source_name":source,"source_kind":source_kind,"created_at":created,"published":"published-"+identifier in published}
            group["versions"].append(version)
            group["latest"] = version
        return {"groups":list(reversed(groups.values()))}

    def publishable_trial(job, flow):
        result = job.get("result") or {}
        if (job.get("mode") != "live" or job.get("status") != "finished"
                or result.get("status") != job.get("expected")
                or result.get("status") not in {"completed", "skipped"}):
            return False
        if write_steps(Workflow.model_validate(flow).steps):
            return result.get("status") == "completed" and any(event.get("intent") for event in job.get("events", []))
        return True

    def historical_native_app(identifier, item):
        # Use only durable links written by the existing publisher. Missing
        # lineage is not a positive finding and is not evidence of native origin.
        version = re.fullmatch(r"published-([a-f0-9]{32})", identifier)
        owner, original, trial_id = (item.get(key) for key in ("account", "ownership", "trial"))
        if (version is None or not isinstance(owner, str) or not owner
                or item.get("mode") != "live"
                or any(not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{32}", key)
                       for key in (original, trial_id))):
            return False
        with closing(connect()) as db:
            row = db.execute("""SELECT d.payload, r.payload, t.payload
                FROM items d JOIN items r ON r.id=? AND r.kind='draft'
                JOIN items t ON t.id=? AND t.kind='run'
                WHERE d.id=? AND d.kind='draft'""", (original, trial_id, version[1])).fetchone()
        if row is None:
            return False
        try:
            draft, origin, receipt = map(json.loads, row)
        except (ValueError, TypeError):
            return False
        if not all(isinstance(entry, dict) and entry.get("account") == owner
                   for entry in (draft, origin, receipt)):
            return False
        result, events = receipt.get("result"), receipt.get("events")
        return (_uploaded_native(draft) and _uploaded_native(origin)
                and draft.get("original") == origin.get("original") == original
                and draft.get("source_name") == origin.get("source_name")
                and draft["flow"] == item["flow"]
                and draft.get("target_id", "default") == origin.get("target_id", "default")
                    == item.get("target_id", "default") == receipt.get("target_id", "default")
                and receipt.get("source") == version[1] and receipt.get("kind") == "trial"
                and isinstance(result, dict) and isinstance(events, list)
                and all(isinstance(event, dict) for event in events)
                and publishable_trial(receipt, draft["flow"]))

    def revision_evidence(identifier, current):
        parent_id, run_id = current.get("revision_source"), current.get("revision_run")
        group = current.get("original")
        if (any(type(value) is not str or not re.fullmatch(r"[a-f0-9]{32}", value)
                for value in (group, parent_id, run_id)) or parent_id == identifier
                or formal_history_withdrawn()):
            return None
        try:
            parent, run = get(parent_id,"draft"), get(run_id,"run")
        except HTTPException as exc:
            if exc.status_code not in (403, 404):
                raise
            return None
        if (parent.get("original") != group
                or parent.get("target_id","default") != current.get("target_id","default")
                or run.get("target_id","default") != parent.get("target_id","default")
                or run.get("source") != parent_id or run.get("kind") != "trial"
                or run.get("status") != "finished" or not isinstance(run.get("result"), dict)
                or not isinstance(run.get("events"), list)):
            return None
        return None if formal_history_withdrawn() else {"draft_id":parent_id, "run_id":run_id}

    @router.get("/drafts/{identifier}")
    def draft_detail(identifier: str):
        current = get(identifier,"draft")
        owner = account_name.get()
        group = current.get("original", identifier)
        with closing(connect()) as db:
            rows = db.execute("""SELECT id, payload FROM items WHERE kind='run'
                AND json_extract(payload,'$.source')=? AND json_extract(payload,'$.account') IS ?
                AND json_extract(payload,'$.kind')='trial' ORDER BY rowid DESC""", (identifier, owner)).fetchall()
            successors = {}
            if not formal_history_withdrawn():
                # Only direct children of this exact draft may link back from a
                # receipt. Group membership alone also includes branches and
                # notes-only revisions, which are not trial-based follow-ups.
                for child, run_id in db.execute("""SELECT id,json_extract(payload,'$.revision_run')
                    FROM items WHERE kind='draft' AND id!=? AND json_extract(payload,'$.account')=?
                    AND json_extract(payload,'$.original')=? AND json_extract(payload,'$.revision_source')=?
                    AND COALESCE(json_extract(payload,'$.target_id'),'default')=?
                    AND json_type(payload,'$.revision_run')='text' ORDER BY rowid DESC""",
                    (identifier,owner,group,identifier,current.get("target_id","default"))):
                    if re.fullmatch(r"[a-f0-9]{32}", child) and re.fullmatch(r"[a-f0-9]{32}", run_id):
                        linked = successors.setdefault(run_id, [])
                        if len(linked) < 6:  # Five follow-ups plus at most one automatic child.
                            linked.append(child)

        trials = []
        for run_id, payload in rows:
            job = json.loads(payload)
            mode, status = job.get("mode"), job.get("status")
            outcome = job.get("result")
            result, error = (outcome.get("status"), outcome.get("error")) if isinstance(outcome, dict) else (None, None)
            eligible = (result == "failed" and mode in ("simulation", "preview")
                        or result == "review" and mode == "simulation" and isinstance(error, str) and bool(error.strip()))
            revision = job.get("revision_id")
            followups = []
            if (status == "finished" and eligible and job.get("target_id", "default") == current.get("target_id", "default")
                    and isinstance(job.get("events"), list)):
                followups = [child for child in successors.get(run_id, []) if child != revision][:5]
            trials.append({"id": run_id, "mode": mode, "status": status, "result": result, "error": error,
                           "model_requests": job.get("model_requests"), "revision_id": revision,
                           "revision_error": job.get("revision_error"), "manual_revision_ids": followups,
                           "publishable": publishable_trial(job, current["flow"])})
        return {"id":identifier,"group":current.get("original",identifier),"flow":current["flow"],
                "source_name":current.get("source_name"),"source_kind":current.get("source_kind"),"target_id":current.get("target_id","default"),"trials":trials,
                "revision_evidence":revision_evidence(identifier, current),
                **(jialing_metadata(current, jialing_target()) if current.get("runtime_profile") == "jialing" else {})}

    async def require_one_sop_source(request: Request):
        form = await request.form()
        if len(form.getlist("file")) + len(form.getlist("text")) != 1:
            raise HTTPException(422, "请在上传一份 SOP 与填写 SOP 说明中选择一种。")

    @router.post("/drafts", dependencies=[Depends(discover_access), Depends(require_one_sop_source)])
    def draft(file: UploadFile | None = File(default=None),
              text: str | None = Form(default=None),
              notes: str = Form(default="",max_length=2000),
              target_id: str = Form(default="default",pattern=f"^{TARGET_NAME}$"),
              usage_key: str | None = Header(default=None, alias="X-Workshop-Usage")):
        if file is not None:
            material = checked(lambda: parse_material(upload_bytes(file, 12_000_000), file.filename or ""))
            source = {"source_name": Path(file.filename or "流程文档.docx").name}
        else:
            material = checked(lambda: parse_sop_text(text or ""))
            source = {"source_kind": "text"}
        identifier = uuid4().hex
        profile = jialing_execution.matches_sop(material, target_id)
        from app.platform.admin.enforcement import check_resource
        check_resource("tool", "automation-target:" + (jialing_execution.TARGET if profile else target_id))
        if target_id == "jialing" and not profile:
            raise HTTPException(422, "当前 SOP 不符合已核验的佳尔灵生产领料步骤")
        with automation_usage.draft_operation(automation_usage.valid_key(usage_key) or identifier) as meter:
            if profile:
                flow = jialing_builtin.FLOW
                target_id = jialing_execution.TARGET
                source["runtime_profile"] = target_id
            else:
                rules = checked(lambda: target_policy(target_id))
                flow = checked(lambda: station_workflow(material, notes, rules))
                if flow is None:
                    reserve_budget(identifier, single=True)
                    flow = checked(lambda: generate(material, notes, target_controls=rules.model_dump(mode="json"))
                                   if rules else generate(material, notes))
                source["verified_live_only"] = True
            if meter:
                source["usage_id"] = meter.use_id
                workshop_usage.write(meter.root, workshop_usage.update, meter.use_id, title=flow.title, application=identifier)
        put(identifier,"draft",{"flow":flow.model_dump(),"material":material,"original":identifier,
                               "target_id":target_id,**source})
        return {"id":identifier,"flow":flow,**(
            jialing_metadata(source, jialing_target()) if profile else {})}

    @router.post("/sample", dependencies=[Depends(discover_access)])
    def sample():
        identifier = uuid4().hex
        put(identifier,"draft",{"flow":SAMPLE.model_dump(),"original":identifier,
                               "material":{"text":"佳尔灵领料示例。纸面工单号去尾缀查询，沿用默认数量，选择单春飞，保存提交审核。库存不足则跳过。","images":[]}})
        return {"id":identifier,"flow":SAMPLE}

    @router.post("/drafts/{identifier}/revise", dependencies=[Depends(discover_access)])
    def revise(identifier: str, notes: str = Form(default="",max_length=2000), run_id: str = Form(default=""),
               evidence: UploadFile | None = File(default=None), keep_prefix: int = Form(default=0,ge=0,le=44)):
        previous = get(identifier,"draft")
        if previous.get("runtime_profile"):
            raise HTTPException(409, "已核验的目标执行步骤固定，请上传变更后的 SOP 创建新草稿")
        screenshot = None
        if run_id:
            run = get(run_id,"run")
            if run.get("source") != identifier or run.get("kind") != "trial":
                raise HTTPException(409,"试跑不属于该草稿")
            result, events = run.get("result"), run.get("events", [])
            if run.get("status") != "finished" or not isinstance(result, dict) or not isinstance(events, list):
                raise HTTPException(409,"试跑尚未形成可用于修订的完整结果")
            screenshot = run.get("screenshot")
            report = {"result": {k:v for k,v in result.items() if k != "files"},
                      "recent_steps": events[-5:]}
            notes += "\n运行反馈 " + json.dumps(report,ensure_ascii=False)[:4000]
        if evidence is not None:
            if evidence.content_type not in {"image/png","image/jpeg"}:
                raise HTTPException(422,"失败截图仅支持 PNG 或 JPEG")
            screenshot = image_url(upload_bytes(evidence, 4_000_000), evidence.content_type)
        if keep_prefix >= len(previous["flow"]["steps"]):
            raise HTTPException(422,"保留步数必须小于原草稿步骤数")
        reserve_budget(previous["original"], single=True)
        target_id = previous.get("target_id", "default")
        from app.platform.admin.enforcement import check_resource
        check_resource("tool", "automation-target:" + target_id)
        rules = checked(lambda: target_policy(target_id))
        with automation_usage.draft_operation(use_id=previous.get("usage_id"), phase="revise"):
            flow = checked(lambda: generate(previous["material"], notes, previous["flow"], screenshot, keep_prefix,
                                           **({"target_controls": rules.model_dump(mode="json")} if rules else {})))
        revision = uuid4().hex
        candidate = {**previous,"flow":flow.model_dump(),"revision_source":identifier}
        # Notes alone do not re-use a trial selected for a prior revision.
        if run_id:
            candidate["revision_run"] = run_id
        else:
            candidate.pop("revision_run", None)
        put(revision,"draft",candidate)
        return {"id":revision,"flow":flow}

    @router.post("/drafts/{identifier}/bindings", dependencies=[Depends(discover_access)])
    def bind_draft(identifier: str, table: Bindings):
        previous = get(identifier,"draft")
        if previous.get("runtime_profile"):
            raise HTTPException(409, "该目标已有固定控件绑定")
        flow = Workflow.model_validate(previous["flow"])
        indexes = set(table.steps) | set(table.exact_steps)
        if not indexes or not indexes <= set(range(1,len(flow.steps)+1)):
            raise HTTPException(422,"绑定步号无效")
        for n in table.steps:
            if flow.steps[n-1].action not in {"click","write","fill","read","assert","collect_table","check_rows"}:
                raise HTTPException(422,"该步骤不支持控件定位")
        for n in table.exact_steps:
            if flow.steps[n-1].action not in {"assert","click"}:
                raise HTTPException(422,"只支持精确文本校验或选择")
        actions = {str(n):(f"分页下一页按钮 {flow.steps[n-1].next_label}，表格 {flow.steps[n-1].target}" if flow.steps[n-1].action in {"collect_table","check_rows"} else f"{flow.steps[n-1].action} {flow.steps[n-1].target}") for n in table.steps}
        if actions:
            reserve_budget(previous["original"], single=True)
        chosen = checked(lambda: select_controls(table.controls, actions, table.context)) if actions else {}
        raw = flow.model_dump()
        for n in table.steps:
            step = raw["steps"][n-1]
            key = "next_control_id" if step["action"] in {"collect_table", "check_rows"} else "control_id"
            step[key] = chosen[str(n)]
            if n in table.expect_fields:
                raw["steps"][n-1]["field"] = table.expect_fields[n]
        for n,field in table.exact_steps.items():
            raw["steps"][n-1].update(exact_text=True,field=field,control_id=None)
        validated = checked(lambda: Workflow.model_validate(raw))
        revision = uuid4().hex
        candidate = {**previous,"flow":validated.model_dump(),"revision_source":identifier}
        candidate.pop("revision_run", None)  # Rebinding controls does not use the parent's evidence.
        put(revision,"draft",candidate)
        return {"id":revision,"flow":validated}

    @router.post("/recognize", dependencies=[Depends(discover_access)])
    def read_image(file: UploadFile = File(...), usage_key: str | None = Header(default=None, alias="X-Workshop-Usage")):
        if file.content_type not in {"image/png","image/jpeg"}:
            raise HTTPException(422,"图片仅支持 PNG 或 JPEG")
        with automation_usage.draft_operation(automation_usage.valid_key(usage_key) or uuid4().hex, phase="recognize"):
            paper = checked(lambda: recognize(image_url(upload_bytes(file,4_000_000),file.content_type)))
        return {"paperOrder":paper, "order":checked(lambda:order_number(paper))}

    def start(identifier, flow, inputs, kind, ownership, target_id, item, *, jialing_environment=None):
        from app.platform.admin.enforcement import launch_snapshot
        scope, release = launch_snapshot("automation")
        if release and kind == "run" and release["native_ref"] != identifier:
            raise HTTPException(404)
        if not inputs.simulate and not inputs.preview and flow.input == "u9_dispatch":
            uploaded = _uploaded_native(item) if kind == "trial" else historical_native_app(identifier, item)
            if uploaded:
                raise HTTPException(409, _HISTORICAL_SOP_NATIVE)
        if inputs.scenario not in {"normal","shortage"} or inputs.expected not in {"completed","skipped"}:
            raise HTTPException(422,"未知试跑预期")
        if inputs.image and not inputs.image.startswith(("data:image/png;base64,","data:image/jpeg;base64,")):
            raise HTTPException(422,"图片须使用 PNG 或 JPEG data URL")
        from app.platform.admin.enforcement import check_resource
        policy = None
        configuration, site_revision = None, None
        if not inputs.simulate:
            check_resource("tool", "automation-target:" + target_id)
            configuration = managed_site(target_id)
            if configuration is not None:
                from app.platform.admin.automation_sites import ready, settings
                if not ready(configuration):
                    raise HTTPException(403, "站点尚未通过当前配置的连接测试")
                site_revision = configuration["revision"]
                if kind == "run" and item.get("site_revision") != site_revision:
                    raise HTTPException(409, "站点账号或配置已变更，请重新试跑并发布")
                environment, policy = checked(lambda: settings(configuration))
        if not inputs.simulate and not jialing_environment and write_steps(flow.steps):
            if configuration is None:
                policy = checked(lambda: verified_write.configured_policy(target_id))
            if item.get("write_policy_digest") and (not policy or policy.digest != item["write_policy_digest"]):
                raise HTTPException(409, "目标执行策略已变更，请重新核对并发布")
            if policy:
                if not inputs.preview and not inputs.confirm_write:
                    raise HTTPException(409, "请确认本次将实际写入目标业务单据")
                flow = checked(lambda: policy.execution_plan(flow))
        if (item.get("verified_live_only") and not inputs.simulate and not inputs.preview
                and write_steps(flow.steps) and not policy):
            raise HTTPException(409, "此草稿尚无目标系统的受信操作规则，可先模拟或只读核对")
        offline = jialing_environment is not None or policy is not None
        if configuration is None:
            environment = None if inputs.simulate else jialing_environment or checked(
                lambda: browser_env(target_id, include_model=False) if policy else browser_env(target_id))
        elif not write_steps(flow.steps):
            flow = checked(lambda: policy.execution_plan(flow))
        deterministic = jialing_environment is not None
        if environment and not inputs.preview and requires_ai_act(flow.steps) and environment.get("AUTOMATION_ALLOW_AI_ACT") != "true":
            raise HTTPException(409,"多步规划需要显式启用")
        if environment and not inputs.preview and write_steps(flow.steps) and environment.get("TARGET_ALLOW_WRITES") != "true":
            raise HTTPException(409,"目标系统尚未启用业务单据写入")
        if not run_slots.acquire(blocking=False):
            raise HTTPException(409,f"自动化并发已满（{max_concurrent_runs} 个），请等待任务结束")
        try:
            reserved = reserve_budget(ownership) if environment and not offline else 0
        except BaseException:
            run_slots.release()
            raise
        run_id = uuid4().hex
        completion = RunCompletion()
        job = {"output_title":flow.title,"started_at":datetime.now(timezone.utc).timestamp(),"source":identifier,"mode":"preview" if inputs.preview else "simulation" if inputs.simulate else "live",
               "kind":kind,"expected":inputs.expected,"status":"running","events":[],"target_id":target_id,"process_id":os.getpid()}
        meter = automation_usage.start_run(run_id, kind, identifier, item, inputs.usage_key,
                                           title=flow.title, mode=job["mode"])
        if meter:
            job["usage_id"] = meter.use_id

        if deterministic:
            job["flow_version"] = jialing_execution.VERSION
            job["profile_binding"] = jialing_execution.binding(jialing_environment)
        elif identifier == jialing_builtin.APP_ID:
            job["flow_version"] = jialing_builtin.VERSION
        if policy:
            job["write_policy_digest"] = policy.digest
        if site_revision is not None:
            job["site_revision"] = site_revision

        preview_controls = frozenset(x.strip() for x in (environment or {}).get("TARGET_PREVIEW_CONTROLS","").split(",") if x.strip())

        if scope:
            job["governance_department"] = scope
        if release:
            job["governance_release"] = release

        def check_run_access():
            try:
                check_execution_scope()
                if environment:
                    check_resource("tool", "automation-target:" + target_id)
                if site_revision is not None and managed_site(target_id)["revision"] != site_revision:
                    raise HTTPException(409)
            except HTTPException:
                raise RuntimeError("运行授权已变更") from None

        def write_key(reference):
            url = environment.get("TARGET_URL")
            target = jialing_execution.target_scope(url) if offline else url
            return json.dumps([target, "target:" + target_id if offline else ownership, reference.strip().upper()])

        def progress(event):
            check_run_access()
            if event.get("intent") and not inputs.simulate:
                reference = event.get("reference") or event.get("item_key") or event.get("paperOrder")
                if reference and not any(x.get("intent") and
                   (x.get("reference") or x.get("item_key") or x.get("paperOrder"))==reference for x in job["events"]):
                    with closing(connect()) as db, db:
                        try:
                            db.execute("INSERT INTO writes VALUES(?,?)",(write_key(reference),run_id))
                        except sqlite3.IntegrityError:
                            # Record only that the guard blocked this attempt, never
                            # identify the original run or add a new write intent.
                            job["blocked_by_existing_write"] = True
                        else:
                            job["events"].append(event)
                        db.execute("UPDATE items SET payload=? WHERE id=? AND kind='run'",
                                   (json.dumps(job, ensure_ascii=False),run_id))
                    if job.get("blocked_by_existing_write"):
                        raise ValueError(_WRITE_ALREADY_RECORDED)
                    return
            job["events"].append(event)
            put(run_id,"run",job)

        def work():
            budget = {"limit": 40, "python": 0, "browser": 0}
            token = model_budget.set(budget)
            meter_token = workshop_usage.current_meter.set(meter)
            scope_token = execution_department.set(scope)
            execution = datetime.now(timezone.utc).timestamp()
            bridge_captured = inputs.simulate or deterministic
            try:
                if policy and job["mode"] == "live" and write_steps(flow.steps):
                    check_run_access()
                    reference = inputs.fields.get(flow.reference_field)
                    if reference:
                        # Fast path for recorded attempts. The unique insert still fences concurrent writers.
                        with closing(connect()) as db:
                            recorded = db.execute("SELECT 1 FROM writes WHERE scope=?", (write_key(reference),)).fetchone()
                        if recorded:
                            job["blocked_by_existing_write"] = True
                            job["result"] = {"status": "failed", "values": {}, "error": _WRITE_ALREADY_RECORDED}
                            return
                budget["limit"] = reserved if environment and not offline else int(os.environ.get("AUTOMATION_MODEL_REQUEST_LIMIT", "40"))
                if not offline and budget["limit"] < 1:
                    raise ValueError("模型预算必须为正整数")
                if inputs.simulate:
                    result = execute(flow,inputs.model_dump(),Simulation(inputs.scenario, inputs.fixtures),progress,writes=True,preview=inputs.preview,simulation=True)
                else:
                    with Browser(environment) as browser:
                        if deterministic:
                            result = jialing_execution.execute(
                                inputs.fields["paper_work_order_no"], browser, progress, preview=inputs.preview,
                                issuer=environment["TARGET_ISSUER"],
                            )
                        else:
                            result = execute(flow,inputs.model_dump(),browser,progress,writes=environment.get("TARGET_ALLOW_WRITES")=="true",preview=inputs.preview,require_reference=True,
                                             preview_controls=preview_controls,write_policy=policy)
                        job["result"] = result
                        job["model_requests"] = browser.model_requests
                        if meter and browser.model_requests:
                            try:
                                browser.call("usage_snapshot", "")
                            except RuntimeError:
                                pass
                        bridge_captured = bridge_captured or getattr(browser, "usage_captured", False)
                        if offline or result["status"] != "completed":
                            try:
                                job["screenshot"] = browser.call("screenshot","")
                                if inputs.auto_revise and inputs.preview:
                                    job["repair_controls"] = browser.call("inspect","")
                            except RuntimeError:
                                pass
                job["result"]=result
                if (inputs.auto_revise and inputs.preview and not inputs.simulate and kind == "trial"
                        and result["status"] == "failed" and job.get("screenshot")):
                    try:
                        previous = get(identifier, "draft")
                        feedback = json.dumps({"error":result.get("error"), "steps":job["events"][-5:]},
                                              ensure_ascii=False)[:4000]
                        last_step = next((event for event in reversed(job["events"])
                                          if event.get("step")), {})
                        index = last_step.get("step", 0) - 1
                        raw = previous["flow"]
                        step = raw["steps"][index] if 0 <= index < len(raw["steps"]) else {}
                        candidates = [control for control in job.get("repair_controls", [])
                                      if control.get("id") in preview_controls]
                        if not last_step.get("item") and step.get("control_id") and candidates:
                            choice = select_controls(candidates, {"1":step["target"]},feedback)
                            step["control_id"] = choice["1"]
                            revised = Workflow.model_validate(raw)
                        else:
                            revised = generate(previous["material"], feedback, raw, job["screenshot"])
                        revision = uuid4().hex
                        put(revision,"draft",{**previous,"flow":revised.model_dump(),
                                               "revision_source":identifier,"revision_run":run_id})
                        job["revision_id"] = revision
                    except (ValueError, RuntimeError) as error:
                        job["revision_error"] = str(error)
            except (ValueError, RuntimeError):
                if job["mode"] != "live" or (job.get("result") or {}).get("status") not in {"completed", "skipped"}:
                    job["result"] = {"status":"failed","values":{},"error":"执行器或目标系统未就绪"}
            except Exception:
                if job["mode"] != "live" or (job.get("result") or {}).get("status") not in {"completed", "skipped"}:
                    simulated_review = job["mode"] != "live" and any(e.get("intent") for e in job["events"])
                    job["result"] = {"status":"review" if simulated_review else "failed",
                                     "values":{},"error":"任务异常中止，请核对目标系统状态"}
            finally:
                model_budget.reset(token)
                workshop_usage.current_meter.reset(meter_token)
                execution_department.reset(scope_token)
                job["model_usage"] = budget
                job["model_requests"] = max(job.get("model_requests", 0), budget["browser"]) + budget["python"]
                job["status"]="finished"
                job["finished_at"] = datetime.now(timezone.utc).timestamp()
                try:
                    with closing(connect()) as db, db:
                        if reserved:
                            db.execute("UPDATE model_usage SET used=used-? WHERE owner=?",
                                       (max(0, reserved - job["model_requests"]), ownership))
                        if job["mode"] == "live" and (job.get("result") or {}).get("status") in {"failed", "review"}:
                            row = db.execute("SELECT payload FROM items WHERE id=? AND kind='run'", (run_id,)).fetchone()
                            # Never infer an external effect from an in-memory event
                            # whose intent transaction may not have committed.
                            recorded = bool(row and _recorded_possible_live_intent(json.loads(row[0])))
                            job["live_write_intent_recorded"] = recorded
                            if recorded:
                                job["result"].update(status="review", error=_WRITE_OUTCOME_UNKNOWN)
                            elif job.get("blocked_by_existing_write") is True:
                                job["result"].update(error=_WRITE_ALREADY_RECORDED)
                                if deterministic:
                                    job["result"]["status"] = "review"
                        db.execute("UPDATE items SET payload=? WHERE id=?",
                                   (json.dumps(job,ensure_ascii=False),run_id))
                    completion.publish()
                    automation_usage.finish_run(meter, job, run_id, execution, bridge_captured)
                finally:
                    completions.pop(run_id, None)
                    run_slots.release()

        try:
            completions[run_id] = completion
            put(run_id,"run",job)
            threading.Thread(target=copy_context().run,args=(work,),daemon=True).start()
        except BaseException:
            completions.pop(run_id, None)
            if reserved:
                release_budget(ownership, reserved)
            run_slots.release()
            raise
        return {"id":run_id,"status":"running"}

    @router.post("/drafts/{identifier}/trials")
    def trial(identifier: str, inputs: Inputs):
        current = get(identifier,"draft")
        if current.get("runtime_profile") == "jialing":
            discover_access()
            return run_jialing(identifier, inputs, "trial", current)
        return start(identifier,Workflow.model_validate(current["flow"]),inputs,"trial",current["original"],current.get("target_id","default"),current)

    def committed_completion(run_id, request):
        if platform_app is not None:
            from app.platform.admin.contracts import connection
            subject = current_principal()
            token = sha256(request.cookies.get(SESSION, "").encode()).hexdigest()
            with connection(subject.data_root) as db:
                if identify_session(db, token) != (subject.account, subject.principal_id, subject.role):
                    raise HTTPException(401, "请登录账号。")
        job = get(run_id, "run")
        item_access(run_id, job)
        return job.get("status") == "finished"

    @router.get("/runs/{run_id}/completion")
    async def run_completion(run_id: str, request: Request, response: Response):
        signal = completions.get(run_id)
        finished = await run_in_threadpool(committed_completion, run_id, request)
        if not finished and signal is not None:
            await signal.wait()
            finished = await run_in_threadpool(committed_completion, run_id, request)
        response.headers["Cache-Control"] = "no-store"
        return {"finished": finished}

    @router.get("/runs/{run_id}")
    def run(run_id: str, version_key: str | None = None):
        job = get(run_id,"run")
        item_access(run_id, job, version_key=version_key)
        if not job.get("usage_id"):
            if historical_id := automation_usage.historical_run(job, run_id):
                job["usage_id"] = historical_id
        if recovery := _recovery_status(job):
            job["recovery"] = recovery
        job.pop("profile_binding", None)
        job.pop("write_policy_digest", None)
        job.pop("live_write_intent_recorded", None)
        job.pop("blocked_by_existing_write", None)
        job["ledger_available"] = ledger_allowed(run_id, job)
        if isinstance(job.get("result"), dict):
            files = job["result"].get("files", {})
            files = files if isinstance(files, dict) else {}
            job["result"]["files"] = [field for field, encoded in files.items()
                                      if FIELD.fullmatch(field) and file_bytes(encoded)
                                      and (job.get("kind") != "run" or
                                           permitted(artifact_access, run_id, "attachment", field, "read"))]
        return job

    def attachment(job, detail=None):
        from urllib.parse import quote
        from app.platform.files import output_name
        title = job.get("output_title") or get(job["source"], "app" if job["kind"]=="run" else "draft")["flow"]["title"]
        name = output_name(title, ".xlsx", job.get("started_at"), detail)
        return {"Content-Disposition":"attachment; filename*=UTF-8''" + quote(name)}

    @router.get("/runs/{run_id}/files/{field}")
    def retrieved_file(run_id: str, field: str, version_key: str | None = None):
        if not FIELD.fullmatch(field):
            raise HTTPException(404,"文件不存在")
        job = get(run_id,"run")
        item_access(run_id, job, "download", version_key)
        if job.get("kind") == "run":
            if job.get("status") != "finished":
                raise HTTPException(409, "任务正在运行")
            artifact_access(run_id, "attachment", field, "download")
        result = job.get("result") or {}
        files = result.get("files") or {}
        if not isinstance(files, dict) or field not in files:
            raise HTTPException(404,"文件不存在")
        data = file_bytes(files[field])
        if not data:
            raise HTTPException(409,"文件内容不可用")
        return Response(data,media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={**attachment(job, field), "Cache-Control":"no-store"})

    @router.get("/runs/{run_id}/ledger")
    def download(run_id: str, version_key: str | None = None):
        job = get(run_id,"run")
        item_access(run_id, job, "download", version_key)
        if job.get("kind") == "run":
            artifact_access(run_id, "ledger", "ledger", "download")
        if job["status"]!="finished" or not ledger_ready(job.get("result")):
            raise HTTPException(409,"任务正在运行")
        data = ledger(job["result"], mode=job.get("mode"))
        if job.get("usage_id"):
            from app.platform.authorization import session_principal
            if subject := session_principal.get():
                workshop_usage.write(subject.data_root, workshop_usage.note_browser, job["usage_id"], "downloaded")
        return Response(data,media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={**attachment(job), "Cache-Control":"no-store"})

    @router.post("/drafts/{identifier}/publish", dependencies=[Depends(discover_access)])
    def publish(identifier: str, trial_id: str, confirmed: bool = False):
        draft_item = get(identifier,"draft")
        if draft_item.get("account") not in (None,account_name.get()):
            raise HTTPException(403,"只有流程创建账号可发布此版本。")
        job = get(trial_id,"run")
        if not confirmed or job.get("source") != identifier or job.get("kind") != "trial" or not publishable_trial(job, draft_item["flow"]):
            raise HTTPException(409,"请选择本版本实机试跑且结果符合预期，核对后再发布")
        if _uploaded_native(draft_item):
            raise HTTPException(409, _HISTORICAL_SOP_NATIVE)
        target_id = draft_item.get("target_id", "default")
        if job["mode"] != "simulation":
            from app.platform.admin.enforcement import check_resource
            check_resource("tool", "automation-target:" + target_id)
            stored = managed_site(target_id)
            if stored and stored["revision"] != job.get("site_revision"):
                raise HTTPException(409, "试跑后的站点账号或配置已变更，请重新试跑")
        if policy_digest := job.get("write_policy_digest"):
            policy = checked(lambda: target_policy(target_id))
            if not policy or policy.digest != policy_digest:
                raise HTTPException(409, "本版试跑后的目标回执策略已变更，请重新核对")
        app_id = "published-" + identifier
        payload = {"flow": draft_item["flow"], "mode": job["mode"], "trial": trial_id,
                   "ownership": draft_item["original"], "target_id": draft_item.get("target_id", "default")}
        if draft_item.get("verified_live_only"):
            payload["verified_live_only"] = True
        if policy_digest:
            payload["write_policy_digest"] = policy_digest
        if "site_revision" in job:
            payload["site_revision"] = job["site_revision"]
        if draft_item.get("runtime_profile") == "jialing":
            configured = jialing_target()
            if not configured or job.get("profile_binding") != jialing_execution.binding(configured):
                raise HTTPException(409, "佳尔灵试跑的目标配置已变化，请重新核对")
            payload.update(runtime_profile="jialing", profile_binding=job["profile_binding"])
        if account := account_name.get():
            payload["account"] = account
        with closing(connect()) as db, db:
            inserted = db.execute("""INSERT INTO items(id,kind,payload) VALUES(?,'app',?)
                ON CONFLICT(id) DO NOTHING""", (app_id, json.dumps(payload, ensure_ascii=False)))
            if not inserted.rowcount:
                current = db.execute("SELECT kind,payload FROM items WHERE id=?", (app_id,)).fetchone()
                try:
                    equivalent = (current is not None and current[0] == "app"
                                  and json.dumps(json.loads(current[1]), sort_keys=True)
                                  == json.dumps(payload, sort_keys=True))
                except (ValueError, TypeError, RecursionError):
                    equivalent = False
                if not equivalent:
                    raise HTTPException(409, "此版本已固定发布依据，请创建新候选并试跑后发布。")
        automation_usage.mark_published(draft_item, app_id, draft_item["flow"]["title"])
        return {"id":app_id,"title":draft_item["flow"]["title"],"mode":job["mode"]}

    @router.get("/apps/{identifier}")
    def app_detail(identifier: str):
        discover_access()
        from app.platform.admin.enforcement import gate
        release = gate("automation")
        if release and release["native_ref"] != identifier:
            raise HTTPException(404)
        item = get(identifier, "app")
        # Only strictly read-only DSL primitives qualify for one-click real
        # execution. Click/select/press/fill and dynamic actions can submit
        # a form on some pages, so keep the explicit mode choice for them.
        safe_actions = {"read", "wait", "assert", "stop_if", "download",
                        "verify_xlsx", "transform", "validate_text", "compare_fields"}
        definition = Workflow.model_validate(item["flow"])
        direct = (item["mode"] == "live" and definition.input == "fields"
                  and not definition.image_fields
                  and all(step.action in safe_actions for step in definition.steps))
        detail = {"id": identifier, "flow": item["flow"], "mode": item["mode"], "direct_readonly": direct}
        if identifier == jialing_builtin.APP_ID:
            detail.update(jialing_metadata(item, jialing_target(), builtin=True))
        elif item.get("runtime_profile") == "jialing":
            detail.update(jialing_metadata(item, jialing_target()))
        return detail

    @router.get("/apps/{identifier}/runs")
    def app_runs(identifier: str):
        if formal_history_withdrawn():
            raise HTTPException(404)
        get(identifier, "app")
        with closing(connect()) as db:
            rows = db.execute("""
                SELECT id, json_extract(payload,'$.mode'), json_extract(payload,'$.status'),
                       json_extract(payload,'$.result.status'),
                       json_type(payload,'$.blocked_by_existing_write')='true'
                FROM items
                WHERE kind='run' AND json_extract(payload,'$.kind')='run'
                  AND json_extract(payload,'$.source')=? AND json_extract(payload,'$.account') IS ?
                ORDER BY rowid DESC
            """, (identifier,account_name.get())).fetchall()
        runs = [{"id": key, "mode": mode, "status": status,
                 "outcome": display_outcome(status, outcome, blocked == 1)}
                for key, mode, status, outcome, blocked in rows if permitted(history_access, key, status, grant_checked=True)]
        if not runs:
            discover_access()
        return {"runs": runs}

    @router.post("/apps/{identifier}/runs")
    def launch(identifier: str, inputs: Inputs):
        item=get(identifier,"app")
        definition = Workflow.model_validate(item["flow"])
        if identifier != jialing_builtin.APP_ID and item.get("runtime_profile") != "jialing":
            if item["mode"] == "simulation" and not inputs.simulate:
                raise HTTPException(409, "模拟发布的应用仅可模拟运行")
            return start(identifier, definition, inputs, "run", item["ownership"], item.get("target_id", "default"), item)

        discover_access()
        return run_jialing(identifier, inputs, "run", item)

    def run_jialing(identifier, inputs, kind, item):
        if inputs.auto_revise or inputs.image or (inputs.preview and inputs.simulate):
            raise HTTPException(409, "佳尔灵固定流程请按所选运行方式输入生产订单号")
        if not inputs.simulate:
            if kind == "run" and item.get("mode") == "preview" and not inputs.preview:
                raise HTTPException(409, "此版本只通过原单回查核验。请完成实机写入试跑后另行发布。")
            configured = jialing_target()
            if not configured:
                raise HTTPException(409, "佳尔灵 U9 实机目标尚未配置")
            if item.get("profile_binding") and item["profile_binding"] != jialing_execution.binding(configured):
                raise HTTPException(409, "已发布版本的目标配置已变更，请重新核对")
            if not inputs.preview and (configured.get("TARGET_ALLOW_WRITES") != "true" or not inputs.confirm_write):
                raise HTTPException(409, "请确认生产订单及本次领料未重复处理，并授权写入")
        raw = inputs.fields.get("paper_work_order_no", "").strip().upper()
        order = checked(lambda: order_number(raw))
        inputs = inputs.model_copy(update={"fields": {"paper_work_order_no": raw}})
        ownership = item.get("ownership") or item["original"]
        if not inputs.simulate:
            return start(identifier, jialing_builtin.FLOW, inputs, kind, ownership, jialing_execution.TARGET, item,
                         jialing_environment=configured)
        selected = jialing_builtin.SCENARIOS.get(inputs.scenario)
        if selected is None:
            raise HTTPException(422, "请选择支持的模拟场景")
        audit, stock = selected
        inputs = inputs.model_copy(update={
            "scenario": "normal",
            "fixtures": {"found_order_no": order, "order_audit_status": audit, "stock_status": stock},
        })
        return start(identifier, jialing_builtin.FLOW, inputs, kind, ownership, "default", item)

    def directory():
        if formal_history_withdrawn():
            return []
        with closing(connect()) as db:
            db.create_function("valid_attachment", 1, lambda value: file_bytes(value) is not None)
            rows = db.execute("""
                SELECT r.id, COALESCE(json_extract(r.payload, '$.output_title'),
                                      json_extract(a.payload, '$.flow.title'), '自动化运行'),
                       json_extract(r.payload, '$.started_at'), json_extract(r.payload, '$.status'),
                       json_extract(r.payload, '$.result.status'),
                       (SELECT json_group_array(key) FROM json_each(r.payload, '$.result.files')
                        WHERE valid_attachment(value)),
                       json_remove(json_extract(r.payload, '$.result'), '$.files'),
                       json_type(r.payload, '$.blocked_by_existing_write')='true'
                FROM items AS r JOIN items AS a
                  ON a.id = json_extract(r.payload, '$.source') AND a.kind = 'app'
                WHERE r.kind = 'run' AND json_extract(r.payload, '$.kind') = 'run'
                  AND json_extract(r.payload, '$.account') = ?
                ORDER BY r.rowid DESC
            """, (account_name.get(),)).fetchall()
        labels = {"completed":"已完成", "failed":"失败", "skipped":"已跳过", "review":"待核对",
                  "previewed":"只读核对完成", "eligible":"可执行"}
        tasks = []
        for identifier, title, started, status, outcome, fields, ledger_result, blocked in rows:
            if not permitted(history_access, identifier, status, grant_checked=True):
                continue
            item = {"id":identifier, "message":title, "started_at":started,
                    "status":"运行中" if status == "running" else
                    labels.get(display_outcome(status, outcome, blocked == 1), "待核对")}
            if status == "finished" and outcome:
                base = f"/api/automation/runs/{identifier}"
                if (ledger_ready(json.loads(ledger_result)) and permitted(history_access, identifier, status, "download", grant_checked=True)
                        and permitted(artifact_access, identifier, "ledger", "ledger", "download")):
                    item["download"] = base + "/ledger"
                item["artifacts"] = [{"label":field, "url":base + "/files/" + field}
                                     for field in json.loads(fields)
                                     if isinstance(field, str) and FIELD.fullmatch(field)
                                     and permitted(history_access, identifier, status, "download", grant_checked=True)
                                     and permitted(artifact_access, identifier, "attachment", field, "download")]
            tasks.append(item)
        return tasks

    def ledger_allowed(run_id, job=None):
        if job is None:
            job = get(run_id, "run")
        if not permitted(item_access, run_id, job, "download") or not ledger_ready(job.get("result")):
            return False
        return job.get("status") == "finished" and (
            job.get("kind") != "run" or permitted(artifact_access, run_id, "ledger", "ledger", "download"))

    if chat_tools is not None:
        chat_tools.update(ledger_allowed=ledger_allowed, catalog=app_list, history=app_runs, launch=launch, status=run, detail=app_detail,
                          directory=directory)
    return router


def mount_web(app):
    app.mount("/automation",StaticFiles(directory=ROOT / "web",html=True),name="automation-workshop")

