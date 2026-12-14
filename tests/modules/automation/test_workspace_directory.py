"""Coverage for the account-scoped workbench directory and browser gateway settings."""
from contextlib import closing
import json
import sqlite3

from app.modules.automation.api import browser_env, create_router
from app.platform.workspace.accounts import account_name


def test_browser_can_use_platform_model_settings(monkeypatch):
    for name in ('BASE_URL', 'API_KEY', 'NAME', 'USER'):
        monkeypatch.delenv('COMPANY_MODEL_' + name, raising=False)
    monkeypatch.setenv('TARGET_SAMPLES_URL', 'http://localhost:3000')
    for name, value in dict(URL='https://example.invalid/v1', KEY='fixture',
                            NAME='visual-fixture', USER='audit-user').items():
        monkeypatch.setenv('SHEETCRAFT_MODEL_' + name, value)
    settings = browser_env('samples')
    keys = ('BASE_URL', 'API_KEY', 'NAME', 'USER')
    matched = [settings.get('COMPANY_MODEL_' + key) == expected
               for key, expected in zip(keys, ('https://example.invalid/v1', 'fixture', 'visual-fixture', 'audit-user'))]
    assert all(matched)


def test_directory_lists_only_current_account_formal_runs(tmp_path):
    hooks = {}
    create_router(tmp_path, hooks)
    app_id = 'app'
    base = dict(source=app_id, kind='run', account='owner', status='finished',
                result={'status': 'completed', 'values': {}, 'files': {'export': 'cHJpdmF0ZSBmaWxlIGJ5dGVz'}},
                started_at=14)
    with closing(sqlite3.connect(tmp_path / 'automation.db')) as db, db:
        db.execute('INSERT INTO items VALUES(?,?,?)', (app_id, 'app', json.dumps({'flow': {'title': 'Export'}})))
        for identifier, overrides in [('finished', {}), ('pending', {'status': 'running', 'result': {}}),
                                      ('another', {'account': 'other'}), ('unowned', {'account': None}),
                                      ('trial', {'kind': 'trial'})]:
            db.execute('INSERT INTO items VALUES(?,?,?)', (identifier, 'run', json.dumps({**base, **overrides})))
    assert 'directory' in hooks
    token = account_name.set('owner')
    try:
        rows = hooks['directory']()
    finally:
        account_name.reset(token)
    assert [r['id'] for r in rows] == ['pending', 'finished']
    active, done = rows
    assert active['status'] == '运行中' and not active.get('download')
    assert done['status'] == '已完成' and done['message'] == 'Export'
    assert done['download'] == '/api/automation/runs/finished/ledger'
    assert done['artifacts'] == [{'label': 'export', 'url': '/api/automation/runs/finished/files/export'}]
    assert 'cHJpdmF0ZSBmaWxlIGJ5dGVz' not in str(rows)
