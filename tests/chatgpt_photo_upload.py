"""Synthetic tests for the ChatGPT photo bridge; no real network or inventory."""
import asyncio
import base64
import hashlib
import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gateway"))
from chatgpt_photo_upload import (
    ChatGPTFile, MAX_BYTES, attach_original, download_image,
    inspect_image, register_chatgpt_photo_tool, validate_url, configured_file_hosts,
)

URL = "https://files.oaiusercontent.com/example?synthetic=1"
ITEM = "synthetic-item"
ATTACHMENT = "synthetic-photo"


def photo(fmt="PNG"):
    buffer = io.BytesIO()
    Image.new("RGB", (24, 16), "blue").save(buffer, format=fmt)
    return buffer.getvalue()


class Stream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


class UploadTests(unittest.TestCase):
    def test_file_schema_and_metadata(self):
        server = FastMCP("Synthetic")
        name = register_chatgpt_photo_tool(server, "https://ferret.example.invalid/mcp", "synthetic")
        tools = asyncio.run(server.list_tools())
        tool = next(t for t in tools if t.name == name)
        self.assertEqual(tool.meta["openai/fileParams"], ["file"])
        schema = ChatGPTFile.model_json_schema()
        self.assertEqual(set(schema["properties"]), {"download_url", "file_id", "mime_type", "file_name"})
        self.assertEqual(set(schema["required"]), {"download_url", "file_id"})
        self.assertFalse(schema["additionalProperties"])

    def test_url_boundary(self):
        validate_url(URL)
        for url in (
            "http://files.oaiusercontent.com/a", "https://127.0.0.1/a",
            "https://files.oaiusercontent.com.evil.invalid/a",
            "https://files.oaiusercontent.com@evil.invalid/a",
            "https://user@files.oaiusercontent.com/a",
            "https://files.oaiusercontent.com:8443/a", "file:///etc/passwd",
            "https://files.oaiusercontent.com/a#fragment",
        ):
            with self.subTest(url=url), self.assertRaises(ToolError):
                validate_url(url)

    def test_redacted_url_diagnostics_and_operator_allowlist(self):
        url = "https://downloads.example.invalid/private?sig=SECRET"
        with self.assertRaises(ToolError) as error:
            validate_url(url)
        self.assertIn("downloads.example.invalid", str(error.exception))
        self.assertIn("hostname not allowed", str(error.exception))
        self.assertNotIn("SECRET", str(error.exception))
        self.assertNotIn("/private", str(error.exception))
        with patch.dict("os.environ", {"FERRET_CHATGPT_FILE_HOSTS": "downloads.example.invalid"}):
            hosts = configured_file_hosts()
            validate_url(url, hosts)
            validate_url(URL, hosts)
            with self.assertRaises(ToolError):
                validate_url("https://downloads.example.invalid.evil.invalid/a", hosts)
        for value in ("*.example.invalid", "https://example.invalid", "127.0.0.1",
                      "nas.local", "localhost", "example.invalid:443"):
            with patch.dict("os.environ", {"FERRET_CHATGPT_FILE_HOSTS": value}):
                with self.assertRaises(ValueError):
                    configured_file_hosts()
        with self.assertRaises(ToolError) as error:
            validate_url("https://user:SECRET@files.oaiusercontent.com/path")
        self.assertNotIn("SECRET", str(error.exception))
        self.assertIn("credentials", str(error.exception))

    def test_download_preserves_bytes_and_does_not_send_token(self):
        raw = photo()
        def handler(request):
            self.assertEqual(str(request.url), URL)
            self.assertNotIn("Authorization", request.headers)
            return httpx.Response(200, stream=Stream([raw[:20], raw[20:]]))
        f = ChatGPTFile(download_url=URL, file_id="synthetic")
        self.assertEqual(asyncio.run(download_image(f, transport=httpx.MockTransport(handler))), raw)

    def test_redirect_http_error_and_stream_limit(self):
        for response in (
            httpx.Response(302, headers={"location": "https://127.0.0.1/secret"}),
            httpx.Response(403),
            httpx.Response(200, headers={"content-length": str(MAX_BYTES + 1)}),
            httpx.Response(200, stream=Stream([b"x" * MAX_BYTES, b"x"])),
        ):
            calls = []
            def handler(request):
                calls.append(str(request.url))
                return response
            with self.assertRaises(ToolError):
                asyncio.run(download_image(ChatGPTFile(download_url=URL, file_id="synthetic"),
                                           transport=httpx.MockTransport(handler)))
            self.assertEqual(calls, [URL])

    def test_image_validation(self):
        for fmt, ext in (("PNG", "png"), ("JPEG", "jpg"), ("WEBP", "webp")):
            self.assertEqual(inspect_image(photo(fmt)), ext)
        for raw, mime in ((b"not an image", ""), (photo(), "image/jpeg"),
                          (photo("GIF"), ""), (photo("PNG")[:25], "")):
            with self.assertRaises(ToolError):
                inspect_image(raw, mime)

    def test_verified_original_upload_and_idempotent_retry(self):
        raw = photo()
        filename = "chatgpt-" + hashlib.sha256(raw).hexdigest() + ".png"
        match = {"id": ATTACHMENT, "filename": filename, "kind": "photo"}
        with patch("chatgpt_photo_upload.FerretMCP") as factory:
            backend = factory.return_value.__enter__.return_value
            backend.call.side_effect = [
                {"id": ITEM, "attachments": []},
                {"attachment": ATTACHMENT},
                {"id": ITEM, "attachments": [match]},
            ]
            result = attach_original("https://ferret.example.invalid/mcp", "synthetic", ITEM, raw, "png")
            self.assertEqual(result["attachmentId"], ATTACHMENT)
            self.assertFalse(result["alreadyAttached"])
            args = backend.call.call_args_list[1].args
            self.assertEqual(args[0], "add_photo")
            self.assertEqual(base64.b64decode(args[1]["data"]), raw)
            self.assertEqual(args[1]["itemId"], ITEM)
            backend.call.reset_mock()
            backend.call.side_effect = None
            backend.call.return_value = {"id": ITEM, "attachments": [match]}
            result = attach_original("https://ferret.example.invalid/mcp", "synthetic", ITEM, raw, "png")
            self.assertTrue(result["alreadyAttached"])
            backend.call.assert_called_once_with("get_item", {"id": ITEM})

    def test_lost_upload_response_is_reconciled_without_replay(self):
        raw = photo()
        filename = "chatgpt-" + hashlib.sha256(raw).hexdigest() + ".png"
        match = {"id": ATTACHMENT, "filename": filename, "kind": "photo"}
        first = MagicMock()
        second = MagicMock()
        first.call.side_effect = [
            {"id": ITEM, "attachments": []},
            httpx.ReadTimeout("synthetic lost response"),
        ]
        second.call.return_value = {"id": ITEM, "attachments": [match]}
        with patch("chatgpt_photo_upload.FerretMCP") as factory:
            factory.return_value.__enter__.side_effect = [first, second]
            result = attach_original("https://ferret.example.invalid/mcp", "synthetic", ITEM, raw, "png")
        self.assertEqual(result["attachmentId"], ATTACHMENT)
        self.assertTrue(result["alreadyAttached"])
        self.assertEqual([c.args[0] for c in first.call.call_args_list], ["get_item", "add_photo"])
        second.call.assert_called_once_with("get_item", {"id": ITEM})

    def test_failed_precheck_does_not_write(self):
        with patch("chatgpt_photo_upload.FerretMCP") as factory:
            backend = factory.return_value.__enter__.return_value
            backend.call.side_effect = httpx.ReadTimeout("synthetic")
            with self.assertRaisesRegex(ToolError, "no upload was started"):
                attach_original("https://ferret.example.invalid/mcp", "synthetic", ITEM, photo(), "png")
            backend.call.assert_called_once_with("get_item", {"id": ITEM})

    def test_unconfirmed_attachment_fails(self):
        with patch("chatgpt_photo_upload.FerretMCP") as factory:
            backend = factory.return_value.__enter__.return_value
            backend.call.side_effect = [{"id": ITEM, "attachments": []},
                                        {"attachment": ATTACHMENT},
                                        {"id": ITEM, "attachments": []}]
            with self.assertRaises(ToolError):
                attach_original("https://ferret.example.invalid/mcp", "synthetic", ITEM, photo(), "png")


if __name__ == "__main__":
    unittest.main()
