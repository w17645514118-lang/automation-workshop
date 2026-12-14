import base64
import io
import tempfile
import time
import unittest
import zipfile
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import Workbook

from .fixture import create_app


def workbook(values):
    book = Workbook()
    book.active.append(["供应商", "月份"])
    book.active.append([values["supplier"], values["month"]])
    stream = io.BytesIO()
    book.save(stream)
    return base64.b64encode(stream.getvalue()).decode()


FLOW = {
    "title": "供应商对账单下载", "input": "fields", "fields": ["supplier", "month"],
    "steps": [
        {"action": "fill", "target": "供应商", "field": "supplier"},
        {"action": "fill", "target": "结算月份", "field": "month"},
        {"action": "click", "target": "查询"},
        {"action": "read", "target": "查询结果状态", "field": "availability"},
        {"action": "stop_if", "target": "没有对账单", "field": "availability", "value": "无记录"},
        {"action": "download", "target": "导出 Excel", "field": "statement"},
        {"action": "verify_xlsx", "target": "核对对账单", "field": "statement",
         "columns": {"供应商": "supplier", "月份": "month"}},
    ]
}


class GenericWorkflowTests(unittest.TestCase):
    def test_second_document_can_generate_trial_publish_and_reuse(self):
        word = io.BytesIO()
        with zipfile.ZipFile(word, "w") as archive:
            archive.writestr("word/document.xml", "<document><p><t>从采购系统查询供应商和月份，下载并核对 Excel</t></p></document>")
        with tempfile.TemporaryDirectory() as root, TestClient(create_app(root)) as client:
            prefix = "/api/automation"
            with patch("app.modules.automation.workshop.company_model", return_value=FLOW) as model:
                draft = client.post(prefix+"/drafts", files={"file":("statement.docx",word.getvalue())},
                                    data={"target_id": "purchase"})
                self.assertEqual(draft.status_code, 200, draft.text)
                self.assertIn("从采购系统", model.call_args.args[1])
                self.assertNotIn("单春飞", model.call_args.args[0])
            draft_id = draft.json()["id"]

            def run(url, supplier, availability, mismatch=False):
                fields = {"supplier":supplier,"month":"2026-11"}
                report = workbook({**fields,"supplier":"其他供应商"} if mismatch else fields)
                payload = {"fields":fields,"simulate":True,"fixtures":{
                    "availability":availability, "statement":report
                }}
                response = client.post(prefix+url, json=payload)
                self.assertEqual(response.status_code, 200, response.text)
                key = response.json()["id"]
                for _ in range(200):
                    result = client.get(f"{prefix}/runs/{key}").json()
                    if result["status"] == "finished":
                        return key, result
                    time.sleep(.01)
                self.fail("任务未结束")

            trials = f"/drafts/{draft_id}/trials"
            key, verified = run(trials, "供应商甲", "有记录")
            self.assertEqual(verified["result"]["status"],"completed")
            _, skipped = run(trials, "供应商甲", "无记录")
            self.assertEqual(skipped["result"]["status"],"skipped")
            _, rejected = run(trials, "供应商甲", "有记录", mismatch=True)
            self.assertEqual(rejected["result"]["status"],"failed")
            rejected_publish = client.post(f"{prefix}/drafts/{draft_id}/publish", params={"trial_id":key,"confirmed":"true"})
            self.assertEqual(rejected_publish.status_code, 409)

            from app.modules.automation.api import Simulation
            class FakeBrowser(Simulation):
                model_requests = 0
                def __init__(self, environment):
                    super().__init__("normal", {"availability":"有记录", "statement":workbook({"supplier":"供应商甲","month":"2026-11"})})
                def __enter__(self):
                    return self
                def __exit__(self, *args):
                    pass

            with patch("app.modules.automation.api.browser_env", return_value={"TARGET_URL":"test"}), patch("app.modules.automation.api.Browser", FakeBrowser):
                live = client.post(prefix+trials, json={"fields":{"supplier":"供应商甲","month":"2026-11"}})
                self.assertEqual(live.status_code, 200, live.text)
                key = live.json()["id"]
                for _ in range(200):
                    verified = client.get(f"{prefix}/runs/{key}").json()
                    if verified["status"] == "finished":
                        break
                    time.sleep(.01)
                self.assertEqual(verified["result"]["status"], "completed")
            published = client.post(f"{prefix}/drafts/{draft_id}/publish",params={"trial_id":key,"confirmed":"true"})
            self.assertEqual(published.status_code,200,published.text)
            app_id = published.json()["id"]
            key, result = run(f"/apps/{app_id}/runs","供应商乙","有记录")
            self.assertEqual(result["result"]["status"],"completed")
            self.assertEqual(result["result"]["values"]["supplier"],"供应商乙")
            artifact = client.get(f"{prefix}/runs/{key}/files/statement")
            self.assertEqual(artifact.status_code,200,artifact.text)
            self.assertTrue(artifact.content.startswith(b"PK"))


    def test_generic_revision_sends_evidence_in_one_model_request(self):
        word = io.BytesIO()
        with zipfile.ZipFile(word, "w") as archive:
            archive.writestr("word/document.xml", "<document><p><t>采购系统对账查询</t></p></document>")
        with tempfile.TemporaryDirectory() as root, TestClient(create_app(root)) as client, \
                patch("app.modules.automation.workshop.company_model", return_value=FLOW) as model:
            draft = client.post("/api/automation/drafts", files={"file":("statement.docx",word.getvalue())})
            self.assertEqual(draft.status_code, 200, draft.text)
            model.reset_mock()
            result = client.post(
                f"/api/automation/drafts/{draft.json()['id']}/revise",
                data={"notes":"查询按钮只在对账弹窗里"},
                files={"evidence":("failure.png",b"png-test","image/png")},
            )
            self.assertEqual(result.status_code, 200, result.text)
            self.assertNotEqual(result.json()["id"],draft.json()["id"])
            self.assertEqual(model.call_count,1)
            self.assertIn("查询按钮只在对账弹窗里",model.call_args.args[1])
            self.assertTrue(model.call_args.args[2][0].startswith("data:image/png;base64,"))


    def test_revision_reuses_verified_prefix(self):
        original={**FLOW,"steps":[{"action":"assert","target":"已核验的输入控件","control_id":"known-input"},
                                  *FLOW["steps"]]}
        from app.modules.automation.workshop import generate
        with patch("app.modules.automation.workshop.company_model", return_value=FLOW) as model:
            revised=generate({"text":"采购查询","images":[]},"只修订后半段",original,keep_prefix=1)
        self.assertEqual(revised.steps[0].control_id,"known-input")
        self.assertEqual(revised.steps[1].action,"fill")
        self.assertEqual(len(revised.steps),len(original["steps"]))
        self.assertEqual(model.call_count,1)

    def test_document_generation_and_revisions_cannot_promote_to_native_u9(self):
        from contextlib import closing
        from pathlib import Path
        import sqlite3

        from app.main import create_app as mount_platform
        from app.modules.automation import register_automation
        from app.modules.automation.workshop import SAMPLE
        from tests.authenticated_client import AuthenticatedClient

        word = io.BytesIO()
        with zipfile.ZipFile(word, "w") as archive:
            archive.writestr("word/document.xml",
                             "<document><p><t>Read-only synthetic statement procedure</t></p></document>")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            app = mount_platform(data_root=root, modules=[register_automation])
            with AuthenticatedClient(app) as client, \
                    patch("app.modules.automation.api.Browser") as browser, \
                    patch("app.modules.automation.workshop.company_model") as model:
                prefix = "/api/automation"
                upload = {"file": ("statement.docx", word.getvalue())}
                native = client.post(prefix + "/sample").raise_for_status().json()
                self.assertEqual(native["flow"]["input"], "u9_dispatch")
                model.assert_not_called()
                model.return_value = FLOW
                generic = client.post(prefix + "/drafts", files=upload).raise_for_status().json()
                self.assertEqual(generic["flow"]["input"], "fields")
                with closing(sqlite3.connect(root / "automation" / "automation.db")) as db:
                    before = db.execute("SELECT * FROM items ORDER BY id").fetchall()
                model.return_value = SAMPLE.model_dump()
                created = client.post(prefix + "/drafts", files=upload)
                revised = client.post(prefix + "/drafts/" + generic["id"] + "/revise", data={"notes": "change"})
                model.return_value = {
                    "input": "u9_dispatch",
                    "steps": [{"action": "wait", "target": "valid generic suffix"}],
                }
                partial = client.post(prefix + "/drafts/" + generic["id"] + "/revise",
                                      data={"notes": "change suffix", "keep_prefix": 1})
                self.assertEqual([response.status_code for response in (created, revised, partial)],
                                 [422, 422, 422])
                for response in (created, revised, partial):
                    self.assertNotIn("u9_dispatch", response.text)
                    self.assertNotIn("佳尔灵", response.text)
                before_change = client.get(prefix + "/drafts/" + generic["id"]).raise_for_status().json()
                self.assertEqual(before_change["flow"]["input"], "fields")
                browser.assert_not_called()
                with closing(sqlite3.connect(root / "automation" / "automation.db")) as db:
                    self.assertEqual(db.execute("SELECT * FROM items ORDER BY id").fetchall(), before)
                    self.assertEqual(db.execute("SELECT count(*) FROM writes").fetchone(), (0,))

                model.return_value = {"steps": [{"action": "wait", "target": "valid generic suffix"}]}
                allowed_suffix = client.post(prefix + "/drafts/" + generic["id"] + "/revise",
                                             data={"notes": "normal suffix", "keep_prefix": 1})
                self.assertEqual(allowed_suffix.raise_for_status().json()["flow"]["input"], "fields")
                model.return_value = SAMPLE.model_dump()
                allowed_native = client.post(prefix + "/drafts/" + native["id"] + "/revise",
                                             data={"notes": "preserve native mode"})
                self.assertEqual(allowed_native.raise_for_status().json()["flow"]["input"], "u9_dispatch")
                browser.assert_not_called()
