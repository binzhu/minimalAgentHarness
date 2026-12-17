"""read_document: page text, page ranges, sizes, tool binding and config.

Run with:

    python3 -m unittest tests.miniagent.attachments.test_read -v
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from miniagent.agent.tools import build_toolbox
from miniagent.attachments.protocol import AttachmentError
from miniagent.attachments.read import NO_TEXT, read_document
from miniagent.config import (
    ConfigError,
    ReadDocumentSettings,
    ToolsSettings,
    load_server_config,
)


def make_pdf(pages: list[str]) -> bytes:
    """A small valid PDF (Helvetica, 12 pt) with one text string per page."""
    objects: list[bytes] = []
    page_refs = []
    font_obj = 3 + len(pages) * 2
    for index, text in enumerate(pages):
        content_obj = 3 + index * 2
        page_obj = content_obj + 1
        page_refs.append(f"{page_obj} 0 R")
        escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode("latin-1")
        objects.append(
            f"<< /Length {len(stream)} >>\nstream\n".encode("latin-1")
            + stream + b"\nendstream"
        )
        objects.append(
            ("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
             f"/Resources << /Font << /F1 {font_obj} 0 R >> >> "
             f"/Contents {content_obj} 0 R >>").encode("latin-1")
        )
    kids = " ".join(page_refs)
    first = (b"<< /Type /Catalog /Pages 2 0 R >>",
             f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>"
             .encode("latin-1"))
    font = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
    all_objects = [first[0], first[1], *objects, font]

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, body in enumerate(all_objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode("latin-1")
        out += body
        out += b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(all_objects) + 1}\n".encode("latin-1")
    out += b"0000000000 65535 f \n"
    for offset in offsets[1:]:
        out += f"{offset:010d} 00000 n \n".encode("latin-1")
    out += (f"trailer\n<< /Size {len(all_objects) + 1} "
            f"/Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n").encode("latin-1")
    return bytes(out)


class ReadDocumentTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp())

    def test_text_file_and_cap(self) -> None:
        path = self.dir / "notes.md"
        path.write_text("# Title\n\nSome body text.", encoding="utf-8")
        out = read_document(path, max_chars=500)
        self.assertIn("File: notes.md (Markdown, 24 chars)", out)
        self.assertIn("Some body text.", out)
        long_path = self.dir / "long.txt"
        long_path.write_text("word " * 200, encoding="utf-8")
        capped = read_document(long_path, max_chars=200)
        self.assertLessEqual(len(capped), 200)
        self.assertIn("cut at the output limit", capped)

    def test_pdf_pages_range_and_limit(self) -> None:
        path = self.dir / "report.pdf"
        path.write_bytes(make_pdf([
            "First page text with enough words for the reader.",
            "Second page text with different content here.",
        ]))
        out = read_document(path)
        self.assertIn("File: report.pdf (PDF, 2 pages)", out)
        self.assertIn("--- page 1 of 2 ---", out)
        self.assertIn("First page text", out)
        self.assertIn("--- page 2 of 2 ---", out)
        self.assertIn("Second page text", out)

        only_two = read_document(path, start_page=2, end_page=2)
        self.assertIn("Pages 2-2 of 2.", only_two)
        self.assertNotIn("First page", only_two)
        self.assertIn("Second page", only_two)

        limited = read_document(path, max_pages=1)
        self.assertIn("Pages 1-1 of 2.", limited)
        self.assertIn("page limit 1", limited)
        self.assertNotIn("Second page", limited)

    def test_pdf_scanned_page_note(self) -> None:
        path = self.dir / "scan.pdf"
        path.write_bytes(make_pdf(["", "Text on the second page is readable."]))
        out = read_document(path)
        self.assertIn(NO_TEXT, out)
        self.assertIn("Text on the second page", out)

    def test_pdf_page_errors(self) -> None:
        path = self.dir / "one.pdf"
        path.write_bytes(make_pdf(["Only one page of useful text here."]))
        with self.assertRaises(AttachmentError):
            read_document(path, start_page=3)
        with self.assertRaises(AttachmentError):
            read_document(path, start_page=2, end_page=1)

    def test_unsupported_and_image_files(self) -> None:
        binary = self.dir / "data.bin"
        binary.write_bytes(b"\x00\x01\x02\x03")
        with self.assertRaises(AttachmentError) as caught:
            read_document(binary)
        self.assertIn("unsupported file type", str(caught.exception))
        with self.assertRaises(AttachmentError):
            read_document(self.dir / "missing.pdf")

    def test_tool_binding_and_paths(self) -> None:
        workspace = Path(tempfile.mkdtemp())
        tools_path = workspace / "tools.json"
        tools_path.write_text(json.dumps({"tools": [{
            "name": "read_document",
            "description": "read",
            "parameters": {"type": "object", "properties": {}},
        }]}))
        box = build_toolbox(
            workspace, schemas_path=tools_path,
            agent_tools=frozenset({"read_document"}),
            tool_settings=ToolsSettings(read_document=ReadDocumentSettings(
                max_chars=200, max_pages=1)),
        )
        (workspace / "notes.txt").write_text("hello " * 100, encoding="utf-8")
        out = box.call("read_document", json.dumps({"path": "notes.txt"}))
        self.assertIn("File: notes.txt", out)
        self.assertLessEqual(len(out), 300)
        escaped = box.call("read_document", json.dumps({"path": "../x.txt"}))
        self.assertTrue(escaped.startswith("ERROR: path escapes the workspace"))
        bad_page = box.call("read_document", json.dumps(
            {"path": "notes.txt", "start_page": "abc"}))
        self.assertIn("start_page must be an integer", bad_page)
        missing = box.call("read_document", json.dumps({"path": "none.txt"}))
        self.assertTrue(missing.startswith("ERROR: no such file"))


class ReadDocumentConfigTest(unittest.TestCase):
    def test_settings_parse_and_validate(self) -> None:
        path = Path(tempfile.mkdtemp()) / "server.json"
        path.write_text(json.dumps({"tools": {"read_document": {
            "max_chars": 1000, "max_pages": 5}}}))
        cfg = load_server_config(path)
        self.assertEqual(cfg.tools.read_document.max_chars, 1000)
        self.assertEqual(cfg.tools.read_document.max_pages, 5)
        path.write_text(json.dumps({"tools": {}}))
        cfg = load_server_config(path)
        self.assertEqual(cfg.tools.read_document.max_chars, 10000)
        self.assertEqual(cfg.tools.read_document.max_pages, 20)
        path.write_text(json.dumps({"tools": {"read_document": {
            "max_chars": 100}}}))
        with self.assertRaises(ConfigError):
            load_server_config(path)
        path.write_text(json.dumps({"tools": {"read_document": {
            "nope": 1}}}))
        with self.assertRaises(ConfigError):
            load_server_config(path)


if __name__ == "__main__":
    unittest.main()
