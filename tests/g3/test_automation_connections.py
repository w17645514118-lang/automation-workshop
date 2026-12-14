import json
from time import time
from uuid import uuid4

from cryptography.fernet import Fernet

from app.main import create_app
from app.platform.admin.security import bootstrap
from app.platform.authorization import resolve_principal_id
from tests.authenticated_client import AuthenticatedClient
from tests.g3.test_native_same_build_workflow import _write
from tests.modules.automation.test_jialing_live import wait
from tests.modules.automation.test_sop_verified_write import CONTRACT, FLOW, ReceptionPage


def test_admin_connects_site_and_binds_publication_to_tested_revision(tmp_path, monkeypatch):
    url = "http://127.0.0.1:19252/login"
    monkeypatch.setenv("SHEETCRAFT_AUTOMATION_CONNECTION_URLS", url)
    monkeypatch.setenv("SHEETCRAFT_AUTOMATION_CONNECTION_KEY", Fernet.generate_key().decode())
    app = create_app(data_root=tmp_path)
    config = dict(department_id="receiving", site_id="reception", label="收货站", url=url,
                  username="peer-account", password="fixture-peer-only", ready_control="state",
                  policy=CONTRACT)
    resource = dict(department_id="receiving", kind="tool", resource_key="automation-target:reception")
    operation = dict(department_id="receiving", site_id="reception")
    draft_body = {"text":"核对到货单号，再签收并确认成功。", "target_id":"reception"}
    launched = []

    class LocalSite(ReceptionPage):
        def __init__(self, environment):
            assert environment["TARGET_URL"] == url and environment["TARGET_USER"] == "peer-account"
            assert environment["TARGET_PASSWORD"] in {"fixture-peer-only", "rotated-peer-only"}
            launched.append(environment["TARGET_PASSWORD"])

    monkeypatch.setattr("app.modules.automation.api.Browser", LocalSite)
    monkeypatch.setattr("app.modules.automation.workshop.company_model", lambda *a, **k: FLOW)

    with (AuthenticatedClient(app, base_url="https://testserver") as admin,
          AuthenticatedClient(app) as employee, AuthenticatedClient(app) as outsider):
        name = admin.get("/api/account/me").raise_for_status().json()["username"]
        bootstrap(tmp_path, name, "local-connection", int(time()) + 600)
        _write(admin, "departments", department_id="receiving", label="收货部")
        name = employee.get("/api/account/me").raise_for_status().json()["username"]
        _write(admin, "memberships", department_id="receiving", principal_id=resolve_principal_id(tmp_path, account=name))
        _write(employee, "automation-sites", status=403, **config)
        _write(admin, "automation-sites", status=422, **{**config, "url":"http://127.0.0.1:19252/other"})
        command = dict(config, revision=0, request_id=str(uuid4()), reason="隔离")
        api = "/api/v1/admin/automation-sites"
        saved = admin.post(api, json=command).raise_for_status().json()
        assert admin.post(api, json=command).raise_for_status().json() == saved
        assert admin.post(api, json={**command, "password":"rotated-peer-only"}).status_code == 409
        assert saved["revision"] == 1 and saved["verified"] is False
        assert admin.get(api).raise_for_status().json()["items"][0]["site_id"] == "reception"
        assert "peer-only" not in admin.get(api).text and "peer-only" not in json.dumps(saved)
        assert b"fixture-peer-only" not in (tmp_path / "workspace" / "sessions.sqlite3").read_bytes()
        _write(admin, "resources/state", 1, status=409, enabled=True, **resource)
        assert employee.post("/api/automation/drafts", data=draft_body).status_code == 403
        assert not launched
        _write(admin, "automation-sites/test", 1, **operation)
        assert launched == ["fixture-peer-only"]
        _write(admin, "resources/state", 1, enabled=True, **resource)
        assert outsider.post("/api/automation/drafts", data=draft_body).status_code == 403
        draft = employee.post("/api/automation/drafts", data=draft_body).raise_for_status().json()["id"]
        payload = {"fields":{"shipment":ReceptionPage.record}, "confirm_write":True}
        trials = f"/api/automation/drafts/{draft}/trials"
        trial = employee.post(trials, json=payload).raise_for_status().json()["id"]
        assert wait(employee, trial)["result"]["status"] == "completed"
        publish = f"/api/automation/drafts/{draft}/publish?trial_id={trial}&confirmed=true"
        release = employee.post(publish).raise_for_status().json()["id"]
        route = f"/api/automation/apps/{release}/runs"
        _write(admin, "automation-sites", 1, **{**config, "password":"rotated-peer-only"})
        assert employee.post(route, json=payload).status_code == 403
        _write(admin, "automation-sites/test", 2, **operation)
        _write(admin, "resources/state", 3, enabled=True, **resource)
        assert employee.post(route, json=payload).status_code == 409
        assert employee.post(publish).status_code == 409
        assert employee.get(f"/api/automation/runs/{trial}").raise_for_status().json()["result"]["status"] == "completed"
