"""An operator-configured automation site becomes a scoped governance resource."""
import json
from time import time

from app.main import create_app
from app.platform.admin.security import bootstrap
from app.platform.authorization import resolve_principal_id
from tests.authenticated_client import AuthenticatedClient
from tests.g3.test_native_same_build_workflow import _write
from tests.modules.automation.test_sop_verified_write import CONTRACT, FLOW, ReceptionPage
from tests.modules.automation.test_jialing_live import wait


def test_named_automation_target_is_discoverable_only_to_enabled_department(tmp_path, monkeypatch):
    target = "/api/automation/targets"
    drafts = "/api/automation/drafts"
    monkeypatch.setenv("TARGET_RECEPTION_URL", "http://127.0.0.1:9125")
    monkeypatch.setenv("TARGET_RECEPTION_USER", "local-reception-user")
    monkeypatch.setenv("TARGET_RECEPTION_PASSWORD", "fixture-only-reception-password")
    monkeypatch.setenv("TARGET_RECEPTION_ALLOW_WRITES", "true")
    monkeypatch.setenv("TARGET_RECEPTION_LABEL", "到货签收测试站")
    monkeypatch.setenv("TARGET_RECEPTION_WRITE_POLICY", json.dumps(CONTRACT))
    monkeypatch.setattr("app.modules.automation.workshop.company_model", lambda *_args, **_kw: FLOW)
    app = create_app(data_root=tmp_path)
    payload = {"text":"核对到货单号，点击签收并确认签收成功。", "target_id":"reception"}
    sample = {"fields":{"shipment":ReceptionPage.record},"confirm_write":True}
    resource = dict(department_id="receiving", kind="tool", resource_key="automation-target:reception")

    with (AuthenticatedClient(app) as admin, AuthenticatedClient(app) as employee,
          AuthenticatedClient(app) as other, AuthenticatedClient(app) as unassigned):
        name = admin.get("/api/account/me").raise_for_status().json()["username"]
        bootstrap(tmp_path, name, "local-automation-target", int(time()) + 600)
        for client, department in ((employee,"receiving"),(other,"shipping")):
            details = client.get("/api/account/me").raise_for_status().json()
            principal = resolve_principal_id(tmp_path, account=details["username"])
            _write(admin,"departments",department_id=department,label=department)
            _write(admin,"memberships",department_id=department,principal_id=principal)

        def visible(client):
            return [row["id"] for row in client.get(target).raise_for_status().json()["targets"]]

        assert "reception" in visible(employee)  # Installed legacy profiles without governance rows still work.
        saved = _write(admin,"resources",**resource,label="到货签收测试站")
        row, = admin.get("/api/v1/admin/resources").raise_for_status().json()["items"]
        assert row["connection_state"] == "installed"
        assert "fixture-only-reception-password" not in json.dumps(row)
        assert "reception" not in visible(employee)
        _write(admin,"resources/state",saved["revision"],**resource,enabled=True)
        assert "reception" in visible(employee)
        for outsider in (other, unassigned):
            assert "reception" not in visible(outsider)
            assert outsider.post(drafts,data=payload).status_code == 403

        draft = employee.post(drafts,data=payload).raise_for_status().json()["id"]
        run_path = f"{drafts}/{draft}/trials"
        class FixtureBrowser(ReceptionPage):
            def __init__(self, environment):
                assert environment["TARGET_USER"] == "local-reception-user"
                assert environment["TARGET_PASSWORD"] == "fixture-only-reception-password"

        monkeypatch.setattr("app.modules.automation.api.Browser", FixtureBrowser)
        run = employee.post(run_path,json=sample).raise_for_status().json()["id"]
        assert wait(employee,run)["result"]["values"]["receipt_source"] == "目标页面回读"
        assert other.get(f"/api/automation/runs/{run}").status_code == 404
        _write(admin,"resources/state",2,**resource,enabled=False)
        assert "reception" not in visible(employee)
        assert employee.post(run_path,json=sample).status_code == 403
        assert employee.post(drafts,data=payload).status_code == 403
        assert employee.get(f"/api/automation/runs/{run}").raise_for_status().json()["result"]["status"] == "completed"
        _write(admin,"resources/state",3,**resource,enabled=True)
        monkeypatch.delenv("TARGET_RECEPTION_URL")
        assert "reception" not in visible(employee)
        assert employee.post(run_path,json=sample).status_code == 403

