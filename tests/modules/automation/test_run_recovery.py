"""Exercise the mounted automation API and native journal without a live target."""

from contextlib import closing, contextmanager
from pathlib import Path
import json
import socket
import sqlite3
import subprocess
import sys
from time import monotonic, sleep

import httpx

from tests.browser.m2_fixture import _fixture_env, _readiness


_PREFIX = "/api/automation"
_UNKNOWN = "LIVE_WRITE_OUTCOME_UNKNOWN"
_ALREADY_RECORDED = "LIVE_WRITE_ALREADY_RECORDED"
_EMPLOYEE = "RPA-RECOVERY-FIXTURE"
_OTHER_EMPLOYEE = "RPA-OTHER-FIXTURE"
_PASSWORD = "synthetic-automation-only"


def _serve(root, seed_accounts):
    import base64
    from io import BytesIO

    import uvicorn
    from openpyxl import Workbook

    from app.main import create_app
    from app.modules.automation import api, register_automation
    from app.platform.workspace.accounts import provision_employee

    def synthetic_xlsx():
        output = BytesIO()
        book = Workbook()
        book.active.append(["Synthetic evidence"])
        book.save(output)
        book.close()
        return base64.b64encode(output.getvalue()).decode("ascii")

    class LocalFaultDriver(api.Simulation):
        # The production workflow executes normally; this transport cannot
        # start a browser, contact any system, or execute a business write.
        model_requests = 0

        def __init__(self, environment):
            super().__init__("normal", {})
            self.cleanup_fault = False

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            if self.cleanup_fault:
                raise RuntimeError("synthetic cleanup fault")

        def call(self, action, target, value=None):
            if "MO-0000000006" in target:
                if action == "read" and "second slip fixture" in target:
                    return "LL-SIM-SECOND"
                if action == "classify_u9":
                    return {"approved": True, "slip": "LL-SIM-SECOND", "order": "MO-0000000006"}
            if "MO-0000000007" in target and action == "classify_u9":
                return {"shortage": True, "slip": "LL-SIM-001", "order": "MO-0000000007"}
            if "MO-0000000008" in target and action == "classify_u9":
                return {"approved": True, "slip": "LL-SIM-001", "order": "MO-0000000999"}
            if action == "download" and target == "synthetic unbound file":
                return synthetic_xlsx()
            if action == "write" and target == "synthetic lost acknowledgement":
                raise RuntimeError("synthetic diagnostic must not be exposed")
            if action == "web_table" and target == "synthetic rows":
                return [{"Document": "synthetic-child"}]
            if "MO-0000000001" in target:
                raise RuntimeError("synthetic prewrite error")
            if action == "write" and "MO-0000000002" in target:
                with (root / "synthetic-write-count").open("ab") as count:
                    count.write(b"1")
                self.cleanup_fault = True
                raise RuntimeError("synthetic receipt fault")
            if action == "classify_u9" and "MO-0000000003" in target:
                self.cleanup_fault = True  # Do not erase an already returned verification.
            return super().call(action, target, value)

    def no_external_environment(_target_id):
        return {"TARGET_URL": "synthetic-only/no-network", "TARGET_ALLOW_WRITES": "true"}

    api.browser_env = no_external_environment
    api.Browser = LocalFaultDriver
    app = create_app(data_root=root, modules=[register_automation])
    if seed_accounts:
        for employee in (_EMPLOYEE, _OTHER_EMPLOYEE):
            provision_employee(root, employee, employee, _PASSWORD)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        if port == 19167:
            raise RuntimeError("The old application is outside the test scope.")

        class Server(uvicorn.Server):
            async def startup(self, sockets=None):
                await super().startup(sockets=sockets)
                if self.started:
                    print(json.dumps({"port": port}), flush=True)

        Server(uvicorn.Config(app, port=port, log_level="error", access_log=False)).run(sockets=[listener])


@contextmanager
def _server(stage, root, *, seed_accounts=False):
    repo = Path(__file__).resolve().parents[3]
    command = [sys.executable, "-m", "tests.modules.automation.test_run_recovery", str(root)]
    if seed_accounts:
        command.append("--seed-accounts")
    with (stage / "automation.log").open("a", encoding="utf-8") as log:
        process = subprocess.Popen(
            command, cwd=repo, env=_fixture_env(stage), stdout=subprocess.PIPE, stderr=log, text=True,
        )
        try:
            yield _readiness(process), process.pid
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)
            process.stdout.close()


def _login(client, employee):
    client.post("/api/account/employee", json={"employee_id": employee, "full_name": employee,
        "legacy_username": employee, "legacy_password": _PASSWORD}).raise_for_status()
    assert client.get("/api/account/me").json()["role"] == "employee"


def _detail(client, key):
    return client.get(f"{_PREFIX}/runs/{key}").raise_for_status().json()


def _trial(client, draft, paper, *, simulate=False):
    run = client.post(f"{_PREFIX}/drafts/{draft}/trials", json={"paperOrder": paper, "simulate": simulate})
    key = run.raise_for_status().json()["id"]
    deadline = monotonic() + 10
    while monotonic() < deadline:
        observed = _detail(client, key)
        if observed["status"] == "finished":
            return key, observed
        sleep(.05)
    raise AssertionError("Synthetic automation trial did not finish.")


def test_worker_failure_after_durable_intent_and_restart_keep_read_only_recovery(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    db_path = data / "automation" / "automation.db"
    with _server(tmp_path, data, seed_accounts=True) as (url, exited_pid), httpx.Client(base_url=url, trust_env=False) as client:
        _login(client, _EMPLOYEE)
        draft = client.post(f"{_PREFIX}/sample").raise_for_status().json()["id"]
        _, prewrite = _trial(client, draft, "MO-0000000001")
        unknown_id, unknown = _trial(client, draft, "MO-0000000002")
        duplicate_id, duplicate = _trial(client, draft, "MO-0000000002")
        assert duplicate_id != unknown_id
        assert duplicate["result"]["status"] == "failed"
        assert duplicate["recovery"]["reason_code"] == _ALREADY_RECORDED
        assert duplicate["recovery"]["state"] == "verify_original"
        assert duplicate["recovery"]["automatic_retry"] is False
        assert unknown_id not in json.dumps(duplicate["recovery"])
        assert "MO-" not in json.dumps(duplicate["recovery"])
        assert "blocked_by_existing_write" not in duplicate
        assert (data / "synthetic-write-count").read_bytes() == b"1"
        success_id, success = _trial(client, draft, "MO-0000000003")
        simulated_id, simulated = _trial(client, draft, "MO-0000000004", simulate=True)
        assert prewrite["result"]["status"] == "failed" and "recovery" not in prewrite
        assert unknown["result"]["status"] == "review"
        assert unknown["recovery"]["reason_code"] == _UNKNOWN
        assert unknown["recovery"]["automatic_retry"] is False
        assert set(unknown["recovery"]) == {"state", "reason_code", "automatic_retry", "message"}
        assert "live_write_intent_recorded" not in unknown
        assert "MO-" not in json.dumps(unknown["recovery"], ensure_ascii=False)
        assert "synthetic" not in unknown["result"]["error"]
        assert success["result"]["status"] == "completed" and "recovery" not in success
        assert simulated["result"]["status"] == "completed" and "recovery" not in simulated
        assert any(event.get("intent") for event in simulated["events"])

    # Copy genuine server-created native rows into isolated snapshots left
    # running by the exited process; do not dispatch additional tasks.
    with closing(sqlite3.connect(db_path)) as db, db:
        assert db.execute("SELECT run FROM writes ORDER BY run").fetchall() == sorted([(unknown_id,), (success_id,)])
        for key, original in (("stale-live", unknown_id), ("stale-simulation", simulated_id),
                              ("stale-unknown-mode", unknown_id), ("stale-no-mode", unknown_id),
                              ("stale-preview", simulated_id), ("stale-duplicate", duplicate_id)):
            row = db.execute("SELECT payload FROM items WHERE id=?", (original,)).fetchone()
            job = json.loads(row[0])
            assert job.pop("result")
            job.pop("live_write_intent_recorded", None)
            if key == "stale-no-mode":
                job.pop("mode")
            elif key in {"stale-unknown-mode", "stale-preview"}:
                job["mode"] = "legacy" if key == "stale-unknown-mode" else "preview"
            job.update(status="running", process_id=exited_pid)
            db.execute("INSERT INTO items VALUES(?,?,?)", (key, "run", json.dumps(job)))

    with _server(tmp_path, data) as (url, _), httpx.Client(base_url=url, trust_env=False) as client:
        _login(client, _EMPLOYEE)
        for key in ("stale-live", "stale-unknown-mode", "stale-no-mode"):
            recovered = _detail(client, key)
            assert recovered["result"]["status"] == "review" and recovered["recovery"]["reason_code"] == _UNKNOWN
        for key in ("stale-simulation", "stale-preview"):
            recovered = _detail(client, key)
            assert recovered["result"]["status"] == "failed"
            assert recovered["recovery"]["reason_code"] == "INTERRUPTED_NO_RECORDED_LIVE_WRITE"
        assert _detail(client, unknown_id)["recovery"] == unknown["recovery"]
        assert _detail(client, duplicate_id)["recovery"] == duplicate["recovery"]
        assert duplicate["result"]["error"] == duplicate["recovery"]["message"]
        recovered_duplicate = _detail(client, "stale-duplicate")
        assert recovered_duplicate["recovery"] == duplicate["recovery"]
        assert recovered_duplicate["result"]["error"] == duplicate["recovery"]["message"]

        assert (data / "synthetic-write-count").read_bytes() == b"1"
        assert _detail(client, success_id)["result"] == success["result"]
        with closing(sqlite3.connect(db_path)) as db:
            before = db.execute("SELECT id,payload FROM items ORDER BY id").fetchall()
            assert db.execute("SELECT count(*) FROM writes").fetchone() == (2,)
        _login(client, _OTHER_EMPLOYEE)
        assert client.get(f"{_PREFIX}/runs/stale-live").status_code == 404
        assert client.get(f"{_PREFIX}/runs/{unknown_id}").status_code == 404
        assert client.get(f"{_PREFIX}/runs/{duplicate_id}").status_code == 404
        with closing(sqlite3.connect(db_path)) as db:
            assert db.execute("SELECT id,payload FROM items ORDER BY id").fetchall() == before
            assert db.execute("SELECT count(*) FROM writes").fetchone() == (2,)


def test_this_attempts_durable_unknown_takes_priority_over_duplicate_block():
    from app.modules.automation.api import _recovery_status

    job = {"status": "finished", "result": {"status": "review"},
           "blocked_by_existing_write": True, "live_write_intent_recorded": True}
    assert _recovery_status(job)["reason_code"] == _UNKNOWN


def test_driver_ack_and_post_write_skip_do_not_prove_live_completion(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    with _server(tmp_path, data, seed_accounts=True) as (url, _), httpx.Client(base_url=url, trust_env=False) as client:
        _login(client, _EMPLOYEE)
        sample = client.post(f"{_PREFIX}/sample").raise_for_status().json()["id"]
        _, verified = _trial(client, sample, "MO-0000000005")
        assert verified["result"]["status"] == "completed" and "recovery" not in verified

        with closing(sqlite3.connect(data / "automation" / "automation.db")) as db, db:
            raw, = db.execute("SELECT payload FROM items WHERE id=?", (sample,)).fetchone()
            draft = json.loads(raw)
            flow = {
                "title": "Synthetic receipt fixture", "input": "fields",
                "fields": ["reference", "flag"], "reference_field": "reference",
                "steps": [{"action": "write", "target": "synthetic acknowledgement"}],
            }
            for key, extra in {
                "generic-ack": [],
                "generic-skip": [{"action": "stop_if", "target": "synthetic skip",
                                  "field": "flag", "value": "skip"}],
                "read-only": [{"action": "wait", "target": "synthetic wait"}],
                "double-write": [{"action": "write", "target": "must not dispatch a second write"}],
                "fault-write": [{"action": "write", "target": "synthetic lost acknowledgement"}],
            }.items():
                steps = extra if key in {"read-only", "fault-write"} else [*flow["steps"], *extra]
                body = {**draft, "flow": {**flow, "steps": steps}}
                db.execute("INSERT INTO items VALUES(?,'draft',?)", (key, json.dumps(body)))
            nested = {**flow, "steps": [
                {"action": "download", "target": "synthetic unbound file", "field": "unbound"},
                {"action": "collect_table", "target": "synthetic rows",
                 "field": "records", "headers": ["Document"]},
                {"action": "for_each", "target": "synthetic iteration", "field": "records",
                 "item_column": "Document", "item_field": "member", "steps": flow["steps"]},
                {"action": "assert", "target": "must not be reached after uncertain child"},
            ]}
            db.execute("INSERT INTO items VALUES(?,'draft',?)", ("nested", json.dumps({**draft, "flow": nested})))
            parent_first = {**nested, "steps": [*flow["steps"], *nested["steps"]]}
            db.execute("INSERT INTO items VALUES(?,'draft',?)",
                       ("parent-first", json.dumps({**draft, "flow": parent_first})))

        def run(key, ref, **options):
            result = client.post(f"{_PREFIX}/drafts/{key}/trials", json={
                "fields": {"reference": ref, "flag": "skip"}, **options,
            }).raise_for_status().json()
            deadline = monotonic() + 10
            while monotonic() < deadline:
                job = _detail(client, result["id"])
                if job["status"] == "finished":
                    return result["id"], job
                sleep(.05)
            raise AssertionError("Synthetic generic trial did not finish")

        ack_id, ack = run("generic-ack", "synthetic-ack")
        skip_id, skip = run("generic-skip", "synthetic-skip")
        _, readonly = run("read-only", "synthetic-readonly")
        nested_id, nested = run("nested", "synthetic-parent")
        parent_id, parent = run("parent-first", "synthetic-parent-first")
        double_id, double = run("double-write", "synthetic-double")
        fault_id, fault = run("fault-write", "synthetic-fault")
        _, preview = run("generic-ack", "synthetic-preview", preview=True)
        assert preview["result"]["status"] == "eligible" and "recovery" not in preview
        _, simulated = run("generic-ack", "synthetic-simulation", simulate=True)
        assert readonly["result"]["status"] == simulated["result"]["status"] == "completed"
        assert "recovery" not in readonly and "recovery" not in simulated
        with closing(sqlite3.connect(data / "automation" / "automation.db")) as db:
            observed = {r[0] for r in db.execute("SELECT run FROM writes")}
            assert {ack_id, skip_id, nested_id, parent_id, double_id, fault_id} <= observed
            assert len(observed) == 7  # Unverified trials plus the verified U9 control.

        disposition = [(j["result"]["status"], (j.get("recovery") or {}).get("reason_code"))
                       for j in (ack, skip)]
        assert disposition == [("review", _UNKNOWN), ("review", _UNKNOWN)]
        assert nested["result"]["status"] == "review"
        assert nested["result"]["batch"][0]["status"] == "review"
        assert nested["recovery"]["reason_code"] == _UNKNOWN
        assert client.get(f"{_PREFIX}/runs/{nested_id}/files/unbound").status_code == 404
        assert not any(e.get("target") == "must not be reached after uncertain child" for e in nested["events"])
        for job in (ack, skip, nested, parent, double, fault):
            assert job["result"]["status"] == "review"
            assert job["result"]["files"] == []
            assert "synthetic-" not in job["recovery"]["message"]
        for job in (parent, double, fault):
            assert [e["action"] for e in job["events"] if "action" in e] == ["write"]
            assert sum(bool(e.get("intent")) for e in job["events"]) == 1
        assert "synthetic diagnostic" not in fault["result"]["error"]


def test_native_u9_cannot_settle_with_a_different_second_slip(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    with _server(tmp_path, data, seed_accounts=True) as (url, _), httpx.Client(base_url=url, trust_env=False) as client:
        _login(client, _EMPLOYEE)
        sample = client.post(f"{_PREFIX}/sample").raise_for_status().json()["id"]
        db_path = data / "automation" / "automation.db"
        with closing(sqlite3.connect(db_path)) as db, db:
            raw, = db.execute("SELECT payload FROM items WHERE id=?", (sample,)).fetchone()
            job = json.loads(raw)
            job["flow"]["steps"].insert(-1, {"action": "read", "field": "slip", "target": "second slip fixture"})
            db.execute("INSERT INTO items VALUES(?,'draft',?)", ("second-slip", json.dumps(job)))
        _, normal = _trial(client, sample, "MO-0000000005")
        _, shortage = _trial(client, sample, "MO-0000000007")
        trip_id, trip = _trial(client, "second-slip", "MO-0000000006")
        mismatch_id, mismatch = _trial(client, sample, "MO-0000000008")
        assert normal["result"]["status"] == "completed" and "recovery" not in normal
        assert shortage["result"]["status"] == "skipped" and "recovery" not in shortage
        with closing(sqlite3.connect(db_path)) as db:
            for identifier in (trip_id, mismatch_id):
                assert db.execute("SELECT count(*) FROM writes WHERE run=?", (identifier,)).fetchone() == (1,)
        assert trip["result"]["status"] == "review"
        assert trip["result"]["values"]["slip"] == "LL-SIM-001"
        assert trip["result"]["files"] == []
        assert trip["recovery"]["reason_code"] == _UNKNOWN
        assert not any(e.get("action") == "classify_u9" for e in trip["events"])
        assert mismatch["result"]["status"] == "review"
        assert mismatch["result"]["files"] == []
        assert mismatch["recovery"]["reason_code"] == _UNKNOWN


if __name__ == "__main__":
    _serve(Path(sys.argv[1]), sys.argv[2:] == ["--seed-accounts"])
