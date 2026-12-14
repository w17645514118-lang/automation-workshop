"""Deterministic U9 execution for the commissioned Jiaerling workflow."""
from decimal import Decimal
from hashlib import sha256
import json
import re
from urllib.parse import urlsplit

from .workshop import order_number

VERSION = 3
TARGET = "jialing"
SLIP = re.compile(r"LL-[0-9A-Za-z-]{3,40}", re.ASCII)
DONE = {"关闭", "已审核", "已核准", "核准"}
OPEN, SUBMITTED = "开立", "核准中"


def enabled(environment):
    return bool(environment and all(environment.get("TARGET_" + key)
                                    for key in ("URL", "USER", "PASSWORD", "ISSUER", "ISSUER_CODE")))


def target_scope(url):
    """Keep the same order lock when the configured U9 login path changes."""
    parsed = urlsplit(url)
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def execute(raw, driver, progress, *, preview, issuer):
    order = order_number(raw)
    values = {"paperOrder": raw, "order": order}
    writes = False
    commands = 0

    def call(action, description, *, intent=None, verify=None):
        nonlocal writes, commands
        commands += 1
        progress({"step": commands, "action": "write" if intent else "read", "target": description})
        if intent:
            progress({"intent": intent, "order": order, "reference": order, "slip": values.get("slip")})
            writes = True
        receipt = driver.call("jialing", action, {"order": order, "slip": values.get("slip")})
        if verify:
            verify(receipt)
        return receipt

    def snapshot(receipt, states, phrase=None):
        if not isinstance(receipt, dict) or receipt.get("order") != order:
            raise ValueError("U9 单据的来源生产订单与本次工单不一致")
        slip = receipt.get("slip")
        if not isinstance(slip, str) or not SLIP.fullmatch(slip) or (values.get("slip") and values["slip"] != slip):
            raise ValueError("U9 领料单号缺失或在执行中发生变化")
        state = receipt.get("state")
        values.update(slip=slip, state=state)
        if state not in states:
            raise ValueError("U9 领料单状态不符合当前步骤")
        if phrase and phrase not in receipt.get("receipt", ""):
            raise ValueError("U9 未返回当前步骤的成功回执")

    def checked_quantities(receipt):
        if (not isinstance(receipt, dict) or receipt.get("order") != order
                or receipt.get("slip") != values["slip"]):
            raise ValueError("未取得当前领料单的默认数量")
        rows = receipt.get("rows")
        if not isinstance(rows, list) or not rows:
            raise ValueError("找不到完整领料明细")
        lines = set()
        quantity = Decimal(0)
        for row in rows:
            if not isinstance(row, dict) or type(row.get("line")) is not int or row["line"] <= 0 or row["line"] in lines:
                raise ValueError("领料明细行号异常")
            lines.add(row["line"])
            amounts = [row.get(field) for field in ("expected", "actual")]
            if any(type(amount) not in (int, float) for amount in amounts):
                raise ValueError("领料数量格式异常")
            expected, actual = (Decimal(str(amount)) for amount in amounts)
            if not all(v.is_finite() for v in (expected, actual)) or actual <= 0 or expected != actual:
                raise ValueError("应发、实发数量异常，请核对订单默认数量")
            quantity += actual
        values.update(lines=len(lines), quantity=float(quantity))

    def outcome(status, reason=None):
        if reason:
            values["reason"] = reason
        return {"status": status, "values": values}

    def remember_receipt(phase, receipt):
        progress({"phase": phase, "receipt": receipt["receipt"], "order": order, "slip": values["slip"],
                  "state": values["state"]})

    try:
        production = call("order", "精确查找生产订单")
        if not isinstance(production, dict) or production.get("order") != order:
            raise ValueError("生产订单未唯一命中")
        order_state = production.get("state")
        if isinstance(order_state, str) and order_state:
            values["production_state"] = order_state
        if order_state != "开工":
            reason = "生产订单状态为「" + order_state + "」" if values.get("production_state") else "无法确认生产订单状态"
            return outcome("skipped", reason + "，未进入非成套领料")
        ready = call("prepare", "打开后续处理并核对非成套领料入口")
        if not isinstance(ready, dict) or ready.get("order") != order or ready.get("ready") is not True:
            raise ValueError("未找到本生产订单的非成套领料入口")
        if preview:
            return outcome("eligible", "已核对后续处理菜单，停在点击非成套领料前")
        current = call("generate", "点击非成套领料", intent="非成套领料",
                       verify=lambda receipt: snapshot(receipt, {OPEN}, "生成领料单"))
        remember_receipt("非成套领料", current)
        checked_quantities(call("quantities", "核对订单默认数量"))
        selected = call("issuer", "选择配置的发料人", verify=lambda receipt: snapshot(receipt, {OPEN}))
        if selected.get("issuer") != issuer:
            raise ValueError("U9 未回填 SOP 指定发料人")
        for action, caption, state, phrase in [
            ("save", "保存", OPEN, "已保存成功"),
            ("submit", "提交", SUBMITTED, "提交操作成功"),
        ]:
            current = call(action, caption, intent=caption,
                           verify=lambda receipt: snapshot(receipt, {state}, phrase))
            if current.get("issuer") != issuer:
                raise ValueError("U9 保存或提交后的发料人与 SOP 不一致")
            remember_receipt(caption, current)
        values["issuer"] = issuer
        current = call("approve", "审核", intent="审核")
        if isinstance(current, dict) and current.get("shortage") is True:
            snapshot(current, {SUBMITTED})
            values.update(receipt_source="U9 审核库存警告", receipt=current.get("receipt"))
            return outcome("skipped", current.get("receipt") or "U9 审核提示库存不足")
        snapshot(current, DONE, "通过审核")
        if current.get("issuer") != issuer:
            raise ValueError("U9 审核后回读的发料人与 SOP 不一致")
        remember_receipt("审核", current)
        values.update(receipt_source="本次 U9 审核回执", receipt=current["receipt"])
        return outcome("completed")
    except (RuntimeError, ValueError) as error:
        return {**outcome("review" if writes else "failed"), "error": str(error)}


def matches_sop(material, target_id):
    text = "".join(material["text"].split())
    # A documents-only / stop-before-write SOP must not select the full-write recipe.
    if re.search(r"(?:不(?:要|得|能|可|再|需要)?|禁止|无需)(?:执行|自动|点击)?(?:保存|提交|审核|生单)"
                 r"|停(?:止)?(?:在)?(?:保存|提交|审核)(?:前|之前)", text):
        return False
    return (target_id in {"default", "jialing"}
            and (target_id == "jialing" or "佳尔灵" in text)
            and all(term in text for term in ("生产订单", "非成套领料", "发料人", "保存", "提交", "审核")))


def binding(environment):
    parts = (VERSION, *(environment.get("TARGET_" + key, "")
                        for key in ("URL", "USER", "ORG", "ISSUER", "ISSUER_CODE")))
    return sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()
