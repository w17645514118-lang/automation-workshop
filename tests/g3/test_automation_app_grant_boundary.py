"""Synthetic local governance over persisted automation history; no workflow launches."""
from contextlib import closing
import json
import sqlite3
from time import time
from uuid import uuid4

from app.modules.automation.workshop import Workflow
from app.platform.admin.security import bootstrap
from tests.authenticated_client import AuthenticatedClient
from tests.g3.test_native_same_build_workflow import _write
from tests.helpers.agent_histories import seed_histories


def _seed_publication(root, employee):
    """Persist only the synthetic shape of a verified publication and finished data."""
    flow = Workflow.model_validate({"title": "合成只读验证", "input": "fields", "fields": ["code"],
        "steps": [{"action": "validate_text", "target": "合成校验", "field": "code", "pattern": "^A$"}]}).model_dump(mode="json")
    with closing(sqlite3.connect(root / "automation/automation.db")) as db, db:
        run = json.loads(db.execute("SELECT payload FROM items WHERE id=?", (employee.run_id,)).fetchone()[0])
        ref = run["source"]
        draft = ref.removeprefix("published-")
        trial = uuid4().hex
        run["result"]["values"] = {"code": "A"}  # Enables synthetic XLSX ledger generation.
        db.execute("UPDATE items SET payload=? WHERE id=?", (json.dumps(run), employee.run_id))
        app = {"account": employee.account, "flow": flow, "mode": "live", "trial": trial,
               "ownership": draft, "target_id": "default"}
        db.execute("UPDATE items SET payload=? WHERE id=?", (json.dumps(app), ref))
        draft_row = {"account": employee.account, "flow": flow, "original": draft, "target_id": "default"}
        trial_row = {"account": employee.account, "source": draft, "kind": "trial", "mode": "live",
                     "status": "finished", "expected": "completed", "result": {"status": "completed"}}
        db.executemany("INSERT INTO items VALUES(?,?,?)", [
            (draft, "draft", json.dumps(draft_row)),
            (trial, "run", json.dumps(trial_row)),
        ])
    return ref, draft, trial


def test_automation_release_history_is_distinct_from_employee_application_withdrawal(tmp_path, monkeypatch):
    employee, other = seed_histories(tmp_path)
    app = employee.client.app
    root = app.state.identity_root
    reviewer = AuthenticatedClient(app)
    reviewer_name = reviewer.get("/api/account/me").json()["username"]
    bootstrap(root, reviewer_name, "synthetic-reviewer", int(time()) + 600)
    scope = employee.department
    _write(reviewer, "departments", department_id=scope, label="自动化隔离测试")
    _write(reviewer, "memberships", principal_id=employee.owner, department_id=scope)
    _write(reviewer, "delegations", scope=scope, principal_id=employee.owner, actions=["agents.apply"],
           not_before=int(time()), expires_at=int(time()) + 300)
    ref, draft, trial = _seed_publication(root, employee)

    def no_worker_launch(*_args, **_kwargs):
        raise AssertionError("denied API launched automation")

    # Independent local safety tripwires; the test never supplies a live target.
    monkeypatch.setattr("app.modules.automation.api.browser_env", no_worker_launch)
    monkeypatch.setattr("app.modules.automation.api.execute", no_worker_launch)

    client = employee.client
    application = _write(client, "applications", scope=scope, agent_id="automation", version="1", native_ref=ref)
    _write(reviewer, f"applications/{application['id']}/approve", 1, scope=scope)
    release = "releases/automation/"
    _write(reviewer, release + "publish", scope=scope, application_id=application["id"])
    entries = client.get("/api/v1/tasks?agent_id=automation").json()["items"]
    entry, = entries
    public_task = f"/api/v1/tasks/{entry['task_id']}"
    record = client.get(public_task).json()
    item, = (item for item in record["artifacts"] if item["kind"] == "attachment")
    public_attachment = f"{public_task}/artifacts/{item['artifact_id']}/download"
    public_args = {"version_key": record["version_key"]}
    native_task = f"/api/automation/runs/{employee.run_id}"
    native_attachment = native_task + "/files/export"
    native_ledger = native_task + "/ledger"
    native_app = f"/api/automation/apps/{ref}"
    app_history = native_app + "/runs"
    assert other.client.get(native_task).status_code == 404
    assert other.client.get(public_task).status_code == 404

    def observe():
        recent = client.get("/api/workspace/task-directory")
        visible = client.get("/api/v1/tasks?agent_id=automation")
        return {
            "native_task": client.get(native_task).status_code,
            "native_attachment": client.get(native_attachment).status_code,
            "native_ledger": client.get(native_ledger).status_code,
            "native_app_history": client.get(app_history).status_code,
            "unified_task": client.get(public_task).status_code,
            "unified_versions": client.get(public_task + "/versions").status_code,
            "unified_attachment": client.get(public_attachment, params=public_args, follow_redirects=False).status_code,
            "native_recent_contains": any(item["id"] == employee.run_id for item in recent.json()["tasks"]),
            "unified_list_contains": any(item["task_id"] == entry["task_id"] for item in visible.json()["items"]),
        }

    allowed = {"native_task": 200, "native_attachment": 200, "native_ledger": 200,
               "native_app_history": 200, "unified_task": 200, "unified_versions": 200,
               "unified_attachment": 307, "native_recent_contains": True, "unified_list_contains": True}
    assert observe() == allowed
    assert client.get(native_attachment).content == employee.export_bytes

    # Release withdrawal stops the launch and catalog but retains authorized history.
    _write(reviewer, release + "withdraw", 1, scope=scope)
    assert client.get("/api/automation/apps").status_code == 404
    rejected = client.post(app_history, json={"simulate": False})
    assert rejected.status_code == 404
    assert observe() == allowed
    _write(reviewer, release + "publish", 2, scope=scope, application_id=application["id"])

    # A single resource download denial does not erase readable metadata or the ledger.
    fallback = root / "workspace/agent-read-policy.json"
    fallback.write_text(json.dumps({"versions": [{"agent_id": "automation", "agent_version": "1",
        "authenticated": True}], "revocations": [{"principal_id": employee.owner, "agent_id": "automation",
        "resource_id": item["artifact_id"], "action": "download"}]}), encoding="utf-8")
    assert observe() == {**allowed, "native_attachment": 403, "unified_attachment": 403}
    fallback.unlink()

    # View both stable old result URLs and the related history paths using the same session.
    _write(reviewer, "app-grants", principal_id=employee.owner, department_id=scope,
           agent_id="automation", agent_version="1", enabled=False)
    assert client.get("/api/account/me").status_code == 200
    assert client.get("/api/automation/apps").status_code == 404
    assert client.post(app_history, json={"simulate": False}).status_code == 404
    assert client.post(f"/api/automation/drafts/{draft}/trials", json={"simulate": False}).status_code == 404
    observed = observe()
    # Draft-workflow routes are recorded separately from the formal-run acceptance.
    draft_status = {
        "draft_detail": client.get(f"/api/automation/drafts/{draft}").status_code,
        "private_trial": client.get(f"/api/automation/runs/{trial}").status_code,
    }
    print(f"APP-GRANT_FALSE formal={observed}; private authoring reads={draft_status}")
    expected = dict.fromkeys(allowed, 404)
    expected.update(native_recent_contains=False, unified_list_contains=False)
    assert observed == expected

    _write(reviewer, "app-grants", 1, principal_id=employee.owner, department_id=scope,
           agent_id="automation", agent_version="1", enabled=True)
    assert observe() == allowed
    assert client.get(native_attachment).content == employee.export_bytes
