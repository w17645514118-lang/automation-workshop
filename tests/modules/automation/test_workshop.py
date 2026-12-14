import unittest
from app.modules.automation.workshop import order_number, outcome, SAMPLE, execute

class Driver:
    def __init__(self, shortage=False):
        self.shortage = shortage
        self.calls = []

    def call(self, action, target, value=None):
        self.calls.append(action)
        if action == 'read':
            return 'LL-TEST-1'
        if action == 'classify_u9':
            return dict(approved=not self.shortage, shortage=self.shortage, slip='LL-TEST-1', order='MO-0000000120')
        return True

class WorkflowTests(unittest.TestCase):
    def test_order(self):
        self.assertEqual(order_number('MO-0000000120-1'), 'MO-0000000120')
        with self.assertRaises(ValueError):
            order_number('MO-000000O120-1')

    def test_inventory_has_priority(self):
        self.assertEqual(outcome({'approved': True, 'shortage': True, 'slip': 'LL-001'}), 'skipped')
        self.assertEqual(outcome({'approved': True, 'slip': ''}), 'review')

    def test_full_flow(self):
        for shortage, status in [(False, 'completed'), (True, 'skipped')]:
            driver = Driver(shortage)
            result = execute(SAMPLE, {'paperOrder':'MO-0000000120-1'}, driver, lambda _:None, writes=True)
            self.assertEqual(result['status'], status)
            self.assertEqual(result['values']['order'], 'MO-0000000120')
            self.assertEqual(driver.calls.count('write'), 3)


    def test_create_trial_publish_and_reuse(self):
        import io
        import tempfile
        import time
        import zipfile
        from unittest.mock import patch

        from fastapi.testclient import TestClient
        from openpyxl import load_workbook
        from .fixture import create_app

        word = io.BytesIO()
        with zipfile.ZipFile(word, "w") as archive:
            archive.writestr("word/document.xml", "<document><p><t>佳尔灵领料操作说明</t></p></document>")

        def wait(client, token):
            for _ in range(200):
                result = client.get("/api/automation/runs/" + token).json()
                if result["status"] == "finished":
                    return result
                time.sleep(.02)
            self.fail("没有收到结果")

        with tempfile.TemporaryDirectory() as root, TestClient(create_app(root)) as client:
            prefix = "/api/automation"
            with patch("app.modules.automation.workshop.company_model", return_value=SAMPLE.model_dump()) as gateway:
                draft = client.post(prefix+"/drafts",files={"file":("flow.docx",word.getvalue())})
                self.assertEqual(draft.status_code,422,draft.text)
                self.assertIn("佳尔灵领料操作说明",gateway.call_args.args[1])
            native = client.post(prefix + "/sample").raise_for_status().json()
            self.assertEqual(native["flow"]["input"], "u9_dispatch")
            key = native["id"]
            payload = {"paperOrder":"MO-0000000120-1","simulate":True}
            trial = client.post(f"{prefix}/drafts/{key}/trials", json=payload).json()["id"]
            self.assertEqual(wait(client,trial)["result"]["status"],"completed")
            self.assertEqual(client.post(f"{prefix}/drafts/{key}/publish",params={"trial_id":trial,"confirmed":"true"}).status_code,409)
            from app.modules.automation.api import Simulation
            class FakeBrowser(Simulation):
                model_requests = 0
                def __init__(self, environment):
                    super().__init__("normal", {})
                def __enter__(self):
                    return self
                def __exit__(self, *args):
                    pass
            with patch("app.modules.automation.api.browser_env", return_value={"TARGET_URL":"test","TARGET_ALLOW_WRITES":"true"}), patch("app.modules.automation.api.Browser", FakeBrowser):
                live = client.post(f"{prefix}/drafts/{key}/trials", json={"paperOrder":"MO-0000000120-1"}).json()["id"]
                self.assertEqual(wait(client,live)["result"]["status"],"completed")
            app = client.post(f"{prefix}/drafts/{key}/publish",params={"trial_id":live,"confirmed":"true"}).json()
            self.assertEqual(client.get(prefix+"/apps").json()["apps"][0]["id"],app["id"])
            url=f'{prefix}/apps/{app["id"]}/runs'
            with patch("app.modules.automation.api.browser_env", return_value={"TARGET_URL":"test","TARGET_ALLOW_WRITES":"true"}), patch("app.modules.automation.api.Browser", FakeBrowser):
                duplicate = client.post(url,json={"paperOrder":"MO-0000000120-1"}).json()["id"]
                self.assertEqual(wait(client,duplicate)["result"]["status"],"failed")
            again=client.post(url,json={**payload,"scenario":"shortage"}).json()["id"]
            self.assertEqual(wait(client,again)["result"]["status"],"skipped")
            report=client.get(f"{prefix}/runs/{again}/ledger")
            workbook=load_workbook(io.BytesIO(report.content))
            self.assertEqual(workbook["已完成"].max_row,1)
            self.assertEqual(workbook["处理明细"]["B2"].value,"MO-0000000120")

if __name__ == '__main__':
    unittest.main()