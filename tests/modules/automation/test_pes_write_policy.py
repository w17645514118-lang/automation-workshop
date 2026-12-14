"""PES status checks must stay bound to an explicitly approved table and order."""
import json

import pytest

from app.modules.automation.verified_write import parse_policy
from app.modules.automation.workshop import Workflow, execute


RULES = {
    "controls": {"number": ["read"], "state": ["read"], "receipt": ["read"], "detail": ["check_rows"]},
    "writes": {"approve": {"reference_control": "number", "state_control": "state",
                           "receipt_control": "receipt", "before": "待审核", "after": "已审核",
                           "required_table": {"control": "detail", "reference_header": "出库单号",
                                              "status_header": "st-flag", "status": "E"},
                           "receipt_text": "出库审核成功"}},
}
CHECK = {"action": "check_rows", "target": "核对当前出库单明细", "control_id": "detail",
         "headers": ["出库单号", "st-flag"], "columns": {"出库单号": "shipment"},
         "check_column": "st-flag", "value": "E"}


def flow(step):
    return Workflow.model_validate({"title": "家用商贸出库审核", "input": "fields",
        "fields": ["shipment", "other"], "reference_field": "shipment",
        "steps": [step, {"action": "write", "target": "审核本单", "control_id": "approve"}]})


@pytest.mark.parametrize(("rows", "status", "writes"), [
    ([{"出库单号": "P-101", "st-flag": "E"}], "completed", 1),
    ([{"出库单号": "P-101", "st-flag": "E"}, {"出库单号": "P-101", "st-flag": "N"}], "skipped", 0),
    ([{"出库单号": "P-102", "st-flag": "E"}], "failed", 0),
])
def test_authorized_pes_table_gates_write(rows, status, writes):
    policy = parse_policy(json.dumps(RULES, ensure_ascii=False))
    plan = policy.execution_plan(flow(CHECK))

    class Browser:
        writes = 0

        def call(self, action, target, value):
            if action == "web_table":
                assert value["tableId"] == "detail" and value["nextLabel"] is None
                return rows
            if value["operation"] == "write":
                self.writes += 1
                return True
            return {"number": "P-101", "state": "已审核" if self.writes else "待审核",
                    "receipt": "出库审核成功" if self.writes else ""}[target]

    browser = Browser()
    outcome = execute(plan, {"fields": {"shipment": "P-101", "other": "P-102"}}, browser,
                      lambda event: None, writes=True, require_reference=True, write_policy=policy)
    assert outcome["status"] == status
    assert browser.writes == writes


@pytest.mark.parametrize("change", [
    {"control_id": None}, {"control_id": "unapproved"},
    {"next_control_id": "number"}, {"next_label": "下一页"},
    {"columns": {"出库单号": "other"}},
    {"value": "N"}, {"action": "read", "control_id": "number", "field": "read_back"},
])
def test_pes_plan_rejects_unapproved_controls_pagination_or_unbound_reference(change):
    policy = parse_policy(json.dumps(RULES, ensure_ascii=False))
    with pytest.raises(ValueError, match="核对|出库|目标"):
        policy.execution_plan(flow({**CHECK, **change}))
