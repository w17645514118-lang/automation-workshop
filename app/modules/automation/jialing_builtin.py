"""Version-pinned, synthetic-only workflow for the Jiaerling SOP."""
from .workshop import Step, Workflow

APP_ID = "builtin-jialing-v1"
VERSION = 1

FLOW = Workflow(
    title="佳尔灵部品库生产领料",
    input="fields",
    fields=["paper_work_order_no"],
    reference_field="paper_work_order_no",
    steps=[
        Step(action="click", target="打开生产订单"),
        Step(action="assert", target="生产订单查询界面已打开"),
        Step(action="transform", target="保留生产订单号，仅去掉附加的纸单尾号", field="production_order_no",
             source_field="paper_work_order_no", separator="-", min_parts=3, remove_suffix=True),
        Step(action="validate_text", target="核对生产订单号格式", field="production_order_no",
             pattern=r"MO-[0-9]{10}"),
        Step(action="fill", target="填写生产订单号", field="production_order_no"),
        Step(action="click", target="查找生产订单"),
        Step(action="assert", target="查询返回生产订单"),
        Step(action="read", target="读取查询结果中的生产订单号", field="found_order_no"),
        Step(action="compare_fields", target="核对查询结果与输入订单一致", field="production_order_no",
             source_field="found_order_no"),
        Step(action="assert", target="确认命中当前订单"),
        Step(action="read", target="读取订单审核状态", field="order_audit_status"),
        Step(action="stop_if", target="订单已审核，跳过领料", field="order_audit_status", value="已审核"),
        Step(action="click", target="打开查询结果中的订单"),
        Step(action="click", target="打开非成套领料"),
        Step(action="assert", target="非成套领料界面已打开"),
        Step(action="assert", target="领料明细保留订单默认数量"),
        Step(action="read", target="读取库存可用状态", field="stock_status"),
        Step(action="stop_if", target="库存不足，跳过领料", field="stock_status", value="库存不足"),
        Step(action="stop_if", target="库存异常，跳过领料", field="stock_status", value="库存异常"),
        Step(action="select_option", target="从发料人列表选择发料岗", value="发料岗"),
        Step(action="click", target="确认发料岗选择"),
        Step(action="assert", target="核对发料岗选择结果"),
        Step(action="write", target="保存"),
        Step(action="assert", target="核对领料单号已生成"),
        Step(action="write", target="提交"),
        Step(action="assert", target="核对提交成功"),
        Step(action="write", target="审核"),
        Step(action="assert", target="核对审核结果"),
    ],
)

LIVE_STEPS = [
    {"action": "read", "target": "登录 U9 并精确核对生产订单"},
    {"action": "click", "target": "打开生产订单的后续处理菜单"},
    {"action": "write", "target": "点击非成套领料，核对新领料单和来源生产订单"},
    {"action": "read", "target": "保留订单默认数量，核对应发和实发"},
    {"action": "select_option", "target": "选择 SOP 指定发料人并点击确定"},
    {"action": "write", "target": "保存并核对 U9 保存回执"},
    {"action": "write", "target": "提交并回读核准中状态"},
    {"action": "write", "target": "审核并核对 U9 回执及单据终态"},
    {"action": "stop_if", "target": "审核出现库存警告时跳过，保留警告和单号"},
    {"action": "read", "target": "登记运行台账"},
]

SCENARIOS = {
    "normal": ("未审核", "库存充足"),
    "shortage": ("未审核", "库存不足"),
    "audited": ("已审核", "库存充足"),
}
