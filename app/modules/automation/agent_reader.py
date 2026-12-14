"""Read formal automation runs from one source transaction per observation."""
import base64
from hashlib import sha256
import json
import re

from app.platform.agents.contracts import NativeArtifact, NativeKey, NativeTask, NativeVersion
from app.platform.workspace.agent_source import SnapshotReader, native_account, original_release_version, readonly_db
from .process_environment import process_alive


FIELD = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{0,39}")
MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def file_bytes(encoded):
    if not isinstance(encoded, str) or not encoded:
        return None
    try:
        return base64.b64decode(encoded, validate=True) or None
    except ValueError:
        return None


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def ledger_ready(result):
    if not isinstance(result, dict) or not isinstance(result.get("status"), str):
        return False
    batch = result.get("batch")
    if batch:
        return isinstance(batch, list) and all(
            isinstance(item, dict) and "item" in item and "status" in item for item in batch)
    return isinstance(result.get("values"), dict)


def terminal_version(run_id, job):
    result = job.get("result")
    result = result if isinstance(result, dict) else {}
    version_key = "final:" + run_id
    binding = digest([run_id, job["source"], job["account"], version_key, digest(result)])
    common = dict(owner_ref=job["account"], binding_digest=binding, source="automation.run.result", mime=MIME)
    ledger = NativeArtifact(**common, kind="ledger", native_artifact_ref="ledger", display_name="运行台账.xlsx",
                            availability="not_materialized" if ledger_ready(result) else "historical_evidence_missing",
                            verification={"finished":True, "readable_result":ledger_ready(result)})
    files = result.get("files")
    artifacts = [ledger]
    for field, encoded in sorted(files.items()) if isinstance(files, dict) else ():
        if not FIELD.fullmatch(field):
            continue
        data = file_bytes(encoded)
        artifacts.append(NativeArtifact(**common, kind="attachment", native_artifact_ref=field,
                                        display_name=field + ".xlsx", availability="available" if data else "missing",
                                        sha256=sha256(data).hexdigest() if data else None,
                                        size=len(data) if data else None, verification={"decoded":bool(data)}))
    return NativeVersion(version_key=version_key, native_token=digest(result),
                         summary={"mode":job.get("mode"), "outcome":display_outcome(job.get("status"), result.get("status"),
                                                            job.get("blocked_by_existing_write")),
                                  "target_id":job.get("target_id"), "flow_version":job.get("flow_version")},
                         artifacts=tuple(artifacts))


def display_outcome(status, outcome, blocked):
    """A confirmed duplicate is an ordinary review state on existing read surfaces."""
    if status == "finished" and outcome == "failed" and blocked is True:
        return "review"
    return outcome


def projected_state(job):
    if job.get("status") == "running":
        return "running" if process_alive(job.get("process_id")) else "interrupted"
    result = job.get("result")
    result = result if isinstance(result, dict) else {}
    outcome = display_outcome(job.get("status"), result.get("status"), job.get("blocked_by_existing_write"))
    if outcome == "review" and result.get("status") == "failed":
        return "needs_review"
    if (outcome, result.get("error")) in (
        ("failed", "任务中断，可重新试跑"), ("review", "任务中断，需核对目标系统写入状态")
    ):
        return "interrupted"
    return {"completed": "succeeded", "skipped": "succeeded", "failed": "failed",
            "previewed": "succeeded", "eligible": "succeeded"}.get(outcome, "needs_review")


class Reader(SnapshotReader):
    agent_id = "automation"
    label = "自动化工坊"
    status_kind = "formal_run"

    def status_candidates(self, departments):
        with readonly_db(self.root / "automation" / "automation.db") as db:
            slots = ",".join("?" for _ in departments)
            return db.execute(f"""SELECT id,json_extract(payload,'$.account'),
                coalesce(json_extract(payload,'$.governance_release.department_id'),
                         json_extract(payload,'$.governance_department')) AS department
                FROM items WHERE kind='run' AND json_extract(payload,'$.kind')='run'
                AND department IN ({slots})""",departments).fetchall()

    def inspect_status(self, binding, account, parent_ref):
        """Governance reads state and run clocks without decoding attachments or results."""
        with readonly_db(self.root / "automation" / "automation.db") as db:
            row = db.execute("""
                SELECT json_extract(r.payload,'$.status'),json_extract(r.payload,'$.process_id'),
                       json_extract(r.payload,'$.result.status'),json_extract(r.payload,'$.result.error'),
                       json_extract(r.payload,'$.started_at'),json_extract(r.payload,'$.finished_at'),
                       coalesce(json_extract(r.payload,'$.governance_release.department_id'),
                                json_extract(r.payload,'$.governance_department')),
                       json_type(r.payload,'$.blocked_by_existing_write')='true'
                FROM items r JOIN items a ON a.id=json_extract(r.payload,'$.source') AND a.kind='app'
                WHERE r.id=? AND r.kind='run' AND json_extract(r.payload,'$.kind')='run'
                  AND json_extract(r.payload,'$.account')=? AND a.id=?""",
                (binding.key.native_id, account, parent_ref)).fetchone()
        if row is None:
            return None
        state = projected_state(dict(status=row[0], process_id=row[1], result=dict(status=row[2], error=row[3]),
                                     blocked_by_existing_write=row[7] == 1))
        clocks = (row[4], row[5]) if row[0] == "finished" else (None, None)
        return state, *clocks, row[6]

    def observe(self, owner, native_id=None):
        account = native_account(self.root, owner)
        if not account:
            return ()
        query = """
            SELECT r.id,r.payload,a.id AS parent
            FROM items r LEFT JOIN items a ON a.id=json_extract(r.payload,'$.source') AND a.kind='app'
            WHERE r.kind='run' AND json_extract(r.payload,'$.kind')='run'
              AND json_extract(r.payload,'$.account')=?
        """
        args = [account]
        if native_id is not None:
            query += " AND r.id=?"
            args.append(native_id)
        tasks = []
        with readonly_db(self.root / "automation" / "automation.db") as db:
            for row in db.execute(query, args):
                job = json.loads(row["payload"])
                run_id, status = row["id"], job.get("status")
                evidence = terminal_version(run_id, job) if row["parent"] and status == "finished" else None
                key = NativeKey(agent_id=self.agent_id, native_kind="formal_run", native_scope=owner, native_id=run_id)
                tasks.append(NativeTask(key=key, owner_ref=account if row["parent"] else None,
                                        parent_ref=row["parent"], native_token=digest(job),
                                        original_agent_version=original_release_version(job.get("governance_release"), row["parent"]),
                                        title=job.get("output_title") or "自动化运行", state=projected_state(job), native_status=status,
                                        current_version_key=evidence.version_key if evidence else None,
                                        versions=(evidence,) if evidence else ()))
        return tuple(tasks)
