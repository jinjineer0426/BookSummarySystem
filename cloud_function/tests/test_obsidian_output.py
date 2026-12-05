import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

CLOUD_FUNCTION_DIR = Path(__file__).resolve().parents[1]
if str(CLOUD_FUNCTION_DIR) not in sys.path:
    sys.path.insert(0, str(CLOUD_FUNCTION_DIR))

import config  # noqa: E402
import main as cf_main  # noqa: E402
from services.index_service import IndexService  # noqa: E402
from tasks import finalizer  # noqa: E402


class FakeRequest:
    def __init__(self, payload=None):
        self._payload = payload or {}

    def get_json(self, silent=True):
        return self._payload


class TestObsidianOutputConfig(unittest.TestCase):
    def test_defaults_isolate_books_and_disable_concept_graph(self):
        with patch.object(config, "_config_loader", None), patch.dict(os.environ, {}, clear=True):
            cfg = config.get_obsidian_output_config()

        self.assertEqual(cfg["books_dir"], "90_Library/books")
        self.assertEqual(cfg["books_index_path"], "90_Library/00_Books_Index.md")
        self.assertFalse(cfg["enable_concept_index"])
        self.assertFalse(cfg["enable_weekly_report"])
        self.assertFalse(cfg["enable_inbox_processing"])
        self.assertFalse(cfg["emit_wiki_links"])

    def test_config_loader_boolean_and_path_overrides(self):
        loader = MagicMock()
        overrides = {
            "obsidian_output.books_dir": "custom/books",
            "obsidian_output.books_index_path": "custom/index.md",
            "obsidian_output.enable_concept_index": "true",
            "obsidian_output.enable_weekly_report": False,
            "obsidian_output.enable_inbox_processing": "1",
            "obsidian_output.emit_wiki_links": "false",
        }
        loader.get.side_effect = lambda key: overrides.get(key)

        with patch.object(config, "get_config_loader", return_value=loader):
            cfg = config.get_obsidian_output_config()

        self.assertEqual(cfg["books_dir"], "custom/books")
        self.assertEqual(cfg["books_index_path"], "custom/index.md")
        self.assertTrue(cfg["enable_concept_index"])
        self.assertFalse(cfg["enable_weekly_report"])
        self.assertTrue(cfg["enable_inbox_processing"])
        self.assertFalse(cfg["emit_wiki_links"])


class TestMarkdownAndIndexFormatting(unittest.TestCase):
    def _sample_book_data(self):
        return {
            "title": "Sample Book",
            "author": "Author Name",
            "suggestedSubfolder": "Strategy",
            "allKeyConcepts": ["Concept A", "Concept B"],
            "summary": "Overall summary text.",
            "chapters": [
                {
                    "title": "Chapter 1",
                    "summary": "This chapter covers important concepts in depth.",
                    "keyConcepts": ["Concept A", "Concept C"],
                }
            ],
        }

    def test_format_as_markdown_omits_wiki_links_by_default(self):
        md = finalizer._format_as_markdown(self._sample_book_data(), "file123")
        self.assertNotIn("[[", md)
        self.assertIn("- **Topics**: Concept A, Concept B", md)
        self.assertIn("**Key Concepts**: Concept A, Concept C", md)
        self.assertIn('concepts: ["Concept A", "Concept B"]', md)

    def test_format_as_markdown_emits_wiki_links_when_enabled(self):
        md = finalizer._format_as_markdown(
            self._sample_book_data(), "file123", emit_wiki_links=True
        )
        self.assertIn("- **Topics**: [[Concept A]] [[Concept B]]", md)
        self.assertIn("**Key Concepts**: [[Concept A]] [[Concept C]]", md)

    def test_update_books_index_uses_markdown_links_and_prevents_duplicates(self):
        stored = {}

        class FakeGcs:
            def read_obsidian_file(self, path):
                return stored.get(path, "")

            def write_to_obsidian_vault(self, path, content):
                stored[path] = content
                return f"gs://vault/{path}"

        svc = IndexService(FakeGcs(), MagicMock())
        svc.update_books_index("Test: Book", "Taro", "Business")
        svc.update_books_index("Test: Book", "Taro", "Business")

        content = stored["90_Library/00_Books_Index.md"]
        expected_line = "- [Test: Book](books/Test_ Book.md) (Taro) - Business"
        self.assertIn(expected_line, content)
        self.assertNotIn("[[", content)
        self.assertEqual(content.count(expected_line), 1)


class TestFinalizerAndDisabledEndpoints(unittest.TestCase):
    def test_finalize_book_isolates_output_and_skips_concept_normalization(self):
        written_files = {}

        class FakeBlob:
            def __init__(self, name, exists_val=True, text_val=""):
                self.name = name
                self._exists = exists_val
                self._text = text_val

            def exists(self):
                return self._exists

            def download_as_text(self):
                return self._text

        blobs = {
            "jobs/job-1/metadata.json": json.dumps(
                {
                    "job_id": "job-1",
                    "file_id": "drive-file-123456789012345",
                    "book_title": "Test Book",
                    "category": "Business",
                    "total_chapters": 1,
                }
            ),
            "jobs/job-1/chapter_0.json": json.dumps(
                {
                    "title": "Ch 1",
                    "summary": "Detailed summary for chapter one.",
                    "keyConcepts": ["C1", "C1", "C2"],
                }
            ),
        }

        fake_gcs = MagicMock()
        fake_gcs.bucket.blob.side_effect = lambda path: FakeBlob(
            path, exists_val=path in blobs, text_val=blobs.get(path, "")
        )
        fake_gcs.read_obsidian_file.side_effect = lambda path: written_files.get(path, "")

        def fake_write(path, content):
            written_files[path] = content
            return f"gs://obsidian/{path}"

        fake_gcs.write_to_obsidian_vault.side_effect = fake_write

        fake_gemini = MagicMock()
        fake_gemini.generate_content.return_value = {
            "title": "Test Book",
            "author": "Author A",
            "suggestedSubfolder": "Business",
            "allKeyConcepts": ["C1", "C2", "C1"],
            "summary": "Book summary body.",
        }

        fake_tracker = MagicMock()

        with patch.object(finalizer, "GcsService", return_value=fake_gcs), patch.object(
            finalizer, "GeminiService", return_value=fake_gemini
        ), patch.object(finalizer, "JobLogger", return_value=MagicMock()), patch.object(
            finalizer, "JobTracker", return_value=fake_tracker
        ), patch.object(
            finalizer, "ConceptNormalizer"
        ) as mock_normalizer, patch.object(
            finalizer.IndexService, "update_concepts_index"
        ) as mock_update_concepts, patch.object(
            config, "_config_loader", None
        ), patch.dict(
            os.environ, {}, clear=True
        ):
            body, status = finalizer.finalize_book(FakeRequest({"job_id": "job-1"}))

        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["gcs_uri"], "gs://obsidian/90_Library/books/Test Book.md")
        self.assertIn("90_Library/books/Test Book.md", written_files)
        self.assertIn("90_Library/00_Books_Index.md", written_files)
        self.assertNotIn("[[", written_files["90_Library/books/Test Book.md"])
        self.assertIn("- [Test Book](books/Test Book.md) (Author A) - Business", written_files["90_Library/00_Books_Index.md"])
        mock_normalizer.assert_not_called()
        mock_update_concepts.assert_not_called()
        fake_gcs.flush_all_pending.assert_not_called()
        fake_tracker.mark_completed.assert_called_once()

    def test_process_gcs_inbox_returns_disabled_when_flag_is_false(self):
        with patch.object(config, "_config_loader", None), patch.dict(
            os.environ, {}, clear=True
        ), patch.object(cf_main, "GcsService") as mock_gcs:
            body, status, _ = cf_main.process_gcs_inbox(SimpleNamespace())

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "disabled")
        mock_gcs.assert_not_called()

    def test_analyze_concepts_returns_disabled_when_flag_is_false(self):
        with patch.object(config, "_config_loader", None), patch.dict(
            os.environ, {}, clear=True
        ), patch.object(cf_main, "GcsService") as mock_gcs:
            body, status, _ = cf_main.analyze_concepts(SimpleNamespace())

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "disabled")
        mock_gcs.assert_not_called()


if __name__ == "__main__":
    unittest.main()
