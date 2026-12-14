import tempfile
import time
import unittest
from fastapi.testclient import TestClient
from .fixture import create_app


class DraftLibraryTest(unittest.TestCase):
    def test_draft_history_is_independent_of_apps(self):
        with tempfile.TemporaryDirectory() as folder, TestClient(create_app(folder)) as client:
            root="/api/automation"
            a=client.post(root+"/sample").json()["id"]
            b=client.post(root+"/sample").json()["id"]
            catalog=client.get(root+"/drafts")
            self.assertEqual(catalog.status_code,200,catalog.text)
            self.assertEqual({x["id"] for x in catalog.json()["groups"]},{a,b})
            detail=client.get(f"{root}/drafts/{a}").json()
            self.assertNotIn("material",detail)
            self.assertEqual(detail["id"],a)
            self.assertEqual(client.get(root+"/apps").json(),{"apps":[]})
            trial=client.post(f"{root}/drafts/{a}/trials",json={"simulate":True,"paperOrder":"MO-0000000120-1"}).json()["id"]
            for _ in range(100):
                if client.get(f"{root}/runs/{trial}").json()["status"]=="finished":
                    break
                time.sleep(.01)
            details=client.get(f"{root}/drafts/{a}").json()
            self.assertEqual(details["trials"][0]["id"],trial)
            self.assertFalse(details["trials"][0]["publishable"])
            response=client.post(f"{root}/drafts/{a}/publish", params={"trial_id":trial,"confirmed":"true"})
            self.assertEqual(response.status_code,409)
            self.assertEqual(client.get("/automation/").status_code,200)


    def test_skipped_live_write_flow_cannot_publish(self):
        from unittest.mock import patch
        from app.modules.automation.api import Simulation
        class FakeBrowser(Simulation):
            model_requests = 0
            def __init__(self, environment):
                super().__init__("shortage", {})
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
        with tempfile.TemporaryDirectory() as folder, TestClient(create_app(folder)) as client:
            root = "/api/automation"
            draft = client.post(root + "/sample").json()["id"]
            with patch("app.modules.automation.api.browser_env", return_value={"TARGET_URL":"test","TARGET_ALLOW_WRITES":"true"}), patch("app.modules.automation.api.Browser", FakeBrowser):
                run = client.post(f"{root}/drafts/{draft}/trials", json={"paperOrder":"MO-0000000120-1","expected":"skipped"}).json()["id"]
                for _ in range(100):
                    if client.get(f"{root}/runs/{run}").json()["status"] == "finished":
                        break
                    time.sleep(.01)
            detail = client.get(f"{root}/drafts/{draft}").json()
            self.assertFalse(detail["trials"][0]["publishable"])
            self.assertEqual(client.post(f"{root}/drafts/{draft}/publish", params={"trial_id":run,"confirmed":"true"}).status_code,409)


    def test_interrupted_runs_recover_based_on_write_intent(self):
        import json, sqlite3
        with tempfile.TemporaryDirectory() as folder:
            create_app(folder)
            from contextlib import closing
            with closing(sqlite3.connect(folder+"/automation.db")) as db, db:
                for key,events in [("read",[]),("write",[{"intent":"save","reference":"X"}])]:
                    job={"status":"running","events":events,"mode":"live","kind":"trial","source":"x"}
                    db.execute("INSERT INTO items VALUES(?,?,?)",(key,"run",json.dumps(job)))
            with TestClient(create_app(folder)) as client:
                read=client.get("/api/automation/runs/read").json()
                write=client.get("/api/automation/runs/write").json()
                self.assertEqual(read["status"],"finished")
                self.assertEqual(read["result"]["status"],"failed")
                self.assertEqual(write["result"]["status"],"review")


    def test_concurrent_instances_only_one_claims_same_document(self):
        import threading
        from unittest.mock import patch
        from app.modules.automation.api import Simulation

        barrier = threading.Barrier(2)
        writes = []
        class FakeBrowser(Simulation):
            model_requests = 0
            def __init__(self, environment):
                super().__init__("normal", {})
            def __enter__(self):
                barrier.wait(timeout=5)
                return self
            def __exit__(self, *args):
                pass
            def call(self, action, target, value=None):
                if action == "write":
                    writes.append(target)
                return super().call(action, target, value)

        with tempfile.TemporaryDirectory() as folder, TestClient(create_app(folder)) as one, TestClient(create_app(folder)) as two:
            root = "/api/automation"
            draft = one.post(root + "/sample").json()["id"]
            with patch("app.modules.automation.api.browser_env", return_value={"TARGET_URL":"test","TARGET_ALLOW_WRITES":"true"}), patch("app.modules.automation.api.Browser", FakeBrowser):
                ids=[client.post(f"{root}/drafts/{draft}/trials",json={"paperOrder":"MO-0000000120-1"}).json()["id"] for client in (one,two)]
                for _ in range(200):
                    jobs=[one.get(f"{root}/runs/{key}").json() for key in ids]
                    if all(job["status"]=="finished" for job in jobs):
                        break
                    time.sleep(.01)
            self.assertEqual(sorted(job["result"]["status"] for job in jobs),["completed","failed"])
            self.assertEqual(len(writes),3)
