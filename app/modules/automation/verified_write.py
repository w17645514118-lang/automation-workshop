"""Server-owned control and receipt policies for SOP-generated live write plans."""
import hashlib
import json
import os
import re
from time import monotonic, sleep

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .process_environment import target_prefix

CONTROL = re.compile(r"[a-zA-Z0-9_.:\-]{1,180}")
LOCAL_STEPS = {"transform", "validate_text", "compare_fields", "stop_if"}
BROWSER_STEPS = {"read", "fill", "click", "assert", "check_rows"}


class TableCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")

    control: str = Field(pattern=CONTROL.pattern)
    reference_header: str = Field(min_length=1, max_length=80)
    status_header: str = Field(min_length=1, max_length=80)
    status: str = Field(min_length=1, max_length=80)


class WriteRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reference_control: str
    state_control: str
    receipt_control: str
    before: str = Field(min_length=1, max_length=200)
    after: str = Field(min_length=1, max_length=200)
    receipt_text: str = Field(min_length=1, max_length=300)
    bind_receipt_reference: bool | None = None
    required_table: TableCheck | None = None

    def expected_receipt(self, reference):
        return self.receipt_text.replace("{reference}", reference) if self.bind_receipt_reference else self.receipt_text


class TargetPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    controls: dict[str, set[str]] = Field(max_length=160)
    writes: dict[str, WriteRule] = Field(min_length=1, max_length=30)

    @property
    def digest(self):
        stable = {
            "controls": {key: sorted(actions) for key, actions in self.controls.items()},
            "writes": {key: value.model_dump(exclude_none=True) for key, value in self.writes.items()},
        }
        return hashlib.sha256(json.dumps(stable, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def validate_plan(self, flow):
        if flow.input != "fields" or not flow.reference_field or flow.image_fields:
            raise ValueError("实机写入须以明确的文字业务单号为输入")
        checked_table = None
        for step in flow.steps:
            if step.action in LOCAL_STEPS:
                continue
            control = step.control_id
            if step.action == "write":
                rule = self.writes.get(control)
                allowed = rule is not None and (rule.required_table is None or rule.required_table == checked_table)
                checked_table = None
            else:
                allowed = step.action in self.controls.get(control, set()) and (
                    step.action != "assert" or step.field is not None or step.value is not None) and (
                    step.action != "read" or step.field != flow.reference_field)
                if step.action == "check_rows":
                    allowed = allowed and not step.next_label and not step.next_control_id and (
                        tuple(step.columns.values()) == (flow.reference_field,))
                    if allowed:
                        checked_table = TableCheck(control=control, reference_header=next(iter(step.columns)),
                                                   status_header=step.check_column, status=step.value)
                elif step.action in {"fill", "click"}:
                    checked_table = None
            if not allowed or step.exact_text:
                raise ValueError("请绑定并核对目标允许的控件和步骤后再实机运行：" + step.target)

    def execution_plan(self, flow):
        steps = []
        previous_write = None
        for step in flow.steps:
            if (previous_write and step.action == "assert" and not step.control_id
                    and not step.field and not step.value and not step.exact_text
                    and step.target.rstrip("。") in {
                        previous_write.receipt_text, "页面显示" + previous_write.receipt_text,
                    }):
                # The preceding write verifies this exact receipt on the configured control.
                continue
            steps.append(step)
            previous_write = self.writes.get(step.control_id) if step.action == "write" else None
        compiled = flow.model_copy(update={"steps": steps})
        self.validate_plan(compiled)
        return compiled


def configured_policy(identifier):
    raw = os.getenv(target_prefix(identifier) + "WRITE_POLICY")
    return parse_policy(raw) if raw else None


def parse_policy(raw):
    try:
        if len(raw) > 48_000:
            raise ValueError
        policy = TargetPolicy.model_validate_json(raw)
        if any(not CONTROL.fullmatch(key) or not actions or not actions <= BROWSER_STEPS
               for key, actions in policy.controls.items()):
            raise ValueError
        if set(policy.controls) & set(policy.writes):
            raise ValueError
        for identifier, rule in policy.writes.items():
            readers = {rule.reference_control, rule.state_control, rule.receipt_control}
            table = rule.required_table
            if (not CONTROL.fullmatch(identifier) or len(readers) != 3
                    or any("read" not in policy.controls.get(key, ()) for key in readers)
                    or (rule.bind_receipt_reference and "{reference}" not in rule.receipt_text)
                    or (table and (table.reference_header == table.status_header
                                   or "check_rows" not in policy.controls.get(table.control, ())))):
                raise ValueError
        return policy
    except (ValidationError, ValueError):
        raise ValueError("目标系统的实机回执规则配置无效") from None


def operation(driver, control, operation, value=None):
    return driver.call("bound", control, {"operation": operation, "value": value, "strict": True})


def verify_before(driver, rule, reference):
    if operation(driver, rule.reference_control, "read") != reference:
        raise ValueError("目标页面单号与本次业务单号不一致")
    if operation(driver, rule.state_control, "read") != rule.before:
        raise ValueError("目标页面当前状态不允许执行本次写入")
    receipt = operation(driver, rule.receipt_control, "read_receipt_before")
    if receipt == rule.expected_receipt(reference):
        raise ValueError("当前已有相同回执，不能确认本次写入产生的新结果")


def verify_after(driver, rule, reference):
    deadline = monotonic() + 8
    while True:
        if operation(driver, rule.reference_control, "read") != reference:
            raise ValueError("写入后的业务单号不一致")
        state = operation(driver, rule.state_control, "read")
        receipt = operation(driver, rule.receipt_control, "read")
        if state == rule.after and receipt == rule.expected_receipt(reference):
            return state, receipt
        if monotonic() >= deadline:
            raise ValueError("目标系统没有返回匹配的业务状态和成功回执")
        sleep(.10)
