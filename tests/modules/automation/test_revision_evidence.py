"""Real mounted SOP draft/revision routes with synthetic document, model and trial."""
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from unittest.mock import Mock
import io
import json
import re
from hashlib import sha256
import sqlite3
import zipfile

import httpx

from app.main import create_app
from app.modules.automation import register_automation
from app.modules.automation import api, workshop
from tests.authenticated_client import AuthenticatedClient
from tests.integration.test_approved_loopback_task_pilot import platform_http


PREFIX = "/api/automation"
FLOW = {"title": "合成只读 SOP", "input": "fields", "fields": [],
        "steps": [{"action": "wait", "target": "等待合成列表"}]}


def _document():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as doc:
        doc.writestr("word/document.xml", "<document><p><t>合成只读 SOP</t></p></document>")
    return stream.getvalue()


def _snapshot(path, identifier):
    with closing(sqlite3.connect(path)) as db:
        raw, = db.execute("SELECT payload FROM items WHERE id=? AND kind='draft'", (identifier,)).fetchone()
    return json.loads(raw)


def assert_served_automation_assets(client):
    home = client.get("/automation/").raise_for_status()
    directory = Path(__file__).resolve().parents[3] / "app/modules/automation/web"
    for name in ("workshop.js", "workshop.css"):
        manifest_bytes = (directory / name).read_bytes()
        digest = sha256(manifest_bytes).hexdigest()[:12]
        match, = re.findall(r'(?:src|href)="(\./' + re.escape(name) + r'\?v=[a-f0-9]{12})"', home.text)
        assert match == f"./{name}?v={digest}"
        served = client.get("/automation/" + match.removeprefix("./")).raise_for_status().content
        assert served == manifest_bytes
    assert "canReviseTrial" in (directory / "workshop.js").read_text(encoding="utf-8")
    image = "v8-flow-illustration.png"
    assert f'src="./{image}"' in home.text
    served_image = client.get(f"/automation/{image}").raise_for_status()
    assert served_image.content == (directory / image).read_bytes()


def test_manual_sop_revision_uses_only_finished_exact_trial_and_keeps_immutable_lineage(tmp_path, monkeypatch):
    app = create_app(data_root=tmp_path, modules=[register_automation])
    db_path = Path(app.state.identity_root) / "automation" / "automation.db"
    model = Mock(return_value=deepcopy(FLOW))
    browser = Mock(side_effect=AssertionError("Synthetic revision must not open a browser"))
    monkeypatch.setattr(workshop, "company_model", model)
    monkeypatch.setattr(api, "Browser", browser)
    def terminal_failure(self, action, target, value=None):
        raise RuntimeError("合成终态失败，可用于改进草稿")

    monkeypatch.setattr(api.Simulation, "call", terminal_failure)
    entered, release = Event(), Event()
    actual_execute = api.execute

    def held_simulation(*args, **kwargs):
        entered.set()
        assert release.wait(8), "fixture did not release its trial"
        return actual_execute(*args, **kwargs)

    monkeypatch.setattr(api, "execute", held_simulation)
    employee, foreign = AuthenticatedClient(app), AuthenticatedClient(app)
    with platform_http(app) as base, httpx.Client(base_url=base, trust_env=False, timeout=10,
            cookies={"workshop_session":employee.cookies["workshop_session"]}) as client:
        original = client.post(PREFIX + "/drafts", files={"file": ("fixture.docx", _document())})
        original.raise_for_status()
        draft_id = original.json()["id"]
        original_payload = _snapshot(db_path, draft_id)
        draft_path = PREFIX + f"/drafts/{draft_id}"
        launched = client.post(draft_path + "/trials", json={"simulate": True, "fixtures": {}})
        launched.raise_for_status()
        trial_id = launched.json()["id"]
        assert entered.wait(5)
        trial_path = PREFIX + f"/runs/{trial_id}"
        assert client.get(trial_path).json()["status"] == "running"
        try:
            invalid = client.post(draft_path + "/revise", data={"notes": "先核对结果", "run_id": trial_id})
            assert invalid.status_code == 409
            assert model.call_count == 1
            assert _snapshot(db_path, draft_id) == original_payload
        finally:
            release.set()
        deadline = monotonic() + 8
        while monotonic() < deadline:
            trial = client.get(trial_path).raise_for_status().json()
            if trial["status"] == "finished":
                break
            sleep(.01)
        else:
            raise AssertionError("synthetic trial did not finish")

        assert (trial["kind"], trial["source"], trial["result"]["status"]) == ("trial", draft_id, "failed")
        # The employee evidence address only opens after this exact draft's read.
        reads = []

        def track_trial(raw):
            job = json.loads(raw)
            if job.get("source") == draft_id and job.get("kind") == "trial":
                reads.append(raw)
            return job

        with monkeypatch.context() as patch:
            from types import SimpleNamespace
            patch.setattr(api, "json", SimpleNamespace(loads=track_trial, dumps=json.dumps))
            assert client.get(draft_path).json()["trials"][0]["id"] == trial_id
        assert len(reads) == 1
        with AuthenticatedClient(app) as other:
            assert other.get(draft_path).status_code == other.get(trial_path).status_code == 404
        model.return_value = {**FLOW, "title": "合成修订一"}
        revised = client.post(draft_path + "/revise", data={"notes": "使用终态证据修订", "run_id": trial_id})
        revised.raise_for_status()
        assert "合成终态失败，可用于改进草稿" in model.call_args.args[1]
        child = revised.json()["id"]
        child_path = PREFIX + f"/drafts/{child}"
        assert child != draft_id
        assert _snapshot(db_path, draft_id) == original_payload
        child_payload = _snapshot(db_path, child)
        assert (child_payload["original"], child_payload["revision_source"], child_payload["revision_run"]) == (
            draft_id, draft_id, trial_id,
        )
        projected = client.get(child_path).raise_for_status().json()
        assert projected["trials"] == []
        with httpx.Client(base_url=base, trust_env=False, timeout=10,
                          cookies=dict(client.cookies)) as resumed:
            trial = resumed.get(draft_path).raise_for_status().json()["trials"][0]
            assert trial["manual_revision_ids"] == [child]
            assert resumed.get(PREFIX + "/drafts/" + trial["manual_revision_ids"][0]).json()["id"] == child
            assert model.call_count == 2
        assert projected["revision_evidence"] == {"draft_id":draft_id, "run_id":trial_id}
        assert client.get(trial_path).raise_for_status().json()["source"] == draft_id
        with httpx.Client(base_url=base, trust_env=False, timeout=10,
                cookies={"workshop_session":foreign.cookies["workshop_session"]}) as outsider:
            assert outsider.get(child_path).status_code == outsider.get(trial_path).status_code == 404
        new_trial = client.post(child_path + "/trials", json={"simulate": True, "fixtures": {}}).raise_for_status().json()
        assert new_trial["id"] != trial_id
        child_run = PREFIX + f"/runs/{new_trial['id']}"
        deadline = monotonic() + 8
        while monotonic() < deadline:
            newer = client.get(child_run).raise_for_status().json()
            if newer["status"] == "finished":
                break
            sleep(.01)
        else:
            raise AssertionError("new synthetic trial did not finish")
        assert newer["source"] == child and client.get(trial_path).json()["source"] == draft_id
        after = client.get(child_path).raise_for_status().json()
        assert [item["id"] for item in after["trials"]] == [new_trial["id"]]
        assert after["revision_evidence"] == projected["revision_evidence"]
        wrong_source = client.post(child_path + "/revise", data={"notes": "不能用旧版试跑", "run_id": trial_id})
        assert wrong_source.status_code == 409 and model.call_count == 2

        model.return_value = {**FLOW, "title": "合成修订二"}
        no_evidence = client.post(child_path + "/revise", data={"notes": "只根据自然语言修订"})
        no_evidence.raise_for_status()
        grandchild = no_evidence.json()["id"]
        assert len({draft_id, child, grandchild}) == 3
        assert client.get(PREFIX + f"/drafts/{grandchild}").json()["revision_evidence"] is None
        assert _snapshot(db_path, child) == child_payload
        grandchild_payload = _snapshot(db_path, grandchild)
        assert (grandchild_payload["original"], grandchild_payload["revision_source"],
                grandchild_payload.get("revision_run")) == (draft_id, child, None)
        actor = client.get("/api/account/me").raise_for_status().json()["username"]
        with closing(sqlite3.connect(tmp_path / "workspace/sessions.sqlite3")) as db, db:
            owner, = db.execute("SELECT owner FROM accounts WHERE name=?", (actor,)).fetchone()
            db.execute("INSERT INTO g3_departments VALUES('synthetic-prior','Synthetic prior',1)")
            db.execute("INSERT INTO g3_members VALUES(?,'synthetic-prior',1)", (owner,))
            db.execute("""INSERT INTO g3_app_grants
                (principal_id,department_id,agent_id,agent_version,enabled,revision)
                VALUES(?,'synthetic-prior','automation','1',0,1)""", (owner,))
        assert client.get("/api/account/me").status_code == 200
        assert client.get(draft_path).raise_for_status().json()["trials"][0]["manual_revision_ids"] == []
        denied_link = client.get(child_path).raise_for_status().json()["revision_evidence"]
        assert denied_link is None
        assert_served_automation_assets(client)
        browser.assert_not_called()


def test_simulated_write_validation_review_remains_exact_revisable_evidence(tmp_path, monkeypatch):
    from openpyxl import load_workbook

    flow = {
        "title": "通用模拟提交后核对", "input": "fields", "fields": ["reference"],
        "reference_field": "reference",
        "steps": [
            {"action": "write", "target": "合成提交"},
            {"action": "read", "target": "合成状态", "field": "status", "control_id": "status-control"},
            {"action": "validate_text", "target": "核对合成状态", "field": "status", "pattern": "PASS"},
        ],
    }
    app = create_app(data_root=tmp_path, modules=[register_automation])
    model = Mock(return_value=deepcopy(flow))
    forbidden = Mock(side_effect=AssertionError("Simulation must never open or configure a target"))
    monkeypatch.setattr(workshop, "company_model", model)
    monkeypatch.setattr(api, "Browser", forbidden)
    monkeypatch.setattr(api, "browser_env", forbidden)
    with AuthenticatedClient(app) as actor, AuthenticatedClient(app) as foreign, platform_http(app) as base:
        with httpx.Client(base_url=base, trust_env=False, cookies=dict(actor.cookies), timeout=10) as c:
            assert_served_automation_assets(c)

            def trial(draft, value):
                started = c.post(f"{PREFIX}/drafts/{draft}/trials", json={
                    "simulate": True, "fields": {"reference": "SYN-A"}, "fixtures": {"status": value},
                }).raise_for_status().json()
                path = f"{PREFIX}/runs/{started['id']}"
                deadline = monotonic() + 8
                while monotonic() < deadline:
                    result = c.get(path).raise_for_status().json()
                    if result["status"] == "finished":
                        return started["id"], path, result
                    sleep(.015)
                raise AssertionError("Simulation did not finish")

            original = c.post(PREFIX + "/drafts", data={
                "text": "模拟提交后读取状态并核对，通过才结束",
            }).raise_for_status().json()["id"]
            run, path, old = trial(original, "FAIL")
            assert (old["mode"], old["result"]["status"], old["result"]["values"]["status"]) == ("simulation", "review", "FAIL")
            assert [event["step"] for event in old["events"] if "step" in event] == [1, 2, 3]
            error = "字段格式不符合要求：status"
            assert old["result"]["error"] == error and old["model_requests"] == 0
            draft = c.get(f"{PREFIX}/drafts/{original}").raise_for_status().json()
            summary, = draft["trials"]
            assert (summary["id"], summary["mode"], summary["result"], summary["error"]) == (run, "simulation", "review", error)
            xlsx = load_workbook(io.BytesIO(c.get(path + "/ledger").raise_for_status().content), read_only=True)
            try:
                assert (xlsx["处理明细"]["D2"].value, xlsx["处理明细"]["E2"].value) == ("review", error)
                assert all("FAIL" not in row for row in xlsx["处理明细"].values)
            finally:
                xlsx.close()

            revised_flow = deepcopy(flow)
            revised_flow["steps"][2]["pattern"] = "READY"
            model.return_value = revised_flow
            successor = c.post(f"{PREFIX}/drafts/{original}/revise", data={
                "notes": "把合成验收条件修订为 READY", "run_id": run,
            }).raise_for_status().json()["id"]
            assert successor != original and model.call_count == 2
            follow = c.get(f"{PREFIX}/drafts/{successor}").raise_for_status().json()
            assert follow["revision_evidence"] == {"draft_id": original, "run_id": run} and follow["trials"] == []
            with httpx.Client(base_url=base, trust_env=False, cookies=dict(c.cookies), timeout=10) as resumed:
                saved, = resumed.get(f"{PREFIX}/drafts/{original}").raise_for_status().json()["trials"]
                assert saved["manual_revision_ids"] == [successor]
                assert resumed.get(f"{PREFIX}/drafts/{saved['manual_revision_ids'][0]}").raise_for_status().json()["id"] == successor
                assert model.call_count == 2
            newer, _, after = trial(successor, "READY")
            assert newer != run and after["result"]["status"] == "completed" and after["model_requests"] == 0
            assert c.get(path).raise_for_status().json()["result"] == old["result"]
            with httpx.Client(base_url=base, trust_env=False, cookies=dict(foreign.cookies), timeout=10) as outsider:
                assert outsider.get(path).status_code == outsider.get(path + "/ledger").status_code == 404
                assert outsider.get(f"{PREFIX}/drafts/{original}").status_code == outsider.get(f"{PREFIX}/drafts/{successor}").status_code == 404
    with closing(sqlite3.connect(tmp_path / "automation" / "automation.db")) as db:
        assert db.execute("SELECT count(*) FROM writes").fetchone() == (0,)
    forbidden.assert_not_called()


def test_completion_broadcasts_committed_run_and_rechecks_revoked_sessions(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from app.platform.workspace.accounts import SESSION

    app = create_app(data_root=tmp_path, modules=[register_automation])
    monkeypatch.setattr(workshop, "company_model", lambda *_, **_options: deepcopy(FLOW))
    actual_execute = api.execute
    entered, release, subscribed = Event(), Event(), Event()

    def held(*args, **kwargs):
        entered.set()
        assert release.wait(8)
        return actual_execute(*args, **kwargs)

    monkeypatch.setattr(api, "execute", held)
    signal = getattr(api, "RunCompletion", None)
    if signal:
        wait = signal.wait

        async def observe(self):
            subscribed.set()
            await wait(self)

        monkeypatch.setattr(signal, "wait", observe)
    owner, stranger = AuthenticatedClient(app), AuthenticatedClient(app)
    with (
        platform_http(app) as base,
        ThreadPoolExecutor(2) as pool,
        httpx.Client(base_url=base, trust_env=False, cookies={SESSION: owner.cookies[SESSION]}) as client,
        httpx.Client(base_url=base, trust_env=False, cookies={SESSION: stranger.cookies[SESSION]}) as outsider,
    ):
        draft = client.post(PREFIX + "/drafts", files={"file": ("fixture.docx", _document())}).raise_for_status().json()

        def launch():
            entered.clear()
            release.clear()
            subscribed.clear()
            started = client.post(PREFIX + f"/drafts/{draft['id']}/trials", json={"simulate": True})
            assert entered.wait(5)
            return PREFIX + "/runs/" + started.raise_for_status().json()["id"]

        path = launch()
        completion = path + "/completion"
        try:
            assert client.get(path).raise_for_status().json()["status"] == "running"
            assert outsider.get(completion).status_code == 404
            if signal:
                assert client.get(completion).json() == {"finished": False}
                subscribed.clear()
            waiters = [pool.submit(client.get, completion) for _ in range(2)]
            if signal:
                assert subscribed.wait(3)
        finally:
            release.set()
        for waiter in waiters:
            response = waiter.result(timeout=6)
            assert response.status_code == 200, response.text
            assert response.json() == {"finished": True}
            assert response.headers["cache-control"] == "no-store"
        assert client.get(completion).json() == {"finished": True}
        assert client.get(path).raise_for_status().json()["status"] == "finished"
        assert client.get(path + "/ledger").status_code == 200

        path = launch()
        try:
            pending = pool.submit(client.get, path + "/completion")
            assert subscribed.wait(3)
            client.post("/api/account/logout").raise_for_status()
        finally:
            release.set()
        assert pending.result(timeout=6).status_code == 401
