from io import BytesIO
from time import monotonic, sleep

from openpyxl import load_workbook

from app.main import create_app
from tests.authenticated_client import AuthenticatedClient

PREFIX = "/api/automation"
APP = "builtin-jialing-v1"
ORDER = "MO-0000000120"


def run(client, scenario):
    response = client.post(f"{PREFIX}/apps/{APP}/runs", json={
        "simulate": True, "fields": {"paper_work_order_no": ORDER}, "scenario": scenario,
    }).raise_for_status()
    identifier = response.json()["id"]
    deadline = monotonic() + 4
    while monotonic() < deadline:
        job = client.get(f"{PREFIX}/runs/{identifier}").raise_for_status().json()
        if job["status"] == "finished":
            return identifier, job
        sleep(.02)
    raise AssertionError("本机模拟未结束")


def test_fixed_jialing_app_simulation_and_restart(tmp_path):
    app = create_app(data_root=tmp_path)
    with AuthenticatedClient(app) as employee, AuthenticatedClient(app) as other:
        own = employee.post(PREFIX + "/sample").raise_for_status().json()["id"]
        assert employee.get(PREFIX + "/apps").json() == {"apps": []}
        catalog = employee.get(PREFIX + "/apps", params={"include_builtin": True}).raise_for_status().json()
        assert [(item["id"], item["version"], item["mode"]) for item in catalog["apps"]] == [(APP, 1, "simulation")]
        detail = employee.get(f"{PREFIX}/apps/{APP}").raise_for_status().json()
        assert detail["flow"]["fields"] == ["paper_work_order_no"]
        assert detail["flow"]["title"] == "佳尔灵部品库生产领料"
        assert employee.post(f"{PREFIX}/apps/{APP}/runs", json={"simulate": False}).status_code == 409
        assert employee.post(f"{PREFIX}/apps/{APP}/runs", json={"simulate": True, "preview": True}).status_code == 409
        identifiers = set()
        completed = None
        for scenario, expected in [("normal", "completed"), ("shortage", "skipped"), ("audited", "skipped")]:
            identifier, job = run(employee, scenario)
            assert job["mode"] == "simulation" and job["model_requests"] == 0
            assert job["result"]["status"] == expected
            assert job["result"]["values"]["production_order_no"] == ORDER
            intents = [item["intent"] for item in job["events"] if item.get("intent")]
            assert intents == (["保存", "提交", "审核"] if expected == "completed" else [])
            identifiers.add(identifier)
            if expected == "completed":
                completed = identifier
            assert other.get(f"{PREFIX}/runs/{identifier}").status_code == 404
        assert other.get(f"{PREFIX}/apps/{APP}/runs").json() == {"runs": []}
        cookies = employee.cookies
    with AuthenticatedClient(create_app(data_root=tmp_path), cookies=cookies) as employee:
        apps = employee.get(PREFIX + "/apps", params={"include_builtin": 1}).json()["apps"]
        assert [item["id"] for item in apps] == [APP]
        runs = employee.get(f"{PREFIX}/apps/{APP}/runs").json()["runs"]
        assert {run["id"] for run in runs} == identifiers
        response = employee.get(f"{PREFIX}/runs/{completed}/ledger").raise_for_status()
        with BytesIO(response.content) as content:
            book = load_workbook(content, read_only=True)
            try:
                rows = book["处理明细"].values
                fields = dict(zip(next(rows), next(rows)))
                assert fields["纸单工单号"] == fields["查询 MO"] == fields["命中工单号"] == ORDER
                assert fields["审核状态"] == "未审核"
                assert fields["库存状态"] == "库存充足"
                assert fields["状态"] == "模拟通过"
                assert fields["领料单号"] is None
            finally:
                book.close()
        assert employee.get(f"{PREFIX}/drafts/{own}").status_code == 200
