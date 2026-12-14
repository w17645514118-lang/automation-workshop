"""Mounted employee SOP text uses the existing draft generator without real providers."""
import io
import json
import zipfile
from unittest.mock import Mock

from fastapi.testclient import TestClient

from app.main import create_app
from app.modules.automation import api, register_automation, workshop
from tests.authenticated_client import AuthenticatedClient


_ROUTE = "/api/automation/drafts"
_FLOW = {"title": "合成 SOP", "input": "fields", "fields": [],
         "steps": [{"action": "wait", "target": "等待清单载入"}]}


def _word():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("word/document.xml", "<document><p><t>文档业务规则</t></p></document>")
    return stream.getvalue()


def test_employee_text_and_existing_document_each_make_an_owned_draft(tmp_path, monkeypatch):
    model = Mock(return_value=_FLOW)
    browser = Mock(side_effect=AssertionError("draft creation must not open target"))
    monkeypatch.setattr(workshop, "company_model", model)
    monkeypatch.setattr(api, "Browser", browser)
    app = create_app(data_root=tmp_path, modules=[register_automation])
    description = "先核对清单是否载入，\r\n缺数据时标记人工确认。"
    with AuthenticatedClient(app) as owner, AuthenticatedClient(app) as other:
        private_text = owner.post(_ROUTE, data={"text": f"  {description} ", "notes": "补充检查"})
        draft = private_text.raise_for_status().json()
        assert draft["flow"]["input"] == "fields"
        context = json.loads(model.call_args.args[1])
        assert "每一步必须包含 action 和非空 target" in model.call_args.args[0]
        assert context["document"] == description.replace("\r\n", "\n")
        assert context["feedback"] == "补充检查"
        assert model.call_args.args[2] == []

        detail_path = f"{_ROUTE}/{draft['id']}"
        detail = owner.get(detail_path).raise_for_status().json()
        assert detail["source_kind"] == "text" and detail["source_name"] is None
        assert detail["trials"] == []  # creating a draft does not run it
        assert other.get(detail_path).status_code == 404
        assert other.post(detail_path + "/revise", data={"notes": "另一个员工"}).status_code == 404
        assert owner.get(_ROUTE).json()["groups"][0]["latest"]["source_kind"] == "text"
        revised = owner.post(detail_path + "/revise", data={"notes": "修订合成说明"}).raise_for_status().json()
        assert revised["id"] != draft["id"]
        assert json.loads(model.call_args.args[1])["document"] == context["document"]
        assert owner.get(f"{_ROUTE}/{revised['id']}").json()["source_kind"] == "text"

        doc = owner.post(_ROUTE, files={"file": ("source.docx", _word())}).raise_for_status().json()
        assert json.loads(model.call_args.args[1])["document"] == "文档业务规则"
        assert owner.get(f"{_ROUTE}/{doc['id']}").json()["source_name"] == "source.docx"
        assert model.call_count == 3
    browser.assert_not_called()


def test_invalid_or_unauthenticated_text_never_enters_generation(tmp_path, monkeypatch):
    model = Mock(side_effect=AssertionError("invalid request must not call model"))
    monkeypatch.setattr(workshop, "company_model", model)
    app = create_app(data_root=tmp_path, modules=[register_automation])
    with TestClient(app) as anonymous:
        assert anonymous.post(_ROUTE, data={"text": "合成文字"}).status_code == 401
    with AuthenticatedClient(app) as owner:
        for data in ({}, {"text": ""}, {"text": " \n "}, {"text": "文"*2731}, {"text": "x"*8193},
                     {"text": "等待\0操作"}, {"text": "读取\u202e流程"}):
            assert owner.post(_ROUTE, data=data).status_code == 422
        for text in ("", "同时提供两种来源"):
            assert owner.post(_ROUTE, data={"text": text},
                              files={"file": ("source.docx", _word())}).status_code == 422
        assert owner.post(_ROUTE, files=[("text", (None, "第一份")), ("text", (None, "第二份"))]).status_code == 422
        assert owner.get(_ROUTE).json()["groups"] == []
    model.assert_not_called()


def test_uploaded_utf8_sop_uses_employee_draft_and_preserves_ownership(tmp_path, monkeypatch):
    model = Mock(return_value=_FLOW)
    monkeypatch.setattr(workshop, "company_model", model)
    app = create_app(data_root=tmp_path, modules=[register_automation])
    with AuthenticatedClient(app) as owner, AuthenticatedClient(app) as other:
        for name in ("说明.txt", "说明.md"):
            raw = "  核对清单\r\n异常进入人工复核。  ".encode("utf-8-sig")
            draft = owner.post(_ROUTE, files={"file": (name, raw)}).raise_for_status().json()
            assert json.loads(model.call_args.args[1])["document"] == "核对清单\n异常进入人工复核。"
            detail = f"{_ROUTE}/{draft['id']}"
            assert owner.get(detail).raise_for_status().json()["source_name"] == name
            assert other.get(detail).status_code == 404
        for rejected in (b"\xff", b"a\0b", b" ", b"x"*8193):
            assert owner.post(_ROUTE, files={"file": ("bad.txt", rejected)}).status_code == 422
    assert model.call_count == 2


def test_withdrawal_stops_new_draft_work_but_keeps_owned_history(tmp_path, monkeypatch):
    import time
    from uuid import uuid4

    from app.platform.admin.security import bootstrap

    model = Mock(return_value=_FLOW)
    recognize = Mock(return_value="MO-0000000001-1")
    monkeypatch.setattr(workshop, "company_model", model)
    monkeypatch.setattr(api, "recognize", recognize)
    app = create_app(data_root=tmp_path, modules=[register_automation])
    with AuthenticatedClient(app) as employee, AuthenticatedClient(app, role="admin") as admin:
        account = employee.get("/api/account/me").json()["username"]
        admin_account = admin.get("/api/account/me").json()["username"]
        bootstrap(tmp_path, admin_account, "automation-permission-test", int(time.time()) + 600)
        department = {"department_id": "automation-test"}

        def administer(path, revision, **payload):
            return admin.post("/api/v1/admin/" + path, json={
                "request_id": str(uuid4()), "reason": "Automation permission test", "revision": revision,
                **department, **payload,
            }).raise_for_status().json()

        administer("departments", 0, label="Automation test")
        members = admin.get("/api/v1/admin/members").raise_for_status().json()["items"]
        principal, = (member["principal_id"] for member in members if member["account"] == account)
        administer("memberships", 0, principal_id=principal)
        grant = {"principal_id": principal, "agent_id": "automation", "agent_version": "1"}
        administer("app-grants", 0, enabled=True, **grant)

        source = employee.post(_ROUTE, data={"text": "核对合成清单"}).raise_for_status().json()
        draft_path = f"{_ROUTE}/{source['id']}"
        trial = employee.post(draft_path + "/trials", json={"simulate": True}).raise_for_status().json()
        history_path = "/api/automation/runs/" + trial["id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            before = employee.get(history_path).raise_for_status().json()
            if before["status"] == "finished":
                break
            time.sleep(.02)
        assert before["status"] == "finished"

        administer("app-grants", 1, enabled=False, **grant)
        assert employee.get("/api/automation/apps").status_code == 404
        assert employee.get(draft_path).raise_for_status().json()["id"] == source["id"]
        assert employee.get(history_path).raise_for_status().json()["result"] == before["result"]
        groups = employee.get(_ROUTE).raise_for_status().json()["groups"]
        assert [group["id"] for group in groups] == [source["id"]]

        model.reset_mock()
        attempts = {
            "text": employee.post(_ROUTE, data={"text": "核对合成清单"}),
            "document": employee.post(_ROUTE, files={"file": ("source.docx", _word())}),
            "sample": employee.post("/api/automation/sample"),
            "revision": employee.post(draft_path + "/revise", data={"notes": "修订合成说明"}),
            "bindings": employee.post(draft_path + "/bindings", json={"controls": []}),
            "recognition": employee.post("/api/automation/recognize", files={"file": ("test.png", b"test", "image/png")}),
            "trial": employee.post(draft_path + "/trials", json={"simulate": True}),
            "publish": employee.post(draft_path + "/publish", params={"trial_id": trial["id"], "confirmed": "true"}),
        }
        assert {name: reply.status_code for name, reply in attempts.items()} == dict.fromkeys(attempts, 404)
        model.assert_not_called()
        recognize.assert_not_called()

        administer("app-grants", 2, enabled=True, **grant)
        assert employee.post("/api/automation/sample").status_code == 200
