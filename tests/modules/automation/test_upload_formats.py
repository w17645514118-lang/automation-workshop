import io
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

from .fixture import create_app


FLOW = {"title":"文档上传测试","input":"fields","fields":[],"steps":[{"action":"assert","target":"页面显示完成"}]}


def image_bytes(fmt):
    output = io.BytesIO()
    Image.new("RGB",(320,180),"white").save(output,format=fmt)
    return output.getvalue()


class UploadFormatsTests(unittest.TestCase):
    def test_generate_using_platform_model_config(self):
        import os
        from app.modules.automation.workshop import company_model
        from unittest.mock import MagicMock
        transport = MagicMock()
        transport.post.return_value.json.return_value = {"choices":[{"message":{"content":'{"ok":true}'}}]}
        config = {"SHEETCRAFT_MODEL_"+k:v for k,v in {"URL":"https://example.invalid/v1","KEY":"test","NAME":"sample","USER":"tester"}.items()}
        with patch.dict(os.environ, config, clear=True), patch("httpx.Client") as client:
            client.return_value.__enter__.return_value = transport
            self.assertEqual(company_model("任务", "正文"), {"ok": True})
        self.assertEqual(transport.post.call_args.args[0], "https://example.invalid/v1/chat/completions")
        self.assertEqual(transport.post.call_args.kwargs["json"]["messages"][1]["content"], "正文")

    def test_gateway_distinguishes_token_limit_from_blank_response(self):
        import os
        from app.modules.automation.workshop import company_model
        from unittest.mock import MagicMock

        config = {"SHEETCRAFT_MODEL_"+k:v for k,v in {"URL":"https://example.invalid/v1","KEY":"test","NAME":"sample","USER":"tester"}.items()}
        transport = MagicMock()
        with patch.dict(os.environ, config, clear=True), patch("httpx.Client") as client:
            client.return_value.__enter__.return_value = transport
            for value in (None, '{"title":"内容看似完整"}'):
                transport.post.return_value.json.return_value = {
                    "choices": [{"finish_reason": "length", "message": {"content": value}}],
                }
                with self.assertRaisesRegex(ValueError, "输出达到长度上限"):
                    company_model("任务", "正文")

    def test_pdf_and_image_create_drafts_with_visual_evidence(self):
        with tempfile.TemporaryDirectory() as root, TestClient(create_app(root)) as client:
            for filename,fmt,mime in [("flow.pdf","PDF","application/pdf"),("flow.png","PNG","image/png"),("flow.jpg","JPEG","image/jpeg")]:
                with self.subTest(filename=filename), patch("app.modules.automation.workshop.company_model",return_value=FLOW) as model:
                    response=client.post("/api/automation/drafts",files={"file":(filename,image_bytes(fmt),mime)})
                    self.assertEqual(response.status_code,200,response.text)
                    self.assertTrue(model.call_args.args[2])
                    self.assertEqual(model.call_count,1)
                    self.assertEqual(client.get("/api/automation/drafts/"+response.json()["id"]).status_code,200)

    def test_invalid_and_unsupported_files_do_not_call_model(self):
        with tempfile.TemporaryDirectory() as root, TestClient(create_app(root)) as client, patch("app.modules.automation.workshop.company_model") as model:
            for name in ("bad.pdf","bad.png","bad.bin"):
                response=client.post("/api/automation/drafts",files={"file":(name,b"not a document")})
                self.assertEqual(response.status_code,422)
            model.assert_not_called()

    def test_pdf_page_limit_rejects_without_truncation(self):
        pages=[Image.new("RGB",(30,30),"white") for _ in range(17)]
        data=io.BytesIO()
        pages[0].save(data,format="PDF",save_all=True,append_images=pages[1:])
        with tempfile.TemporaryDirectory() as root, TestClient(create_app(root)) as client, patch("app.modules.automation.workshop.company_model") as model:
            response=client.post("/api/automation/drafts",files={"file":("long.pdf",data.getvalue(),"application/pdf")})
            self.assertEqual(response.status_code,422)
            model.assert_not_called()

    def test_upload_dialog_accepts_supported_formats(self):
        with tempfile.TemporaryDirectory() as root, TestClient(create_app(root)) as client:
            html=client.get("/automation/").text
            self.assertNotIn('name="target_id"', html)
            for extension in (".docx",".pdf",".png",".jpg",".jpeg",".txt",".md"):
                self.assertIn(extension,html)

    def test_word_exceeding_text_limit_is_rejected(self):
        import zipfile
        raw=io.BytesIO()
        with zipfile.ZipFile(raw,"w") as archive:
            archive.writestr("word/document.xml","<document><p><t>"+"x"*35001+"</t></p></document>")
        with tempfile.TemporaryDirectory() as root, TestClient(create_app(root)) as client, patch("app.modules.automation.workshop.company_model") as model:
            result=client.post("/api/automation/drafts",files={"file":("long.docx",raw.getvalue())})
            self.assertEqual(result.status_code,422)
            model.assert_not_called()

    def test_word_exceeding_image_limit_is_rejected(self):
        import zipfile
        raw=io.BytesIO()
        xml='<document xmlns:r="urn:r"><p>'+''.join('<blip r:embed="r%d"/>'%i for i in range(17))+'</p></document>'
        rels='<Relationships>'+''.join('<Relationship Id="r%d" Target="media/a.png"/>'%i for i in range(17))+'</Relationships>'
        with zipfile.ZipFile(raw,"w") as archive:
            archive.writestr("word/document.xml",xml)
            archive.writestr("word/_rels/document.xml.rels",rels)
            archive.writestr("word/media/a.png",image_bytes("PNG"))
        with tempfile.TemporaryDirectory() as root, TestClient(create_app(root)) as client, patch("app.modules.automation.workshop.company_model") as model:
            result=client.post("/api/automation/drafts",files={"file":("images.docx",raw.getvalue())})
            self.assertEqual(result.status_code,422)
            model.assert_not_called()
