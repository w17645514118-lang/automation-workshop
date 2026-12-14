from contextlib import closing
import json
import sqlite3
from unittest.mock import patch
from uuid import uuid4

from app.main import create_app
from app.modules.automation import register_automation
from tests.authenticated_client import AuthenticatedClient


def test_only_positive_historical_sop_native_provenance_blocks_active_paths(tmp_path):
    app = create_app(data_root=tmp_path, modules=[register_automation])
    database = tmp_path / "automation" / "automation.db"
    prefix = "/api/automation"
    with AuthenticatedClient(app) as client:
        sample = client.post(prefix + "/sample").raise_for_status().json()["id"]
        uploaded, revision, trial, legacy_trial = (uuid4().hex for _ in range(4))
        publish_trial = uuid4().hex
        with closing(sqlite3.connect(database)) as db, db:
            raw, = db.execute("SELECT payload FROM items WHERE id=?", (sample,)).fetchone()
            sample_body = json.loads(raw)
            owner = sample_body["account"]
            upload_body = {**sample_body, "source_name": "legacy-secret-sop.docx", "original": uploaded}
            db.execute("INSERT INTO items VALUES(?,'draft',?)", (uploaded, json.dumps(upload_body)))
            db.execute("INSERT INTO items VALUES(?,'draft',?)", (revision, json.dumps(upload_body)))
            evidence = {"account": owner, "source": revision, "kind": "trial", "mode": "live",
                        "status": "finished", "expected": "completed",
                        "result": {"status": "completed"}, "events": [{"intent": "synthetic prior intent"}]}
            for identifier, body in ((trial, evidence), (publish_trial, {**evidence, "source": uploaded}),
                                     (legacy_trial, {**evidence, "account": "unrelated"})):
                db.execute("INSERT INTO items VALUES(?,'run',?)", (identifier, json.dumps(body)))
            record = {"account": owner, "flow": upload_body["flow"], "trial": trial,
                      "mode": "live", "ownership": uploaded}
            db.execute("INSERT INTO items VALUES(?,'app',?)", ("published-" + revision, json.dumps(record)))
            db.execute("INSERT INTO items VALUES(?,'app',?)",
                       ("published-" + uploaded, json.dumps({**record, "trial": legacy_trial})))
        activate = {"paperOrder": "MO-0000000042"}
        with patch("app.modules.automation.api.browser_env", side_effect=ValueError("synthetic transport disabled")) as env, \
                patch("app.modules.automation.api.Browser") as browser:
            def live_draft(identifier, **opts):
                return client.post(f"{prefix}/drafts/{identifier}/trials", json={**activate, **opts})

            def live_app(identifier, **opts):
                return client.post(f"{prefix}/apps/published-{identifier}/runs", json={**activate, **opts})

            denied = [
                live_draft(uploaded),
                client.post(f"{prefix}/drafts/{uploaded}/publish",
                            params={"trial_id": publish_trial, "confirmed": "true"}),
                live_app(revision),
            ]
            assert [response.status_code for response in denied] == [409, 409, 409]
            for response in denied:
                assert "legacy-secret" not in response.text
                assert uploaded not in response.text and revision not in response.text and trial not in response.text
            env.assert_not_called()
            browser.assert_not_called()

            for response in (live_draft(sample), live_draft(uploaded, preview=True),
                             live_app(uploaded), live_app(revision, preview=True)):
                assert response.status_code == 422
                assert response.json()["detail"] == "synthetic transport disabled"
            assert env.call_count == 4
            assert live_draft(uploaded, simulate=True).status_code == 200
            assert live_app(revision, simulate=True).status_code == 200
            browser.assert_not_called()
        assert client.get(f"{prefix}/drafts/{revision}").status_code == 200
        assert client.get(f"{prefix}/runs/{trial}").status_code == 200
        assert client.get(f"{prefix}/apps/published-{revision}/runs").status_code == 200
