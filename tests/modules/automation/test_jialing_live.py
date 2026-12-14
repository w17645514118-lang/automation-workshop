from io import BytesIO
from time import monotonic, sleep
from unittest.mock import patch

import pytest
from openpyxl import load_workbook

from app.main import create_app
from tests.authenticated_client import AuthenticatedClient

APP = "/api/automation/apps/builtin-jialing-v1"
RUNS = "/api/automation/runs"
ORDER = "MO-0000000120"
SLIP = "LL-TEST-120"


@pytest.fixture
def target(monkeypatch):
    for key, val in {
        "URL": "http://127.0.0.1:9120/u9",
        "USER": "employee",
        "PASSWORD": "test-only",
        "ISSUER": "仓库测试员",
        "ISSUER_CODE": "9000000001",
        "ALLOW_WRITES": "true",
    }.items():
        monkeypatch.setenv("TARGET_JIALING_" + key, val)


def wait(client, identifier):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        state = client.get(f"{RUNS}/{identifier}").raise_for_status().json()
        if state["status"] == "finished":
            return state
        sleep(.01)
    raise AssertionError("佳尔灵实机任务未结束")


def post(client, **kw):
    return client.post(APP + "/runs", json={
        "fields": {"paper_work_order_no": ORDER + "-1"}, "confirm_write": True, **kw,
    })


class IsolatedU9:
    """The external U9 boundary is replaced; authorization, history and ledger are real."""
    model_requests = 0

    def __init__(self, environment):
        self.slip = ""
        self.state = ""
        self.issuer = ""
        self.stock = [{"line": 10, "expected": 5, "actual": 5, "available": 20},
                      {"line": 20, "expected": 10, "actual": 10, "available": 21}]

    def __enter__(self):
        return self

    def __exit__(self, *error):
        pass

    def call(self, action, target, value=None):
        if action == "screenshot":
            return "data:image/jpeg;base64,AA=="
        assert action == "jialing"
        assert target not in {"existing", "open_existing", "stock"}
        if target == "order":
            return {"order": ORDER, "state": "开工"}
        if target == "prepare":
            return {"order": ORDER, "ready": True}
        if target == "generate":
            self.slip, self.state = SLIP, "开立"
        if target == "quantities":
            return {"order": ORDER, "slip": self.slip, "rows": self.stock}
        if target == "issuer":
            self.issuer = "仓库测试员"
        if target == "submit":
            self.state = "核准中"
        if target == "approve":
            self.state = "关闭"
        return {
            "order": ORDER, "slip": self.slip, "state": self.state, "issuer": self.issuer,
            "receipt": {"generate": "批量发料生成领料单:" + SLIP, "save": "数据记录已保存成功！",
                        "submit": "当前数据记录提交操作成功！", "approve": "当前数据记录通过审核！"}.get(target, ""),
        }


def test_employee_runs_real_mode_and_downloads_completed_u9_receipt(tmp_path, target):
    with AuthenticatedClient(create_app(data_root=tmp_path)) as employee:
        detail = employee.get(APP).raise_for_status().json()
        assert detail.get("run_modes") == ["simulation", "preview", "live"]
        assert post(employee, confirm_write=False).status_code == 409
        with patch("app.modules.automation.api.Browser", IsolatedU9):
            identifier = post(employee).raise_for_status().json()["id"]
            job = wait(employee, identifier)
        assert job["mode"] == "live" and job["model_requests"] == 0
        assert job["result"]["status"] == "completed"
        assert job["result"]["values"]["slip"] == SLIP
        assert job["result"]["values"]["state"] == "关闭"
        assert [e["intent"] for e in job["events"] if "intent" in e] == ["非成套领料", "保存", "提交", "审核"]
        assert job["result"]["values"]["quantity"] == 15
        xlsx = employee.get(f"{RUNS}/{identifier}/ledger").raise_for_status().content
        sheet = load_workbook(BytesIO(xlsx), read_only=True)["已完成"]
        assert list(sheet.values)[1][:4] == (ORDER + "-1", ORDER, SLIP, "completed")


def test_duplicate_uses_normalized_order_and_stops_before_generation(tmp_path, target):
    with AuthenticatedClient(create_app(data_root=tmp_path)) as employee:
        with patch("app.modules.automation.api.Browser", IsolatedU9):
            first = wait(employee, post(employee).raise_for_status().json()["id"])
            assert first["result"]["status"] == "completed"
            again = post(employee, fields={"paper_work_order_no": ORDER}).raise_for_status().json()["id"]
            job = wait(employee, again)
        assert job["result"]["status"] == "review"
        assert job["recovery"]["reason_code"] == "LIVE_WRITE_ALREADY_RECORDED"
        assert not any(e.get("intent") for e in job["events"])


def test_approved_jialing_sop_reaches_fixed_employee_task_through_upload(tmp_path, target):
    from io import BytesIO
    from zipfile import ZipFile

    source = BytesIO()
    with ZipFile(source, "w") as doc:
        doc.writestr("word/document.xml", """<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
<w:body><w:p><w:r><w:t>宁波佳尔灵部品库生产领料。查生产订单，进入非成套领料，
选择发料人，保存，提交，再审核。库存不足跳过。</w:t></w:r></w:p></w:body></w:document>""")
    form = {"file": ("领料流程.docx", source.getvalue())}
    with AuthenticatedClient(create_app(data_root=tmp_path)) as employee:
        with patch("app.modules.automation.workshop.company_model", side_effect=AssertionError("private SOP left server")):
            draft = employee.post("/api/automation/drafts", files=form).raise_for_status().json()["id"]
        base = "/api/automation/drafts/" + draft
        choices = employee.get(base).raise_for_status().json()
        assert choices["runtime_profile"] == "jialing"
        assert choices["run_modes"] == ["simulation", "preview", "live"]
        inputs = {"fields": {"paper_work_order_no": ORDER}, "confirm_write": True}
        with patch("app.modules.automation.api.Browser", IsolatedU9):
            job = employee.post(base + "/trials", json=inputs).raise_for_status().json()["id"]
            assert wait(employee, job)["result"]["status"] == "completed"
            published = employee.post(base + "/publish", params={"trial_id": job, "confirmed": True}).raise_for_status().json()["id"]
            version = employee.get(f"/api/automation/apps/{published}").raise_for_status().json()
            assert version["runtime_profile"] == "jialing"


def test_sop_preview_checks_the_right_menu_and_never_generates_a_slip(tmp_path, target):
    class Preview(IsolatedU9):
        def call(self, action, target, value=None):
            assert action == "screenshot" or target in {"order", "prepare"}
            return super().call(action, target, value)

    with AuthenticatedClient(create_app(data_root=tmp_path)) as employee:
        draft = employee.post("/api/automation/drafts", data={"text":
            "佳尔灵生产订单：非成套领料，选择发料人，保存、提交、审核。"}).raise_for_status().json()["id"]
        base = f"/api/automation/drafts/{draft}"
        fields = {"paper_work_order_no": ORDER}
        with patch("app.modules.automation.api.Browser", Preview):
            preview = employee.post(base + "/trials", json={"fields": fields, "preview": True}).raise_for_status().json()["id"]
            job = wait(employee, preview)
            assert job["result"]["status"] == "eligible"
            assert job["result"]["values"].get("slip") is None
            assert [e["target"] for e in job["events"] if e.get("step")] == [
                "精确查找生产订单", "打开后续处理并核对非成套领料入口",
            ]
            detail = employee.get(base).raise_for_status().json()
            assert not any(event.get("intent") for event in job["events"])
            assert not detail["trials"][0]["publishable"]
            publish = employee.post(base + "/publish", params={"trial_id": preview, "confirmed": True})
            assert publish.status_code == 409


def test_completed_production_order_stops_before_opening_the_issue_menu(tmp_path, target):
    class CompletedOrder(IsolatedU9):
        def call(self, action, target, value=None):
            if action == "screenshot":
                return super().call(action, target, value)
            assert target == "order"
            return {"order": ORDER, "state": "完工"}

    with AuthenticatedClient(create_app(data_root=tmp_path)) as employee:
        with patch("app.modules.automation.api.Browser", CompletedOrder):
            identifier = post(employee).raise_for_status().json()["id"]
            job = wait(employee, identifier)
        assert job["result"]["status"] == "skipped"
        assert job["result"]["values"]["production_state"] == "完工"
        assert not any(event.get("intent") for event in job["events"])


def test_read_only_sop_cannot_compile_to_a_write_profile():
    from app.modules.automation.jialing_execution import matches_sop

    sop = {"text": "佳尔灵：查询生产订单，查看非成套领料和发料人。停在保存前，不保存、不提交、不审核。"}
    assert not matches_sop(sop, "default")
