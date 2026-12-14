import unittest

from app.modules.automation.workshop import Workflow, execute


class BatchDriver:
    def __init__(self):
        self.selection = None
        self.confirmed = []

    def call(self, action, target, value=None):
        if action == "web_table":
            if target == "待审核清单":
                return [{"单号":"A"}, {"单号":"A"}, {"单号":"B"}]
            return [{"单号":self.selection, "状态":"E" if self.selection == "A" else "S"}]
        if action == "fill":
            self.selection = value
        if action == "write":
            self.confirmed.append(self.selection)
        return True


class BatchTests(unittest.TestCase):
    def test_document_workflow_reuses_batch_primitives(self):
        steps = [
            {"action":"collect_table","target":"待审核清单","field":"pending","headers":["单号"],"next_label":"下一页"},
            {"action":"for_each","target":"逐单办理","field":"pending","item_column":"单号","item_field":"number","steps":[
                {"action":"fill","target":"搜索框","field":"number"},
                {"action":"check_rows","target":"当前单据列表","headers":["单号","状态"],
                 "columns":{"单号":"number"},"check_column":"状态","value":"E"},
                {"action":"write","target":"确认"},
                {"action":"assert","target":"显示确认成功"},
            ]},
        ]
        flow=Workflow.model_validate(dict(title="批量测试", input="fields", steps=steps))
        driver=BatchDriver()
        result=execute(flow,{},driver,lambda _:None,writes=True)
        self.assertEqual(driver.confirmed,["A"])
        self.assertEqual([x["status"] for x in result["batch"]],["completed","skipped"])
        dry=BatchDriver()
        result=execute(flow,{},dry,lambda _:None,writes=False,preview=True)
        self.assertEqual(dry.confirmed,[])
        self.assertEqual(result["status"],"previewed")
        self.assertEqual([x["status"] for x in result["batch"]],["eligible","skipped"])



class GenericTransformTests(unittest.TestCase):
    def test_remove_suffix_and_validate_identifier(self):
        flow = Workflow.model_validate({
            "title": "订单处理", "input": "fields", "fields": ["paper"],
            "steps": [
                {"action": "transform", "target": "去掉末尾序号", "field": "order",
                 "source_field": "paper", "separator": "-", "remove_suffix": True},
                {"action": "validate_text", "target": "确认订单号", "field": "order",
                 "pattern": r"MO-[0-9]{10}"},
                {"action": "fill", "target": "订单号", "field": "order"},
            ],
        })
        driver = BatchDriver()
        result = execute(flow, {"fields": {"paper": "MO-0000000120-1"}}, driver, lambda _: None)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(driver.selection, "MO-0000000120")
        bad = execute(flow, {"fields": {"paper": "MO-000000O120-1"}}, driver, lambda _: None)
        self.assertEqual(bad["status"], "failed")


class GenericComparisonTests(unittest.TestCase):
    def test_optional_suffix_and_field_comparison(self):
        flow = Workflow.model_validate({
            "title":"字段核对", "input":"fields", "fields":["paper"],
            "steps":[
                {"action":"transform","target":"处理单号","field":"order","source_field":"paper",
                 "separator":"-","remove_suffix":True,"min_parts":3},
                {"action":"read","target":"回读单号","field":"returned"},
                {"action":"compare_fields","target":"核对单号","field":"returned","source_field":"order"}
            ]
        })
        class Reader:
            def __init__(self, value): self.value=value
            def call(self, action, target, value=None): return self.value
        for paper in ("MO-0000000120-1","MO-0000000120"):
            result=execute(flow,{"fields":{"paper":paper}},Reader("MO-0000000120"),lambda _:None)
            self.assertEqual(result["status"],"completed")
        result=execute(flow,{"fields":{"paper":"MO-0000000120-1"}},Reader("MO-9999999999"),lambda _:None)
        self.assertEqual(result["status"],"failed")


    def test_generic_image_input_drives_field_flow(self):
        from unittest.mock import patch
        flow=Workflow.model_validate({
            "title":"图片字段","input":"fields","fields":["paper"],
            "image_fields":{"paper":"读取完整单号"},
            "steps":[{"action":"fill","target":"查询","field":"paper"}]
        })
        driver=BatchDriver()
        with patch("app.modules.automation.workshop.recognize_fields", return_value={"paper":"A-1"}) as reader:
            result=execute(flow,{"image":"data:image/png;base64,AA=="},driver,lambda _:None)
        self.assertEqual(result["status"],"completed")
        self.assertEqual(driver.selection,"A-1")
        reader.assert_called_once()


class BusinessReferenceTests(unittest.TestCase):
    def test_configured_reference_is_emitted_before_writing(self):
        flow=Workflow.model_validate({"title":"通用写入","input":"fields","fields":["invoice"],
            "reference_field":"invoice","steps":[{"action":"write","target":"提交"}]})
        events=[]
        result=execute(flow,{"fields":{"invoice":"INV-42"}},BatchDriver(),events.append,writes=True)
        self.assertEqual(result["status"],"completed")
        self.assertEqual(next(e for e in events if e.get("intent"))["reference"],"INV-42")


    def test_live_write_without_business_reference_does_not_execute(self):
        flow=Workflow.model_validate({"title":"未配置标识","input":"fields","fields":[],
                                    "steps":[{"action":"write","target":"确认"}]})
        driver=BatchDriver()
        result=execute(flow,{},driver,lambda _:None,writes=True,require_reference=True)
        self.assertEqual(result["status"],"failed")
        self.assertEqual(driver.confirmed,[])


    def test_preview_rejects_unapproved_click_before_driver(self):
        flow=Workflow.model_validate({"title":"只读","input":"fields","steps":[
            {"action":"click","target":"确认","control_id":"confirm"}]})
        def unexpected_call(*args):
            self.fail("未确认的控件不应调用浏览器")
        driver=BatchDriver()
        driver.call=unexpected_call
        result=execute(flow,{},driver,lambda _:None,preview=True,require_reference=True)
        self.assertEqual(result["status"],"failed")
