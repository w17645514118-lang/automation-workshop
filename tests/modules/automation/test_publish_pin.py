"""Mounted, authenticated SOP publication with synthetic read-only trials."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import io
import json
import sqlite3
from threading import Barrier
from time import monotonic, sleep
import zipfile

import pytest

from app.main import create_app
from app.modules.automation import register_automation
from app.modules.automation import api, workshop
from tests.authenticated_client import AuthenticatedClient


_PREFIX = "/api/automation"
_FLOW = {"title": "合成只读试跑", "input": "fields", "fields": [],
         "steps": [{"action": "wait", "target": "等待列表"}]}


class _LocalReadDriver(api.Simulation):
    model_requests = 0

    def __init__(self, environment):
        super().__init__("normal", {})

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


def _upload():
    doc = io.BytesIO()
    with zipfile.ZipFile(doc, "w") as archive:
        archive.writestr("word/document.xml", "<document><p><t>合成只读过程</t></p></document>")
    return doc.getvalue()


def _job(client, path, body):
    identifier = client.post(path, json=body).raise_for_status().json()["id"]
    deadline = monotonic() + 5
    while monotonic() < deadline:
        status = client.get(f"{_PREFIX}/runs/{identifier}").raise_for_status().json()
        if status["status"] == "finished":
            assert status["result"]["status"] == "completed"
            return identifier
        sleep(.01)
    raise AssertionError("synthetic read-only job did not finish")


@pytest.mark.parametrize("steps, direct_readonly", [
    (_FLOW["steps"], True),
    ([{"action": "click", "target": "打开列表", "control_id": "fixture"}], False),
])
def test_published_version_cannot_replace_its_first_qualified_trial(tmp_path, monkeypatch, steps, direct_readonly):
    app = create_app(data_root=tmp_path, modules=[register_automation])
    monkeypatch.setattr(workshop, "company_model", lambda *args, **kwargs: {**_FLOW, "steps": steps})
    monkeypatch.setattr(api, "browser_env", lambda target: {"TARGET_URL": "synthetic-transport-free"})
    monkeypatch.setattr(api, "Browser", _LocalReadDriver)
    db_path = tmp_path / "automation" / "automation.db"

    def row(identifier):
        with closing(sqlite3.connect(db_path)) as db:
            return db.execute("SELECT payload FROM items WHERE id=?", (identifier,)).fetchone()[0]

    with AuthenticatedClient(app) as owner, AuthenticatedClient(app) as outsider:
        draft = owner.post(f"{_PREFIX}/drafts", files={"file": ("read-only.docx", _upload())})
        draft_id = draft.raise_for_status().json()["id"]
        version = f"{_PREFIX}/drafts/{draft_id}"
        trial_a = _job(owner, version + "/trials", {})
        trial_b = _job(owner, version + "/trials", {})
        assert trial_a != trial_b
        assert {t["id"] for t in owner.get(version).json()["trials"] if t["publishable"]} == {trial_a, trial_b}

        def publish(client, base, trial):
            return client.post(base + "/publish", params={"trial_id": trial, "confirmed": "true"})

        first = publish(owner, version, trial_a).raise_for_status().json()
        app_id = first["id"]
        app_url = f"{_PREFIX}/apps/{app_id}"
        approved = owner.get(app_url).raise_for_status().json()
        assert approved["id"] == app_id and approved["direct_readonly"] is direct_readonly
        before = row(app_id)
        assert json.loads(before)["trial"] == trial_a
        published_run = _job(owner, app_url + "/runs", {})
        info = owner.get(f"{_PREFIX}/runs/{published_run}").raise_for_status().json()
        assert (info["source"], info["mode"], info["kind"]) == (app_id, "live", "run")
        assert outsider.get(f"{_PREFIX}/runs/{published_run}").status_code == 404
        run_before = row(published_run)
        assert publish(owner, version, trial_a).raise_for_status().json() == first
        assert row(app_id) == before
        assert publish(outsider, version, trial_a).status_code == 404
        rejected = publish(owner, version, trial_b)
        assert rejected.status_code == 409
        assert trial_a not in rejected.text
        assert row(app_id) == before and row(published_run) == run_before
        assert _job(owner, f"{_PREFIX}/apps/{app_id}/runs", {"simulate": True}) != published_run

        revision = owner.post(version + "/revise", data={"notes": "新候选新试跑"}).raise_for_status().json()["id"]
        assert revision != draft_id
        second_version = f"{_PREFIX}/drafts/{revision}"
        trials = [_job(owner, second_version + "/trials", {}) for _ in range(2)]
        start = Barrier(2)
        with AuthenticatedClient(app, cookies=dict(owner.cookies)) as same_actor:
            def concurrent_publish(client, trial):
                start.wait(timeout=5)
                return publish(client, second_version, trial)

            with ThreadPoolExecutor(2) as pool:
                futures = [pool.submit(concurrent_publish, client, trial)
                           for client, trial in zip((owner, same_actor), trials, strict=True)]
                responses = [future.result(timeout=10) for future in futures]
        assert sorted(response.status_code for response in responses) == [200, 409]
        winning_index = next(index for index, response in enumerate(responses) if response.is_success)
        new_app = responses[winning_index].json()["id"]
        assert new_app != app_id and json.loads(row(new_app))["trial"] == trials[winning_index]
        assert row(app_id) == before
