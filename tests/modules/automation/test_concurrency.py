import threading
import time
from unittest.mock import patch

from fastapi.testclient import TestClient

from .fixture import create_app
from app.modules.automation.api import Simulation


def test_two_automation_jobs_run_and_third_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOMATION_MAX_CONCURRENT_RUNS", "2")
    release = threading.Event()
    entered = threading.Barrier(3)

    class Browser(Simulation):
        model_requests = 0

        def __init__(self, environment):
            super().__init__("normal", {})

        def __enter__(self):
            entered.wait(timeout=5)
            assert release.wait(timeout=5)
            return self

        def __exit__(self, *args):
            pass

    with TestClient(create_app(tmp_path)) as client:
        base = "/api/automation"
        draft = client.post(base + "/sample").json()["id"]
        url = base + f"/drafts/{draft}/trials"
        with patch("app.modules.automation.api.browser_env", return_value={"TARGET_URL":"test","TARGET_ALLOW_WRITES":"true"}), patch("app.modules.automation.api.Browser", Browser):
            try:
                jobs = [client.post(url, json={"paperOrder":paper})
                        for paper in ("MO-0000000120-1","MO-0000000121-1")]
                assert [job.status_code for job in jobs] == [200, 200]
                entered.wait(timeout=5)
                assert client.post(url, json={"paperOrder":"MO-0000000122-1"}).status_code == 409
            finally:
                release.set()

            for job in jobs:
                for _ in range(100):
                    result = client.get(base + "/runs/" + job.json()["id"]).json()
                    if result["status"] == "finished":
                        break
                    time.sleep(.02)
                assert result["result"]["status"] == "completed"

