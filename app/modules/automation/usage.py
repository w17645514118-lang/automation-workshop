"""Lifecycle measurements for native automation drafts and runs."""
from contextlib import contextmanager
from sqlite3 import Error
import re
from time import time
from uuid import uuid4

from app.platform import workshop_usage as usage
from app.platform.authorization import session_principal
from app.platform.workspace.agent_source import readonly_db


def valid_key(value):
    return value if isinstance(value, str) and re.fullmatch(r"[a-f0-9]{32}", value) else None


@contextmanager
def draft_operation(key=None, *, use_id=None, phase="generate"):
    subject = session_principal.get()
    if not subject:
        yield None
        return
    if not use_id and key:
        use_id = usage.begin_for(subject, "automation", key, "create", "server_action")
    if not use_id:
        yield None
        return
    meter = usage.Meter(subject.data_root, use_id, uuid4().hex, phase)
    stamp = time()
    usage.write(meter.root, usage.attempt, use_id, meter.attempt_key, phase, stamp)
    usage.write(meter.root, usage.update, use_id, input_at=stamp, queued_at=stamp,
                execution_at=stamp, status="running")
    succeeded = False
    try:
        with usage.metering(meter):
            yield meter
            succeeded = True
    finally:
        now = time()
        status = "succeeded" if succeeded else "failed"
        usage.write(meter.root, usage.finish_attempt, use_id, meter.attempt_key, now, status)
        usage.write(meter.root, usage.update, use_id, status="waiting" if succeeded else "failed", complete=True)


def start_run(run, kind, source, item, client_key, *, title, mode):
    subject = session_principal.get()
    if not subject:
        return None
    if kind == "trial":
        ident = item.get("usage_id")
        if not ident:
            ident = usage.begin_for(subject, "automation", source, "create", "server_action")
    else:
        ident = usage.begin_for(subject, "automation", valid_key(client_key) or run, "reuse", "server_action")
    if not ident:
        return None
    stamp = time()
    meter = usage.Meter(subject.data_root, ident, run, "trial" if kind == "trial" else "run")
    usage.write(meter.root, usage.attempt, ident, run, meter.phase, stamp)
    usage.write(meter.root, usage.update, ident, application=source, title=title, mode=mode,
                queued_at=stamp, status="running")
    return meter


def finish_run(meter, job, run, execution, bridge_captured):
    if not meter:
        return
    result = job.get("result") or {}
    outcome = result.get("status")
    values = result.get("values") or {}
    status = {"completed": "succeeded", "skipped": "skipped", "previewed": "succeeded",
              "eligible": "succeeded", "review": "needs_review"}.get(outcome, "failed")
    mode = job["mode"]
    intents = [event for event in job["events"] if event.get("intent")]
    if values.get("receipt_source") == "U9 原单回查":
        mode = "lookup"
    elif mode == "live" and not intents and job.get("blocked_by_existing_write") is not True:
        mode = "preview"
    if mode == "live" and outcome == "completed":
        if job.get("profile_binding"):
            verified = (values.get("receipt_source") == "本次 U9 审核回执" and values.get("order")
                        and values.get("slip") and values.get("state") and values.get("receipt"))
        else:
            verified = bool(intents and any(event.get("receipt") for event in job["events"]))
        if not verified:
            status = "needs_review"
    stamp = job["finished_at"]
    fields = {"status": status, "mode": mode, "execution_at": execution, "finished_at": stamp,
              "complete": bridge_captured}
    if job.get("flow_version"):
        fields["version"] = str(job["flow_version"])
    if (status in {"succeeded", "skipped", "needs_review"} and result.get("values")) or status == "succeeded":
        ref = "#draft/" + job["source"] + "/trial/" + run if job["kind"] == "trial" else "#run/" + run
        fields.update(ready_at=stamp, receipt_ref="/automation/" + ref)
    usage.write(meter.root, usage.finish_attempt, meter.use_id, run, stamp, status)
    usage.write(meter.root, usage.update, meter.use_id, **fields)


def mark_published(item, app_id, title):
    subject = session_principal.get()
    if subject and item.get("usage_id"):
        usage.write(subject.data_root, usage.update, item["usage_id"], published_at=time(), application=app_id, title=title)


def historical_run(job, run):
    """Read any existing usage record without creating one when viewing history."""
    subject = session_principal.get()
    if subject is None or job.get("account") != subject.account:
        return None
    try:
        with readonly_db(subject.data_root / "workspace" / "sessions.sqlite3") as db:
            return usage.find(db, subject.principal_id, "automation", "historical:" + run)
    except (Error, OSError):
        return None
