"""A new SOP can publish a verified write flow without target-specific Python or JS."""
import json
from threading import Event
from unittest.mock import patch

from app.main import create_app
from tests.authenticated_client import AuthenticatedClient
from .test_jialing_live import wait


CONTRACT = {
    "controls": {"record": ["read"], "state": ["read"], "notice": ["read"]},
    "writes": {
        "release": {
            "reference_control": "record", "state_control": "state", "receipt_control": "notice",
            "before": "待签收", "after": "已签收", "receipt_text": "签收成功",
        },
    },
}
FLOW = {
    "input": "fields", "title": "到货签收", "fields": ["shipment"], "reference_field": "shipment",
    "steps": [{"action": "write", "target": "签收已核对的到货单", "control_id": "release"},
              {"action": "assert", "target": "页面显示签收成功"}],
}


class ReceptionPage:
    model_requests = 0
    state = "待签收"
    notice = ""
    record = "RC-2026-120"

    def __init__(self, environment):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *error):
        pass

    def call(self, action, target, value=None):
        if action == "screenshot":
            return "data:image/jpeg;base64,AA=="
        assert action == "bound" and value["strict"]
        if value["operation"] == "write":
            assert target == "release"
            self.state, self.notice = "已签收", "签收成功"
            return True
        return {"record": self.record, "state": self.state, "notice": self.notice}[target]


def test_sop_can_publish_and_execute_with_generic_target_receipt(tmp_path, monkeypatch):
    monkeypatch.setenv("TARGET_RECEPTION_URL", "http://127.0.0.1:9125")
    monkeypatch.setenv("TARGET_RECEPTION_ALLOW_WRITES", "true")
    monkeypatch.setenv("TARGET_RECEPTION_WRITE_POLICY", json.dumps(CONTRACT))
    payload = {"fields": {"shipment": "RC-2026-120"}, "confirm_write": True}
    with AuthenticatedClient(create_app(data_root=tmp_path)) as employee:
        with patch("app.modules.automation.workshop.company_model", return_value=FLOW):
            draft = employee.post("/api/automation/drafts", data={
                "text": "在到货系统核对到货单号，点击签收并确认签收成功。", "target_id": "reception",
            }).raise_for_status().json()["id"]
        with patch("app.modules.automation.api.Browser", ReceptionPage):
            url = f"/api/automation/drafts/{draft}/trials"
            assert employee.post(url, json={**payload, "confirm_write": False}).status_code == 409
            job = employee.post(url, json=payload).raise_for_status().json()["id"]
            result = wait(employee, job)["result"]
            assert result["status"] == "completed"
            assert result["values"]["target_reference"] == "RC-2026-120"
            assert result["values"]["receipt_source"] == "目标页面回读"
            published = employee.post(f"/api/automation/drafts/{draft}/publish",
                params={"trial_id": job, "confirmed": True}).raise_for_status().json()["id"]
            detail = employee.get(f"/api/automation/apps/{published}").raise_for_status().json()
            assert detail["mode"] == "live"
            monkeypatch.setattr(ReceptionPage, "record", "RC-2026-121")
            new_job = employee.post(f"/api/automation/apps/{published}/runs", json={
                "fields": {"shipment": ReceptionPage.record}, "confirm_write": True,
            }).raise_for_status().json()["id"]
            assert wait(employee, new_job)["result"]["status"] == "completed"
            monkeypatch.setenv("TARGET_RECEPTION_WRITE_POLICY", json.dumps({
                **CONTRACT,
                "writes": {"release": {**CONTRACT["writes"]["release"], "receipt_text": "其他回执"}},
            }))
            assert employee.post(f"/api/automation/apps/{published}/runs", json=payload).status_code == 409


def test_concurrent_generic_write_and_lost_receipt_stay_fenced_after_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("TARGET_RECEPTION_URL", "http://127.0.0.1:9125")
    monkeypatch.setenv("TARGET_RECEPTION_ALLOW_WRITES", "true")
    monkeypatch.setenv("TARGET_RECEPTION_WRITE_POLICY", json.dumps(CONTRACT))
    entered, release = Event(), Event()
    written = []

    class DisconnectedReception(ReceptionPage):
        def call(self, action, target, value=None):
            if action == "bound" and value["operation"] == "write":
                entered.set()
                assert release.wait(10)
                written.append(self.record)
                raise ConnectionError("隔离目标写入后连接中断")
            return super().call(action, target, value)

    app = create_app(data_root=tmp_path)
    payload = {"fields": {"shipment": ReceptionPage.record}, "confirm_write": True}
    with AuthenticatedClient(app) as employee, AuthenticatedClient(app) as outsider:
        with patch("app.modules.automation.workshop.company_model", return_value=FLOW):
            draft = employee.post("/api/automation/drafts", data={
                "text": "在到货系统核对到货单号，点击签收并确认签收成功。", "target_id": "reception",
            }).raise_for_status().json()["id"]
        url = f"/api/automation/drafts/{draft}/trials"
        with patch("app.modules.automation.api.Browser", DisconnectedReception):
            original = employee.post(url, json=payload).raise_for_status().json()["id"]
            try:
                assert entered.wait(5)
                repeated = employee.post(url, json=payload).raise_for_status().json()["id"]
                duplicate = wait(employee, repeated)
                assert duplicate["recovery"]["reason_code"] == "LIVE_WRITE_ALREADY_RECORDED"
                assert outsider.get(f"/api/automation/runs/{original}").status_code == 404
                assert outsider.post(url, json=payload).status_code == 404
            finally:
                release.set()
            missed = wait(employee, original)
            assert missed["recovery"]["reason_code"] == "LIVE_WRITE_OUTCOME_UNKNOWN"
            assert missed["recovery"]["automatic_retry"] is False
        session = dict(employee.cookies)

    with AuthenticatedClient(create_app(data_root=tmp_path), cookies=session) as reopened:
        assert reopened.get(f"/api/automation/runs/{original}").raise_for_status().json()["recovery"] == missed["recovery"]
        with patch("app.modules.automation.api.Browser", side_effect=DisconnectedReception) as duplicate_browser:
            again = reopened.post(url, json=payload).raise_for_status().json()["id"]
            assert wait(reopened, again)["recovery"]["reason_code"] == "LIVE_WRITE_ALREADY_RECORDED"
            duplicate_browser.assert_not_called()
        assert written == [ReceptionPage.record]
