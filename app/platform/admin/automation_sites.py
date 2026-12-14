"""Provision automation accounts without passing credentials to the workbench."""
from base64 import urlsafe_b64decode
import hmac
import json
import os
from typing import Annotated
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, HTTPException, Request
from pydantic import Field, SecretStr

from app.modules.automation.process_environment import TARGET_NAME, browser_env, configured_target
from app.modules.automation.verified_write import CONTROL, TargetPolicy, parse_policy
from app.platform.authorization import current_principal
from .contracts import Command, connection
from .enterprise import Label, Slug, department, next_revision, predicate, visible
from .security import mutate, require

router = APIRouter()
SCHEMA = """
CREATE TABLE IF NOT EXISTS g3_automation_sites (
 site_id TEXT PRIMARY KEY, department_id TEXT NOT NULL REFERENCES g3_departments,
 label TEXT NOT NULL, url TEXT NOT NULL UNIQUE, controls TEXT NOT NULL, credentials TEXT NOT NULL,
 revision INTEGER NOT NULL, verified_revision INTEGER);
"""
SiteId = Annotated[str, Field(pattern=f"^{TARGET_NAME}$")]
Control = Annotated[str, Field(pattern=CONTROL.pattern)]


class SiteCommand(Command):
    department_id: Slug
    site_id: SiteId


class SiteEdit(SiteCommand):
    label: Label
    url: str = Field(min_length=1, max_length=2048)
    username: SecretStr = Field(min_length=1, max_length=128)
    password: SecretStr = Field(min_length=1, max_length=256)
    user_control: Control = "userName"
    password_control: Control = "password"
    login_control: Control = "loginBtn"
    login_submit_url: str | None = Field(default=None, max_length=2048)
    ready_control: Control
    policy: TargetPolicy


def approved(url):
    try:
        dest = urlsplit(url)
        safe_transport = dest.scheme == "https" or (dest.scheme == "http" and dest.hostname == "127.0.0.1")
        return (safe_transport and dest.hostname and dest.port != 0 and not (
            dest.username or dest.password or dest.query or dest.fragment or "\\" in url
        ) and url in os.getenv("SHEETCRAFT_AUTOMATION_CONNECTION_URLS", "").split())
    except ValueError:
        return False


def key_bytes():
    return os.getenv("SHEETCRAFT_AUTOMATION_CONNECTION_KEY", "").encode("ascii")


def site(db, identifier):
    return db.execute("SELECT * FROM g3_automation_sites WHERE site_id=?", (identifier,)).fetchone()


def ready(row):
    if row is None or row["revision"] != row["verified_revision"] or not approved(row["url"]):
        return False
    try:
        Fernet(key_bytes()).decrypt(row["credentials"].encode())
    except (InvalidToken, ValueError):
        return False
    return True


def candidates(db):
    return {row["site_id"]: row["label"] for row in db.execute(
        "SELECT * FROM g3_automation_sites WHERE revision=verified_revision"
    ) if ready(row)}


def settings(row, *, probe=False):
    if not approved(row["url"]):
        raise ValueError("站点地址未获运行端批准")
    try:
        login = json.loads(Fernet(key_bytes()).decrypt(row["credentials"].encode()))
    except (InvalidToken, ValueError):
        raise ValueError("站点账号需要管理员重新配置") from None
    controls = json.loads(row["controls"])
    # Escaping as an attribute value supports dots and colons in literal DOM ids.
    def selector(name):
        return "[id=" + json.dumps(controls[name]) + "]"

    target = {"URL":row["url"], "USER":login["username"], "PASSWORD":login["password"],
              "USER_SELECTOR":selector("user_control"), "PASSWORD_SELECTOR":selector("password_control"),
              "LOGIN_SELECTOR":selector("login_control"), "READY_CONTROL":controls["ready_control"],
              "LOGIN_SUBMIT_URL":controls.get("login_submit_url"),
              "PROBE_ONLY":"true" if probe else "", "ALLOW_WRITES":"true"}
    return browser_env(row["site_id"], include_model=False, connection=target), parse_policy(controls["policy"])


@router.get("/automation-sites")
def list_sites():
    with connection() as db:
        where, args = predicate(visible(db, "resources.read"), "department_id")
        return {"items":[{**dict(row), "verified":row["revision"] == row["verified_revision"]}
                         for row in db.execute(
            "SELECT site_id,department_id,label,url,revision,verified_revision FROM g3_automation_sites WHERE "
            + where + " ORDER BY site_id", args)]}


@router.post("/automation-sites")
def save(cmd: SiteEdit, request: Request):
    actor = current_principal()
    with connection() as db:
        require(db, actor, "resources.manage", cmd.department_id)
        if request.url.scheme != "https" and request.url.hostname != "127.0.0.1":
            raise HTTPException(403)
        if cmd.site_id in {"default", "jialing"} or configured_target(cmd.site_id) or not approved(cmd.url):
            raise HTTPException(422)
        raw_policy = cmd.policy.model_dump_json()
        try:
            policy = parse_policy(raw_policy)
            cipher = Fernet(key_bytes())
        except ValueError:
            raise HTTPException(422) from None
        if any("click" in actions for actions in policy.controls.values()):
            raise HTTPException(422)
        chars = [cmd.user_control, cmd.password_control, cmd.login_control, cmd.ready_control]
        if len(set(chars)) != len(chars):
            raise HTTPException(422)
        login = json.dumps({"username":cmd.username.get_secret_value(), "password":cmd.password.get_secret_value()}).encode()
        digest = hmac.digest(urlsafe_b64decode(key_bytes()), b"automation-site\0" + login, "sha256").hex()
        controls = cmd.model_dump(include={"user_control", "password_control", "login_control", "ready_control",
                                           "login_submit_url"})
        controls["policy"] = raw_policy

        def change():
            department(db, cmd.department_id)
            existing = site(db, cmd.site_id)
            if (existing and (existing["department_id"],existing["url"]) != (cmd.department_id,cmd.url)
                    or db.execute("SELECT 1 FROM g3_automation_sites WHERE url=? AND site_id!=?", (cmd.url,cmd.site_id)).fetchone()):
                raise HTTPException(409)
            revision = next_revision(existing, cmd.revision)
            db.execute("""INSERT INTO g3_automation_sites VALUES(?,?,?,?,?,?,?,NULL)
                ON CONFLICT(site_id) DO UPDATE SET label=excluded.label, controls=excluded.controls,
                credentials=excluded.credentials, revision=excluded.revision, verified_revision=NULL""",
                       (cmd.site_id,cmd.department_id,cmd.label,cmd.url,json.dumps(controls),cipher.encrypt(login).decode(),revision))
            db.execute("""INSERT INTO g3_resources
                (department_id,kind,resource_key,label,enabled,revision,purpose) VALUES(?,'tool',?,?,0,1,'automation')
                ON CONFLICT(department_id,kind,resource_key) DO UPDATE SET label=excluded.label,enabled=0,revision=revision+1""",
                       (cmd.department_id,"automation-target:"+cmd.site_id,cmd.label))
            return {"site_id":cmd.site_id, "revision":revision, "verified":False}

        return mutate(db, actor, "resources.manage", cmd.department_id, "automation-site/"+cmd.site_id,
                      cmd, change, credential_digest=digest)


@router.post("/automation-sites/test")
def test_connection(cmd: SiteCommand):
    from app.modules.automation.api import Browser
    actor = current_principal()
    with connection() as db:
        require(db, actor, "resources.manage", cmd.department_id)
        configured = site(db, cmd.site_id)
    if not configured or configured["department_id"] != cmd.department_id:
        raise HTTPException(404)
    if configured["revision"] != cmd.revision:
        raise HTTPException(409)
    try:
        environment, _ = settings(configured, probe=True)
        with Browser(environment) as driver:
            driver.call("bound", environment["TARGET_READY_CONTROL"], {"operation":"read","strict":True})
    except (ValueError, OSError, RuntimeError):
        raise HTTPException(409) from None
    with connection() as db:
        def verify():
            updated = db.execute("""UPDATE g3_automation_sites SET verified_revision=revision
                                    WHERE site_id=? AND revision=?""", (cmd.site_id,cmd.revision))
            if not updated.rowcount:
                raise HTTPException(409)
            return {"site_id":cmd.site_id, "revision":cmd.revision, "verified":True}
        return mutate(db, actor, "resources.manage", cmd.department_id, "automation-site-test/"+cmd.site_id, cmd, verify)
