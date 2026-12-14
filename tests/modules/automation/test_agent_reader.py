from contextlib import closing
from hashlib import sha256
import json
import sqlite3

import pytest
from fastapi import HTTPException
from app.main import create_app
from app.modules.automation import register_automation
from tests.authenticated_client import AuthenticatedClient


@pytest.fixture
def native(tmp_path):
    app = create_app(data_root=tmp_path, modules=[register_automation])
    with AuthenticatedClient(app) as client:
        name = client.get("/api/account/me").json()["username"]
        with closing(sqlite3.connect(tmp_path / "workspace" / "sessions.sqlite3")) as db:
            owner = db.execute("SELECT owner FROM accounts WHERE name=?", (name,)).fetchone()[0]
        base = dict(account=name, source="published-a", kind="run", mode="simulation", status="finished",
                    output_title="Run", result={"status":"completed", "values":{}, "files":{"export":"aGVsbG8="}})
        with closing(sqlite3.connect(tmp_path / "automation" / "automation.db")) as db, db:
            db.execute("INSERT INTO items VALUES(?,?,?)", ("published-a","app",json.dumps({"flow":{"title":"Export"},"mode":"live"})))
            for key, change in [("a",{}),("trial",{"kind":"trial"}),("other",{"account":"other"}),
                                ("no-owner",{"account":None}),("orphan",{"source":"gone"}),
                                ("active",{"status":"running","result":None}),("corrupt",{"result":{"files":{"export":"??"}}})]:
                db.execute("INSERT INTO items VALUES(?,?,?)", (key, "run", json.dumps({**base, **change})))
        yield app, client, owner, tmp_path


def test_reader_projects_verified_terminal_evidence_and_no_fake_flow_version(native):
    from app.modules.automation.agent_reader import Reader
    app, client, owner, root = native
    tasks = {task.key.native_id:task for task in Reader(root).observe(owner)}
    assert not ({"other", "trial", "no-owner"} & tasks.keys())
    assert tasks.get("orphan") is None or tasks["orphan"].owner_ref is None
    assert tasks["active"].current_version_key is None and not tasks["active"].versions
    task = tasks["a"]
    assert task.key.native_scope == owner and task.key.native_kind == "formal_run"
    assert task.original_agent_version is None and task.parent_ref == "published-a"
    assert task.current_version_key == "final:a" and task.state == "succeeded"
    version = task.select_version("final:a")
    assert version.summary["mode"] == "simulation" and version.summary["outcome"] == "completed"
    ledger, attachment = sorted(version.artifacts, key=lambda f:f.kind, reverse=True)
    assert ledger.kind == "ledger" and ledger.availability == "not_materialized" and ledger.sha256 is None
    assert attachment.kind == "attachment" and attachment.native_artifact_ref == "export"
    assert attachment.sha256 == sha256(b"hello").hexdigest() and attachment.size == 5
    assert attachment.availability == "available" and attachment.binding_digest
    assert not any(x.availability == "available" for x in tasks["corrupt"].versions[0].artifacts)
    assert "aGVsbG8" not in task.model_dump_json()


def test_native_history_rechecks_scope_version_and_per_file_authorization(native):
    app, client, owner, root = native
    policy = root / "workspace" / "agent-read-policy.json"
    policy.write_text("{}", encoding="utf8")
    prefix = "/api/automation"
    assert client.get(prefix + "/apps").status_code == 404
    assert client.get(prefix + "/apps/published-a").status_code == 404
    assert client.get(prefix + "/runs/a").status_code == 200
    assert client.get(prefix + "/runs/a?version_key=final:missing").status_code == 404
    def denied(agent, native_kind, native_id, version_key, kind, ref, action):
        if (native_kind, native_id, version_key, kind, ref) == ("formal_run", "a", "final:a", "attachment", "export"):
            raise HTTPException(404)
    app.state.g1_artifact_access = denied
    assert client.get(prefix + "/runs/a/files/export").status_code == 404
    assert client.get(prefix + "/runs/a").json()["result"]["files"] == []
    assert client.get(prefix + "/runs/a/ledger").status_code == 200
    policy.write_text(json.dumps({"revocations":[{"principal_id":owner, "agent_id":"automation","resource_id":"a",
                                                    "business_version":"final:a","action":"read"}]}), encoding="utf8")
    for endpoint in ("/runs/a","/runs/a/ledger","/runs/a/files/export"):
        assert client.get(prefix+endpoint).status_code == 404
    ids = [r["id"] for r in client.get(prefix + "/apps/published-a/runs").json()["runs"]]
    assert "a" not in ids
    ids = [r["id"] for r in client.get("/api/workspace/task-directory").json()["tasks"]]
    assert "a" not in ids


def test_broken_optional_artifact_keeps_both_directories_and_direct_download_fails(native):
    app, client, owner, root = native
    with closing(sqlite3.connect(root / "automation" / "automation.db")) as db, db:
        db.execute("""UPDATE items SET payload=json_set(payload,'$.result.status','completed')
                      WHERE id='corrupt'""")
    # Before the first platform scan, the same native evidence must give the same decision.
    before = client.get("/api/workspace/task-directory")
    assert before.status_code == 200
    original = next(row for row in before.json()["tasks"] if row["id"] == "corrupt")
    assert "download" not in original and not original["artifacts"]
    assert client.get("/api/automation/runs/corrupt/files/export").status_code == 409
    assert client.get("/api/v1/tasks").status_code == 200
    detail = client.get("/api/automation/runs/corrupt")
    assert detail.status_code == 200
    assert detail.json()["result"]["files"] == []
    directory = client.get("/api/workspace/task-directory")
    assert directory.status_code == 200
    rows = {row["id"]:row for row in directory.json()["tasks"]}
    assert "download" not in rows["corrupt"] and not rows["corrupt"]["artifacts"]
    assert rows["a"]["download"] and rows["a"]["artifacts"]
    for suffix in ("/files/export", "/ledger"):
        assert client.get("/api/automation/runs/corrupt" + suffix).status_code == 409


def test_interrupted_job_state_comes_from_worker_liveness_or_native_recovery_record(native):
    import os
    import subprocess
    import sys
    from app.modules.automation.agent_reader import Reader
    app, client, owner, root = native
    with subprocess.Popen([sys.executable, "-c", "pass"]) as ended:
        ended.wait(timeout=10)
    rows = {"active": {"status":"running", "process_id":os.getpid()},
            "stale": {"status":"running", "process_id":ended.pid},
            "recovered-read": {"status":"finished","result":{"status":"failed","error":"任务中断，可重新试跑"}},
            "recovered-write": {"status":"finished","result":{"status":"review","error":"任务中断，需核对目标系统写入状态"}}}
    with closing(sqlite3.connect(root / "automation" / "automation.db")) as db, db:
        (raw,) = db.execute("SELECT payload FROM items WHERE id='active'").fetchone()
        for key, changes in rows.items():
            db.execute("INSERT OR REPLACE INTO items VALUES(?,?,?)", (key,"run",json.dumps({**json.loads(raw), **changes})))
    tasks = {task.key.native_id:task for task in Reader(root).observe(owner)}
    assert tasks["active"].state == "running"
    for key in ("stale", "recovered-read", "recovered-write"):
        assert tasks[key].state == "interrupted"
    assert tasks["stale"].native_status == "running" and not tasks["stale"].versions
    assert tasks["recovered-write"].versions[0].summary["outcome"] == "review"
    with closing(sqlite3.connect(root / "automation" / "automation.db")) as db:
        assert db.execute("SELECT json_extract(payload,'$.status') FROM items WHERE id='stale'").fetchone() == ("running",)


def test_native_run_advertises_ledger_only_when_current_user_can_download_it(native):
    app, client, owner, root = native
    url = "/api/automation/runs/"
    assert client.get(url + "a").json()["ledger_available"] is True
    assert client.get(url + "corrupt").json()["ledger_available"] is False
    assert client.get(url + "active").json()["ledger_available"] is False
    (root/"workspace"/"agent-read-policy.json").write_text(json.dumps({"revocations":[
        {"principal_id":owner, "agent_id":"automation", "resource_id":"ledger",
         "business_version":"final:a", "action":"download"}]}), encoding="utf8")
    assert client.get(url + "a").json()["ledger_available"] is False
    assert client.get(url + "a/ledger").status_code == 403


def test_duplicate_write_requires_review_in_existing_owner_histories(native):
    from app.modules.automation.agent_reader import Reader
    from types import SimpleNamespace

    app, client, owner, root = native
    with closing(sqlite3.connect(root / "automation" / "automation.db")) as db, db:
        baseline, = db.execute("SELECT payload FROM items WHERE id='a'").fetchone()
        account = json.loads(baseline)["account"]
        for key, duplicate, run_account in [
            ("duplicate", True, account), ("ordinary", False, account),
            ("foreign-duplicate", True, "foreign"), ("not-a-boolean", "true", account),
        ]:
            payload = {**json.loads(baseline), "account": run_account, "mode": "live",
                       "blocked_by_existing_write": duplicate, "result": {"status": "failed"}}
            db.execute("INSERT INTO items VALUES(?,'run',?)", (key, json.dumps(payload)))

    prefix = "/api/automation"
    detail = client.get(prefix + "/runs/duplicate").raise_for_status().json()
    assert detail["result"]["status"] == "failed"
    assert detail["recovery"]["reason_code"] == "LIVE_WRITE_ALREADY_RECORDED"
    assert "blocked_by_existing_write" not in detail

    native_history = client.get(prefix + "/apps/published-a/runs").raise_for_status().json()["runs"]
    workspace = client.get("/api/workspace/task-directory").raise_for_status().json()["tasks"]
    for rows, field, review, fail in ((native_history, "outcome", "review", "failed"),
                                      (workspace, "status", "待核对", "失败")):
        projected = {row["id"]: row[field] for row in rows}
        assert projected["duplicate"] == review
        assert projected["ordinary"] == projected["not-a-boolean"] == fail
        assert "foreign-duplicate" not in projected

    tasks = {row.key.native_id: row for row in Reader(root).observe(owner)}
    assert "foreign-duplicate" not in tasks
    assert tasks["duplicate"].state == "needs_review"
    assert tasks["duplicate"].versions[0].summary["outcome"] == "review"
    assert tasks["ordinary"].state == "failed"
    binding = SimpleNamespace(key=tasks["duplicate"].key)
    reader = Reader(root)
    assert reader.inspect_status(binding, account, "published-a")[0] == "needs_review"
    assert reader.inspect_status(binding, "foreign", "published-a") is None

    policy = root / "workspace" / "agent-read-policy.json"
    policy.write_text(json.dumps({"revocations": [
        {"principal_id": owner, "agent_id": "automation", "resource_id": "duplicate",
         "business_version": "final:duplicate", "action": "read"}]}), encoding="utf8")
    assert client.get(prefix + "/runs/duplicate").status_code == 404
    for endpoint, key in ((prefix + "/apps/published-a/runs", "runs"), ("/api/workspace/task-directory", "tasks")):
        assert "duplicate" not in {row["id"] for row in client.get(endpoint).raise_for_status().json()[key]}
