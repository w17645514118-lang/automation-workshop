import subprocess
from pathlib import Path

from app.modules.automation import workshop


def test_bridge_gets_only_selected_credentials(monkeypatch):
    from app.modules.automation.process_environment import browser_env

    secret = "synthetic-credential-marker"
    monkeypatch.setenv("TARGET_AUDIT_URL", "http://localhost:11000")
    monkeypatch.setenv("TARGET_AUDIT_PASSWORD", secret)
    monkeypatch.setenv("COMPANY_MODEL_BASE_URL", "https://ignored-legacy.invalid")
    monkeypatch.setenv("COMPANY_MODEL_API_KEY", "ignored-legacy-key")
    monkeypatch.setenv("COMPANY_MODEL_NAME", "ignored-legacy-model")
    monkeypatch.setenv("COMPANY_MODEL_USER", "ignored-legacy-user")
    monkeypatch.setenv("SHEETCRAFT_MODEL_URL", "https://canonical.invalid/v1/chat/completions")
    monkeypatch.setenv("SHEETCRAFT_MODEL_KEY", secret)
    monkeypatch.setenv("SHEETCRAFT_MODEL_NAME", "canonical-model")
    monkeypatch.setenv("SHEETCRAFT_MODEL_USER", "canonical-system-user")
    monkeypatch.setenv("OTHER_SERVICE_API_KEY", secret)
    monkeypatch.setenv("TARGET_OTHER_PASSWORD", secret)
    env = browser_env("audit")
    allowed = env.get("COMPANY_MODEL_API_KEY") == env.get("TARGET_PASSWORD") == secret
    assert allowed
    assert env["COMPANY_MODEL_BASE_URL"] == "https://canonical.invalid/v1"
    assert env["COMPANY_MODEL_NAME"] == "canonical-model"
    assert env["COMPANY_MODEL_USER"] == "canonical-system-user"
    assert not {"TARGET_OTHER_PASSWORD", "OTHER_SERVICE_API_KEY", "TARGET_AUDIT_PASSWORD"}.intersection(env)
    assert secret not in repr(env)
    assert secret not in str(env)


def test_chromium_environment_excludes_bridge_credentials():
    bridge = Path(workshop.__file__).with_name("chromium_environment.mjs")
    check = """
      const { chromiumEnvironment } = await import(process.argv[1]);
      const env = chromiumEnvironment({PATH: "bin", SystemRoot: "win", HOME: "home", DISPLAY: "x",
        COMPANY_MODEL_API_KEY: "canary", TARGET_PASSWORD: "canary", OTHER_KEY: "canary"});
      if (env.PATH !== "bin" || env.SystemRoot !== "win" || env.HOME !== "home" || env.DISPLAY !== "x"
          || Object.values(env).includes("canary")) process.exit(1);
    """
    result = subprocess.run(["node", "--input-type=module", "-e", check, bridge.as_uri()],
                            capture_output=True, timeout=10)
    assert result.returncode == 0


def test_model_failure_does_not_echo_upstream_text(monkeypatch):
    import httpx
    import pytest

    marker = "synthetic-upstream-canary"
    monkeypatch.setenv("COMPANY_MODEL_BASE_URL", "https://fixture.invalid/v1")
    monkeypatch.setenv("COMPANY_MODEL_API_KEY", marker)
    monkeypatch.setenv("COMPANY_MODEL_NAME", "fixture")
    reply = httpx.Response(200, json={"choices": [{"message": {"content": ""}, "finish_reason": marker}]})
    monkeypatch.setattr(httpx.Client, "post", lambda *a, **kw: reply)
    with pytest.raises(ValueError) as failure:
        workshop.company_model("fixture", "fixture")
    assert marker not in str(failure.value)



def test_employee_sop_planning_uses_shared_gateway_and_bound_identity(tmp_path, monkeypatch):
    import json
    import httpx
    from fastapi.testclient import TestClient
    from app.main import create_app
    from app.platform.workspace.accounts import provision_employee

    monkeypatch.setenv("COMPANY_MODEL_BASE_URL", "https://ignored-legacy.invalid")
    monkeypatch.setenv("COMPANY_MODEL_API_KEY", "ignored-legacy-key")
    monkeypatch.setenv("COMPANY_MODEL_NAME", "ignored-legacy-model")
    monkeypatch.setenv("COMPANY_MODEL_USER", "ignored-legacy-user")
    monkeypatch.setenv("SHEETCRAFT_MODEL_URL", "https://canonical.invalid/v1/chat/completions")
    monkeypatch.setenv("SHEETCRAFT_MODEL_KEY", "synthetic-shared-key")
    monkeypatch.setenv("SHEETCRAFT_MODEL_NAME", "synthetic-shared-model")
    monkeypatch.setenv("SHEETCRAFT_MODEL_USER", "ignored-service-identity")
    data_root = tmp_path / "platform"
    app = create_app(data_root=data_root)
    provision_employee(data_root, "SYN-EMP-RPA", "合成员工", "synthetic-password",
                       account="synthetic-legacy-alias")
    seen = []

    def transport(_self, request):
        assert str(request.url) == "https://canonical.invalid/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer synthetic-shared-key"
        body = json.loads(request.content)
        assert body["user"] == "SYN-EMP-RPA" and body["model"] == "synthetic-shared-model"
        seen.append(body["user"])
        flow = {"title": "只读验收", "input": "fields", "fields": [],
                "steps": [{"action": "assert", "target": "显示完成"}]}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(flow)}}]})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", transport)
    with TestClient(app) as client:
        client.post("/api/account/login", json={"username": "synthetic-legacy-alias",
                                                "password": "synthetic-password"}).raise_for_status()
        result = client.post("/api/automation/drafts", data={"text": "核对业务状态，只读，不写入"},
                             headers={"x-employee-id": "spoofed"})
        assert result.status_code == 200, result.json()
        assert result.json()["flow"]["title"] == "只读验收"
    assert seen == ["SYN-EMP-RPA"]
