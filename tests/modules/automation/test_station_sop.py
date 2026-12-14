"""An explicit employee operation sheet binds to the selected station's write rule."""
import json

import pytest

from app.main import create_app
from app.modules.automation import verified_write
from tests.authenticated_client import AuthenticatedClient


SOP = """站点操作单
流程：调拨出门
填入本次业务单号：search
核对并提交：approve
提交前状态：待查验
提交后状态：已放行
成功回执：出门凭证-{reference}"""
RULE = {"controls": {"search": ["fill"], "selected": ["read"], "state": ["read"], "notice": ["read"]},
        "writes": {"approve": {"reference_control": "selected", "state_control": "state",
                               "receipt_control": "notice", "before": "待查验", "after": "已放行",
                               "receipt_text": "出门凭证-{reference}", "bind_receipt_reference": True}}}


def test_employee_uploads_explicit_steps_without_model_quota(tmp_path, monkeypatch):
    monkeypatch.setenv("TARGET_TRANSFER_URL", "http://127.0.0.1:9870")
    monkeypatch.setenv("TARGET_TRANSFER_WRITE_POLICY", json.dumps(RULE))
    monkeypatch.setenv("AUTOMATION_MODEL_REQUEST_LIMIT", "0")
    with AuthenticatedClient(create_app(data_root=tmp_path)) as employee:
        def draft(sop):
            return employee.post("/api/automation/drafts", data={"target_id": "transfer"},
                                 files={"file": ("转运站.txt", sop.encode())})
        verified = draft(SOP).raise_for_status().json()
        flow = verified["flow"]
        assert flow["title"] == "调拨出门" and flow["fields"] == [flow["reference_field"]]
        assert [(step["action"], step["control_id"]) for step in flow["steps"]] == [
            ("fill", "search"), ("write", "approve")]
        assert "出门凭证-" in flow["steps"][-1]["target"]
        for changed in (SOP.replace("待查验", "已查验"), SOP.replace("search", "notice"),
                        SOP.replace("approve", "release"), SOP + "\n另一步：自动归档",
                        SOP.replace("提交前状态：待查验", "提交后状态：待查验")):
            assert draft(changed).status_code == 422
        assert draft("按普通 SOP 生成").status_code == 409


def test_target_receipt_binds_exact_reference_before_and_after(monkeypatch):
    rule = verified_write.parse_policy(json.dumps(RULE)).writes["approve"]
    values = {"selected": "T-17", "state": "待查验", "notice": "出门凭证-T-17"}

    class Page:
        def call(self, _, control, options):
            return values[control]

    page = Page()
    with pytest.raises(ValueError, match="当前已有相同回执"):
        verified_write.verify_before(page, rule, "T-17")
    values.update(state="已放行")
    assert verified_write.verify_after(page, rule, "T-17") == ("已放行", "出门凭证-T-17")
    values["notice"] = "出门凭证-T-170"
    ticks = iter((0, 10))
    monkeypatch.setattr(verified_write, "monotonic", lambda: next(ticks))
    with pytest.raises(ValueError, match="没有返回匹配"):
        verified_write.verify_after(page, rule, "T-17")
