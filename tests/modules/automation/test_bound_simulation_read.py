"""Employee simulation uses the selected fixture even if the SOP has a browser binding."""

from time import monotonic, sleep
from unittest.mock import Mock

import httpx
import pytest

from app.main import create_app
from app.modules.automation import api, register_automation, workshop
from app.platform.workspace.accounts import provision_employee
from tests.integration.test_approved_loopback_task_pilot import platform_http

PREFIX = "/api/automation"
FLOW = {"title":"合成对账核对", "input":"fields", "fields":["expected_status"],
        "steps":[{"action":"read","target":"读取状态","control_id":"fixture-bound-status","field":"observed_status"},
                 {"action":"compare_fields","target":"核对状态","field":"observed_status","source_field":"expected_status"}]}


def forbid(*_, **__):
    raise AssertionError("Only local synthetic simulation is allowed")


def trial(client, draft_path, fixtures):
    ticket = client.post(draft_path+"/trials", json={"simulate":True, "fields":{"expected_status":"正确"},
        "fixtures":fixtures}).raise_for_status().json()
    run_path = PREFIX + "/runs/" + ticket["id"]
    deadline = monotonic() + 8
    while monotonic() < deadline:
        row = client.get(run_path).raise_for_status().json()
        if row["status"] == "finished":
            assert row["mode"] == "simulation" and row["model_requests"] == 0
            return ticket["id"], row["result"]
        sleep(.01)
    raise AssertionError("synthetic trial timed out")


def test_employee_bound_read_uses_only_given_sample_and_can_revise_mismatch(tmp_path, monkeypatch):
    app = create_app(data_root=tmp_path, modules=[register_automation], model_factory=forbid)
    for name in ("SYN-BOUND-OWNER","SYN-BOUND-OTHER"):
        provision_employee(tmp_path, name, name, "Synthetic-Only-123")
    model = Mock(side_effect=[FLOW,{**FLOW,"title":"合成修订"}])
    monkeypatch.setattr(workshop, "company_model", model)
    monkeypatch.setattr(api, "Browser", forbid)
    monkeypatch.setattr(api, "browser_env", forbid)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbid)
    with platform_http(app) as base, httpx.Client(base_url=base,trust_env=False) as owner, \
            httpx.Client(base_url=base,trust_env=False) as outsider:
        send = httpx.Client.send
        def local_send(client, request, **kwargs):
            assert str(request.url).startswith(base+"/")
            return send(client, request, **kwargs)
        monkeypatch.setattr(httpx.Client,"send",local_send)
        for client, name in ((owner,"SYN-BOUND-OWNER"),(outsider,"SYN-BOUND-OTHER")):
            client.post("/api/account/employee",json={"employee_id":name,"password":"Synthetic-Only-123"}).raise_for_status()
        draft = owner.post(PREFIX+"/drafts", data={"text":"读取合成状态并同预期核对"}).raise_for_status().json()
        parent_id = draft["id"]
        parent = PREFIX+"/drafts/"+parent_id
        assert draft["flow"]["steps"][0]["control_id"]=="fixture-bound-status"
        assert owner.get(parent).json()["trials"] == []

        _, good = trial(owner,parent,{"observed_status":"正确"})
        assert (good["status"], good["values"]["observed_status"]) == ("completed","正确")
        _, missing = trial(owner,parent,{})
        assert missing["status"]=="failed" and "请填写模拟读取值：observed_status" in missing["error"]
        assert "observed_status" not in missing["values"]
        mismatch, wrong = trial(owner,parent,{"observed_status":"有待核实"})
        assert (wrong["status"], wrong["values"]["observed_status"]) == ("failed","有待核实")
        assert "字段核对不一致" in wrong["error"]
        assert model.call_count == 1

        payload = {"notes":"保留查询，调整状态的核对规则", "run_id":mismatch}
        assert outsider.post(parent+"/revise",data=payload).status_code == 404
        assert outsider.get(PREFIX+"/runs/"+mismatch).status_code == 404
        child_id = owner.post(parent+"/revise",data=payload).raise_for_status().json()["id"]
        assert child_id != parent_id and model.call_count == 2
        assert "有待核实" in model.call_args.args[1]
        child = owner.get(PREFIX+"/drafts/"+child_id).raise_for_status().json()
        assert child["trials"] == [] and child["revision_evidence"] == {"draft_id":parent_id,"run_id":mismatch}
        assert len(owner.get(parent).json()["trials"]) == 3
        assert owner.get(PREFIX+"/apps").json()["apps"] == []


def test_nested_read_simulation_keeps_field_fixture_inside_batch():
    flow = workshop.Workflow.model_validate({"title":"合成批量", "input":"fields", "fields":["expected_status"], "steps":[
        {"action":"collect_table","target":"fixture rows","field":"table","headers":["编号"]},
        {"action":"for_each","target":"核对每条","field":"table","item_column":"编号","item_field":"item_id","steps":FLOW["steps"]},
    ]})
    inputs={"fields":{"expected_status":"正确"}}
    fixtures={"fixture rows":'[{"编号":"LOCAL-1"}]', "observed_status":"正确"}
    driver=api.Simulation("normal",fixtures)
    result=workshop.execute(flow,inputs,driver,lambda _:None,simulation=True)
    assert result["status"]=="completed" and result["batch"]==[{"item":"LOCAL-1","status":"completed","reason":None}]


def test_readonly_bound_operation_preserves_existing_driver_contract():
    flow = workshop.Workflow.model_validate(FLOW)
    driver = Mock()
    driver.call.return_value = "正确"
    result = workshop.execute(flow,{"fields":{"expected_status":"正确"}},driver,lambda _:None,
                              preview=True,require_reference=True)
    assert result["status"] == "completed"
    driver.call.assert_called_once_with("bound","fixture-bound-status",{
        "operation":"read","value":None,"description":"读取状态","strict":True,
    })


@pytest.mark.parametrize("sample", [{}, {"batch_status":"generic field sample"}], ids=["no-sample", "named-sample"])
def test_u9_batch_bound_read_preserves_legacy_simulation_over_loopback(tmp_path, monkeypatch, sample):
    legacy = workshop.Workflow.model_validate({
        "title":"合成历史领料逐单草稿", "input":"u9_dispatch", "steps":[
            {"action":"collect_table","target":"synthetic U9 rows","field":"table","headers":["编号"]},
            {"action":"for_each","target":"逐单读取","field":"table","item_column":"编号","item_field":"item_id","steps":[
                {"action":"read","target":"旧绑定","control_id":"legacy-bound-control","field":"batch_status"},
                {"action":"validate_text","target":"保留旧模拟标记","field":"batch_status","pattern":"True"},
            ]},
            {"action":"read","target":"合成领料回读","field":"slip"},
            {"action":"classify_u9","target":"合成核对"},
        ],
    })
    app = create_app(data_root=tmp_path, modules=[register_automation], model_factory=forbid)
    employee = "SYN-LEGACY-BATCH"
    provision_employee(tmp_path, employee, employee, "Synthetic-Only-123")
    monkeypatch.setattr(api, "SAMPLE", legacy)  # Seed a valid pre-existing native definition through its dedicated path.
    monkeypatch.setattr(api, "Browser", forbid)
    monkeypatch.setattr(api, "browser_env", forbid)
    monkeypatch.setattr(workshop, "company_model", forbid)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbid)
    with platform_http(app) as base, httpx.Client(base_url=base,trust_env=False) as client:
        send = httpx.Client.send
        def local_send(client, request, **kwargs):
            assert str(request.url).startswith(base+"/")
            return send(client, request, **kwargs)
        monkeypatch.setattr(httpx.Client, "send", local_send)

        client.post("/api/account/employee",json={"employee_id":employee,"password":"Synthetic-Only-123"}).raise_for_status()
        draft = client.post(PREFIX+"/sample").raise_for_status().json()
        assert draft["flow"]["input"] == "u9_dispatch"
        fixtures = {"synthetic U9 rows":'[{"编号":"LOCAL-U9-1"}]', **sample}
        ticket = client.post(PREFIX+"/drafts/"+draft["id"]+"/trials", json={
            "simulate":True, "paperOrder":"MO-0000000001-1", "fixtures":fixtures,
        }).raise_for_status().json()
        deadline = monotonic() + 8
        while monotonic() < deadline:
            run = client.get(PREFIX+"/runs/"+ticket["id"]).raise_for_status().json()
            if run["status"] == "finished":
                break
            sleep(.01)
        else:
            raise AssertionError("legacy simulation timed out")
        assert (run["mode"],run["model_requests"]) == ("simulation",0)
        result = run["result"]
        assert result["status"] == "completed", result
        assert result["batch"] == [{"item":"LOCAL-U9-1","status":"completed","reason":None}]
        assert (result["values"]["slip"],result["values"]["order"]) == ("LL-SIM-001","MO-0000000001")
