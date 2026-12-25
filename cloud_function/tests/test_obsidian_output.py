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
from services import book_format  # noqa: E402
from services.index_service import (  # noqa: E402
    ALLOWED_BOOK_CATEGORIES,
    IndexService,
    normalize_book_category,
)
from services import index_service as index_service_module  # noqa: E402
from services.pdf_processor import resolve_toc_page_ranges  # noqa: E402
from tasks import chapter_worker, finalizer  # noqa: E402


class FakeRequest:
    method = "POST"
    path = "/"

    def __init__(self, payload=None):
        self._payload = payload or {}

    def get_data(self, as_text=False):
        return json.dumps(self._payload)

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


class FakeIndexGcs:
    def __init__(self, initial=None):
        self.stored = dict(initial or {})
        self.writes = 0

    def read_obsidian_file(self, path):
        return self.stored.get(path, "")

    def write_to_obsidian_vault(self, path, content):
        self.writes += 1
        self.stored[path] = content
        return f"gs://vault/{path}"


class TestCategoryNormalization(unittest.TestCase):
    def test_allowed_categories_are_fixed_six(self):
        self.assertEqual(
            list(ALLOWED_BOOK_CATEGORIES),
            [
                "Business & Management",
                "Tech & Data",
                "Science & Engineering",
                "Humanities & Society",
                "Career & Self",
                "Other",
            ],
        )

    def test_legacy_and_llm_labels_map_to_allowed_values(self):
        cases = {
            "Business": "Business & Management",
            "Technical": "Tech & Data",
            "Humanities/Business": "Humanities & Society",
            "ビジネス/人文科学": "Business & Management",
            "ビジネス": "Business & Management",
            "人文科学": "Humanities & Society",
            "社会科学": "Humanities & Society",
            "Computer Science": "Tech & Data",
            "Neuroscience": "Science & Engineering",
            "歴史": "Humanities & Society",
            "統計学": "Tech & Data",
            "自然科学": "Science & Engineering",
            "キャリア・自己啓発": "Career & Self",
            "tech & data": "Tech & Data",
            "Business and Management": "Business & Management",
            "Science&Engineering": "Science & Engineering",
            "Other": "Other",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_book_category(raw), expected)

    def test_list_and_fallback_and_unknown(self):
        self.assertEqual(normalize_book_category(["Business", "Business"]), "Business & Management")
        self.assertEqual(normalize_book_category("", "Technical"), "Tech & Data")
        self.assertEqual(normalize_book_category("???", "Humanities"), "Humanities & Society")
        self.assertEqual(normalize_book_category("zzz", ""), "Other")
        self.assertEqual(normalize_book_category(None), "Other")
        # Short English keywords must not match inside other words ("literature" != "it").
        self.assertEqual(normalize_book_category("Literature"), "Humanities & Society")

    def test_output_is_always_allowed(self):
        for raw in ["Business", "x", "データ分析", "Humanities/Business", "", None, ["a", "b"]]:
            self.assertIn(normalize_book_category(raw), ALLOWED_BOOK_CATEGORIES)


class TestMarkdownAndIndexFormatting(unittest.TestCase):
    def _sample_book_data(self):
        return {
            "title": 'Sample "Book"',
            "author": "Author Name",
            "category": "Business",
            "coreThesis": "Core thesis sentence.",
            "whenToUse": "チームの議論が停滞したとき",
            "executiveSummary": {
                "coreThesis": "Exec core.",
                "decisionRules": ["Rule 1", "Rule 2", "Rule 3"],
                "boundaries": ["Boundary 1"],
                "whenToUse": "Exec when.",
            },
            "uniqueConcepts": [
                {"name": "Niceな職場 vs Kindな職場", "definition": "Def A.", "aiPromptHint": "Hint A."},
                {"name": "対話", "definition": "generic", "aiPromptHint": "x"},
            ],
            "chapters": [
                {"title": "Chapter 1", "summary": "This chapter covers important concepts in depth."},
            ],
        }

    def test_format_as_markdown_new_structure(self):
        md = finalizer._format_as_markdown(self._sample_book_data(), "file123")
        self.assertTrue(md.startswith("---\n"))
        self.assertIn('title: "Sample \\"Book\\""', md)
        self.assertIn('category: "Business & Management"', md)
        self.assertIn('when_to_use: "チームの議論が停滞したとき"', md)
        self.assertIn('source_url: "https://drive.google.com/file/d/file123/view"', md)
        self.assertRegex(md, r"processed_date: \d{4}-\d{2}-\d{2}")
        self.assertIn("- **Category**: Business & Management", md)
        self.assertIn("## Summary\n- **中心命題**: Exec core.\n- **判断軸・原則**:\n  - Rule 1", md)
        self.assertIn("- **成立条件・限界**:\n  - Boundary 1", md)
        self.assertIn("- **参照すべき場面**: Exec when.", md)
        self.assertIn("### Chapter 1\nThis chapter covers important concepts in depth.", md)
        self.assertIn(
            "## Unique Concepts\n\n### Niceな職場 vs Kindな職場\n- **1行定義**: Def A.\n"
            "- **AIにこう指示すると効く**: Hint A.",
            md,
        )
        # Generic term is filtered out; legacy triple keyword output is gone.
        self.assertNotIn("### 対話", md)
        for legacy in ("concepts:", "**Topics**", "**Key Concepts**", "[[", '"Business"]'):
            self.assertNotIn(legacy, md)
        # Unique Concepts is the last section.
        self.assertGreater(md.index("## Unique Concepts"), md.index("## Chapter Summaries"))

    def test_front_matter_values_are_valid_json_strings(self):
        md = finalizer._format_as_markdown(self._sample_book_data(), "")
        front = md.split("---\n")[1]
        for line in front.strip().splitlines():
            key, value = line.split(": ", 1)
            if key != "processed_date":
                self.assertIsInstance(json.loads(value), str, key)

    def test_unique_concepts_section_omitted_when_empty(self):
        data = self._sample_book_data()
        data["uniqueConcepts"] = []
        md = finalizer._format_as_markdown(data, "file123")
        self.assertNotIn("## Unique Concepts", md)

    def test_unique_concepts_capped_at_five_and_deduped(self):
        raw = [{"name": f"造語{i}", "definition": "d", "aiPromptHint": "h"} for i in range(8)]
        raw.append({"name": "造語0", "definition": "dup", "aiPromptHint": "h"})
        raw.append({"name": "", "definition": "no name"})
        cleaned = book_format.sanitize_unique_concepts(raw)
        self.assertEqual([c["name"] for c in cleaned], [f"造語{i}" for i in range(5)])

    def test_sanitize_book_summary_normalizes_category_and_fallbacks(self):
        result = book_format.sanitize_book_summary(
            {"title": "T", "category": "Technical", "coreThesis": "c", "executiveSummary": {}},
            input_title="X",
        )
        self.assertEqual(result["category"], "Tech & Data")
        self.assertEqual(result["executiveSummary"]["coreThesis"], "c")
        self.assertEqual(result["uniqueConcepts"], [])
        empty = book_format.sanitize_book_summary(None, input_title="Fallback", input_category="Business")
        self.assertEqual(empty["title"], "Fallback")
        self.assertEqual(empty["category"], "Business & Management")

    def test_book_summary_prompt_contains_rules(self):
        prompt = book_format.build_book_summary_prompt("A_B", "Business", "### c1\ntext")
        for needle in ("uniqueConcepts", "最大 5 個", "抽出禁止", "常体", "Business & Management", "### c1"):
            self.assertIn(needle, prompt)

    def test_update_books_index_catalog_format_and_link_escaping(self):
        gcs = FakeIndexGcs()
        svc = IndexService(gcs, MagicMock())
        svc.update_books_index(
            "Test: Book (2nd) [ja]", "Taro", "Business",
            core_thesis="核心の一文。", when_to_use="判断に迷うとき",
        )
        content = gcs.stored["90_Library/00_Books_Index.md"]
        self.assertIn("## Business & Management", content)
        self.assertIn(
            "- [Test: Book (2nd) \\[ja\\]](books/Test_%20Book%20%282nd%29%20%5Bja%5D.md) — Taro\n"
            "  - **核心**: 核心の一文。\n"
            "  - **参照場面**: 判断に迷うとき",
            content,
        )
        self.assertNotIn("[[", content)

    def test_update_books_index_japanese_path_kept_and_spaces_encoded(self):
        gcs = FakeIndexGcs()
        IndexService(gcs, MagicMock()).update_books_index("心理的安全性 最強の教科書", "著者", "Business")
        self.assertIn(
            "(books/心理的安全性%20最強の教科書.md)", gcs.stored["90_Library/00_Books_Index.md"]
        )

    def test_update_books_index_upsert_replaces_and_moves_category(self):
        gcs = FakeIndexGcs()
        svc = IndexService(gcs, MagicMock())
        svc.update_books_index("Book A", "Taro", "Business", core_thesis="old")
        svc.update_books_index("Book B", "Hanako", "Technical", core_thesis="b")
        svc.update_books_index("Book A", "Taro", "Humanities", core_thesis="new", when_to_use="w")
        content = gcs.stored["90_Library/00_Books_Index.md"]
        self.assertEqual(content.count("](books/Book%20A.md)"), 1)
        self.assertNotIn("old", content)
        self.assertNotIn("## Business & Management", content)  # emptied category removed
        humanities = content.index("## Humanities & Society")
        self.assertGreater(content.index("[Book A]"), humanities)
        self.assertIn("  - **核心**: new\n  - **参照場面**: w", content)
        self.assertIn("[Book B](books/Book%20B.md) — Hanako\n  - **核心**: b", content)

    def test_update_books_index_is_idempotent(self):
        gcs = FakeIndexGcs()
        svc = IndexService(gcs, MagicMock())
        svc.update_books_index("Book A", "Taro", "Business", core_thesis="c")
        first = gcs.stored["90_Library/00_Books_Index.md"]
        svc.update_books_index("Book A", "Taro", "Business", core_thesis="c")
        self.assertEqual(gcs.stored["90_Library/00_Books_Index.md"], first)
        self.assertEqual(gcs.writes, 1)

    def test_update_books_index_migrates_legacy_lines_and_dedupes(self):
        legacy = (
            "# Books Index\n\nmy note\n"
            "- [Test: Book](books/Test_ Book.md) (Taro) - Business\n"
            "- [Other](books/Other.md) (Jiro) - Technical\n"
            "- [Other](books/Other.md) (Jiro) - Technical\n"
        )
        gcs = FakeIndexGcs({"90_Library/00_Books_Index.md": legacy})
        IndexService(gcs, MagicMock()).update_books_index("Test: Book", "Taro", "Business", core_thesis="c")
        content = gcs.stored["90_Library/00_Books_Index.md"]
        self.assertTrue(content.startswith("# Books Index\n\nmy note\n"))
        self.assertEqual(content.count("Test: Book]"), 1)
        self.assertEqual(content.count("[Other]"), 1)
        self.assertIn("## Tech & Data\n\n- [Other](books/Other.md) — Jiro", content)
        self.assertIn("[Test: Book](books/Test_%20Book.md) — Taro\n  - **核心**: c", content)


class TestChapterWorker(unittest.TestCase):
    def test_short_chapter_single_call_with_new_prompt(self):
        gemini = MagicMock()
        gemini.generate_content.return_value = {"summary": "中心主張である。\n\n- **論点**: 内容"}
        result = chapter_worker._generate_chapter_summary(
            gemini, {"title": "第1章", "content": "あ" * 45000}, "Book"
        )
        self.assertEqual(gemini.generate_content.call_count, 1)
        prompt = gemini.generate_content.call_args[0][0]
        self.assertIn("常体", prompt)
        self.assertIn("- **論点ラベル**: 内容", prompt)
        for removed in ("Existing Concepts", "keyConcepts", "business applications", "dictionary style"):
            self.assertNotIn(removed, prompt)
        self.assertEqual(result, {"title": "第1章", "summary": "中心主張である。\n\n- **論点**: 内容"})

    def test_long_chapter_two_stage_without_truncation(self):
        content = "\n".join(f"段落{i:05d}" + "い" * 90 for i in range(1500))  # ~145k chars
        self.assertGreater(len(content), 45000)
        prompts = []

        def fake_generate(prompt, max_retries=3):
            prompts.append(prompt)
            if "Part Summaries:" in prompt:
                return {"summary": "統合要約である。\n\n- **論点**: x"}
            return {"partSummary": f"- **パート**: {len(prompts)}"}

        gemini = MagicMock()
        gemini.generate_content.side_effect = fake_generate
        result = chapter_worker._generate_chapter_summary(gemini, {"title": "Full Text", "content": content}, "Book")
        parts = chapter_worker.split_long_text(content)
        self.assertEqual(len(parts), 4)
        self.assertEqual("".join(parts), content)  # nothing dropped
        self.assertTrue(all(len(p) <= 45000 for p in parts))
        self.assertEqual(len(prompts), len(parts) + 1)
        self.assertIn("段落01499", prompts[len(parts) - 1])  # tail of the text is summarized
        self.assertNotIn("Truncated", "".join(prompts))
        self.assertEqual(result["summary"], "統合要約である。\n\n- **論点**: x")

    def test_split_caps_at_six_chunks_and_keeps_all_text(self):
        content = "x" * 400000
        parts = chapter_worker.split_long_text(content)
        self.assertEqual(len(parts), 6)
        self.assertEqual("".join(parts), content)

    def test_long_chapter_merge_failure_raises(self):
        gemini = MagicMock()
        gemini.generate_content.side_effect = [{"partSummary": "- a"}, {"partSummary": "- b"}, None]
        with self.assertRaises(chapter_worker.ChapterSummaryError):
            chapter_worker._generate_chapter_summary(gemini, {"title": "T", "content": "z" * 50000}, "B")

    def test_long_chapter_any_chunk_failure_raises_without_merging(self):
        gemini = MagicMock()
        # part 1 ok, part 2 fails (None after retries) -> must not merge the survivors
        gemini.generate_content.side_effect = [{"partSummary": "- a"}, None, {"summary": "merged"}]
        with self.assertRaises(chapter_worker.ChapterSummaryError):
            chapter_worker._generate_chapter_summary(gemini, {"title": "T", "content": "z" * 50000}, "B")
        self.assertEqual(gemini.generate_content.call_count, 2)

    def test_chunk_with_wrong_type_counts_as_failure(self):
        gemini = MagicMock()
        gemini.generate_content.side_effect = [{"partSummary": "- a"}, {"partSummary": {"x": 1}}]
        with self.assertRaises(chapter_worker.ChapterSummaryError):
            chapter_worker._generate_chapter_summary(gemini, {"title": "T", "content": "z" * 50000}, "B")

    def test_short_chapter_failure_raises(self):
        gemini = MagicMock()
        gemini.generate_content.return_value = None
        with self.assertRaises(chapter_worker.ChapterSummaryError):
            chapter_worker._generate_chapter_summary(gemini, {"title": "T", "content": "short"}, "B")

    def test_process_chapter_returns_500_and_saves_nothing_on_failure(self):
        fake_gcs = MagicMock()
        blob = MagicMock()
        blob.exists.return_value = True
        blob.download_as_text.return_value = json.dumps([{"title": "C1", "content": "text"}])
        fake_gcs.bucket.blob.return_value = blob
        gemini = MagicMock()
        gemini.generate_content.return_value = None
        with patch.object(chapter_worker, "GcsService", return_value=fake_gcs), patch.object(
            chapter_worker, "GeminiService", return_value=gemini
        ), patch.object(chapter_worker, "JobLogger", return_value=MagicMock()), patch.object(
            chapter_worker, "JobTracker", return_value=MagicMock()
        ), patch.object(chapter_worker, "_save_chapter_result") as mock_save:
            body, status = chapter_worker.process_chapter(
                FakeRequest({"job_id": "j", "chapter_number": 0, "book_title": "B"})
            )
        self.assertEqual(status, 500)
        mock_save.assert_not_called()
        blob.upload_from_string.assert_not_called()


class TestSanitizeRobustness(unittest.TestCase):
    def test_non_dict_responses(self):
        for raw in ([{"title": "x"}], "text", 42, None):
            with self.subTest(raw=raw):
                result = book_format.sanitize_book_summary(raw, input_title="T", input_category="Business")
                self.assertEqual(result["title"], "T")
                self.assertEqual(result["category"], "Business & Management")
                self.assertEqual(result["uniqueConcepts"], [])

    def test_wrongly_typed_fields_never_stringified(self):
        result = book_format.sanitize_book_summary({
            "title": {"a": 1},
            "author": 123,
            "category": {"x": "Business"},
            "coreThesis": ["list"],
            "whenToUse": 5,
            "executiveSummary": {
                "coreThesis": {"d": 1},
                "decisionRules": ["ok", {"bad": 1}, 3, ""],
                "boundaries": "single string",
                "whenToUse": None,
            },
            "uniqueConcepts": {"name": "not a list"},
        }, input_title="T")
        self.assertEqual(result["title"], "T")
        self.assertEqual(result["author"], "Unknown")
        self.assertEqual(result["category"], "Other")
        self.assertEqual(result["coreThesis"], "")
        self.assertEqual(result["executiveSummary"]["decisionRules"], ["ok"])
        self.assertEqual(result["executiveSummary"]["boundaries"], ["single string"])
        self.assertEqual(result["uniqueConcepts"], [])
        self.assertNotIn("{", json.dumps(result, ensure_ascii=False).replace('{"', "").replace("{}", ""))
        self.assertEqual(result["executiveSummary"]["decisionRules"], ["ok"])

    def test_executive_summary_not_dict(self):
        result = book_format.sanitize_book_summary({"coreThesis": "c", "executiveSummary": ["x"]})
        self.assertEqual(result["executiveSummary"]["coreThesis"], "c")
        self.assertEqual(result["executiveSummary"]["decisionRules"], [])

    def test_missing_summary_fields(self):
        full = book_format.sanitize_book_summary({
            "coreThesis": "c", "whenToUse": "w",
            "executiveSummary": {"decisionRules": ["r"], "boundaries": ["b"]},
        })
        self.assertEqual(book_format.missing_summary_fields(full), [])
        partial = book_format.sanitize_book_summary({"coreThesis": "c", "executiveSummary": {"decisionRules": ["r"]}})
        self.assertEqual(book_format.missing_summary_fields(partial), ["boundaries", "whenToUse"])
        self.assertEqual(
            book_format.missing_summary_fields(book_format.sanitize_book_summary(None)),
            ["coreThesis", "decisionRules", "boundaries", "whenToUse"],
        )

    def test_unique_concepts_require_all_three_fields(self):
        cleaned = book_format.sanitize_unique_concepts([
            {"name": "A", "definition": "d", "aiPromptHint": ""},
            {"name": "B", "definition": "", "aiPromptHint": "h"},
            {"name": "C", "definition": "d", "aiPromptHint": {"x": 1}},
            {"name": "マイクロアグレッション", "definition": "d", "aiPromptHint": "h"},
            {"name": "D", "definition": "d", "aiPromptHint": "h"},
            "not a dict",
        ])
        self.assertEqual([c["name"] for c in cleaned], ["D"])

    def test_prompt_has_generic_term_and_japanese_quality_rules(self):
        prompt = book_format.build_book_summary_prompt("T", "", "### c\nx")
        for needle in ("マイクロアグレッション", "アンコンシャスバイアス", "マネジャーの取扱説明書",
                       "主語と述語を対応させる", "根拠の範囲を正確に書く", "3 項目はすべて必須"):
            self.assertIn(needle, prompt)

    def test_short_chapter_body_is_not_replaced(self):
        md = book_format.format_book_markdown(
            {"title": "T", "chapters": [{"title": "C1", "summary": "短い。"},
                                        {"title": "C2", "summary": "   "},
                                        {"title": "C3", "summary": {"bad": 1}}]},
            processed_date="2026-01-01",
        )
        self.assertIn("### C1\n短い。", md)
        self.assertIn("### C2\n(Summary generation failed)", md)
        self.assertIn("### C3\n(Summary generation failed)", md)


class TestIndexParserRobustness(unittest.TestCase):
    def _upsert(self, content, title, **kw):
        return book_format.upsert_books_index_content(content, title=title, author=kw.pop("author", "Au"),
                                                      category=kw.pop("category", "Business"), **kw)

    def test_parse_link_line_with_raw_parentheses_and_brackets(self):
        self.assertEqual(
            book_format.parse_index_link_line("- [A(B)](books/A(B).md) (Author) - Cat"),
            ("A(B)", "books/A(B).md", " (Author) - Cat"),
        )
        self.assertEqual(
            book_format.parse_index_link_line("- [[A]](books/[A].md) (Au) - Technical"),
            ("[A]", "books/[A].md", " (Au) - Technical"),
        )
        self.assertIsNone(book_format.parse_index_link_line("- [[Wiki Only]] (Au) - Business"))
        self.assertIsNone(book_format.parse_index_link_line("- [broken](books/x.md"))

    def test_legacy_raw_paren_entry_is_replaced_not_duplicated(self):
        legacy = "# Books Index\n- [A(B)](books/A(B).md) (Taro) - Business\n"
        out = self._upsert(legacy, "A(B)", core_thesis="c")
        self.assertEqual(out.count("[A(B)]"), 1)
        self.assertIn("[A(B)](books/A%28B%29.md) — Au\n  - **核心**: c", out)

    def test_legacy_bracket_title_entry_is_replaced_not_duplicated(self):
        legacy = "# Books Index\n- [[A]](books/[A].md) (Au) - Technical\n"
        out = self._upsert(legacy, "[A]", category="Technical")
        self.assertEqual(out.count("](books/"), 1)
        self.assertIn("- [\\[A\\]](books/%5BA%5D.md) — Au", out)

    def test_key_is_unquoted_path_for_spaces_and_percent(self):
        out = self._upsert("", "My Book (2nd)")
        out = self._upsert(out, "My Book (2nd)", core_thesis="x")
        self.assertEqual(out.count("](books/"), 1)
        # Pre-existing raw-space link of the same file is the same key.
        legacy = "- [My Book](books/My Book.md) (Au) - Business\n"
        out2 = self._upsert(legacy, "My Book")
        self.assertEqual(out2.count("](books/"), 1)
        # A literal "%20" in the file name is a different file from a space.
        out3 = self._upsert(self._upsert("", "100%20 Off"), "100  Off")
        self.assertIn("(books/100%2520%20Off.md)", out3)
        out3b = self._upsert(out3, "100%20 Off")
        self.assertEqual(out3b.count("](books/"), 2)

    def test_unrecognized_lines_are_preserved(self):
        content = (
            "# Books Index\n\nmy preamble note\n\n"
            "## Business & Management\n\n"
            "- [Book A](books/Book%20A.md) — Au\n"
            "  - **核心**: old\n"
            "  - 自分用メモ: 再読したい\n"
            "手書きメモ（カテゴリ内）\n"
            "- [[Old Wiki]] (X) - Business\n"
            "\n## Reading Queue\n- 次に読む本\n"
        )
        out = self._upsert(content, "Book A", category="Humanities", core_thesis="new")
        self.assertIn("my preamble note", out)
        self.assertIn("手書きメモ（カテゴリ内）", out)
        self.assertIn("- [[Old Wiki]] (X) - Business", out)
        self.assertIn("## Reading Queue\n- 次に読む本", out)
        self.assertIn("  - **核心**: new\n  - 自分用メモ: 再読したい", out)
        self.assertNotIn("old", out)
        # Notes stay under their original category even though the entry moved.
        self.assertGreater(out.index("手書きメモ"), out.index("## Business & Management"))
        self.assertLess(out.index("手書きメモ"), out.index("## Humanities & Society"))


class FakePreconditionFailed(Exception):
    code = 412


class GenerationGcs:
    """In-memory GCS with object generations and if_generation_match semantics."""

    def __init__(self):
        self.objects = {}
        self.conflicts_to_inject = 0
        self.writes = 0

    def read_obsidian_file_with_generation(self, path):
        return self.objects.get(path, ("", 0))

    def write_to_obsidian_vault(self, path, content, if_generation_match=None):
        current_gen = self.objects.get(path, ("", 0))[1]
        if self.conflicts_to_inject:
            self.conflicts_to_inject -= 1
            # Simulate another finalizer winning the race.
            other = book_format.upsert_books_index_content(
                self.objects.get(path, ("", 0))[0], "Concurrent Book", "Other", "Technical")
            self.objects[path] = (other, current_gen + 1)
            raise FakePreconditionFailed("412")
        if if_generation_match is not None and if_generation_match != current_gen:
            raise FakePreconditionFailed("412")
        self.writes += 1
        self.objects[path] = (content, current_gen + 1)
        return f"gs://vault/{path}"


class TestBooksIndexConcurrency(unittest.TestCase):
    def test_conflict_rereads_and_keeps_both_books(self):
        gcs = GenerationGcs()
        gcs.conflicts_to_inject = 2
        with patch.object(index_service_module.time, "sleep"):
            IndexService(gcs, MagicMock()).update_books_index("My Book", "Au", "Business", core_thesis="c")
        content = gcs.objects["90_Library/00_Books_Index.md"][0]
        self.assertIn("[My Book]", content)
        self.assertIn("[Concurrent Book]", content)
        self.assertEqual(gcs.writes, 1)

    def test_conflict_gives_up_after_five_attempts(self):
        gcs = GenerationGcs()
        gcs.conflicts_to_inject = 10
        with patch.object(index_service_module.time, "sleep"), self.assertRaises(FakePreconditionFailed):
            IndexService(gcs, MagicMock()).update_books_index("My Book", "Au", "Business")
        self.assertEqual(gcs.conflicts_to_inject, 5)

    def test_first_write_uses_generation_zero(self):
        gcs = MagicMock()
        gcs.read_obsidian_file_with_generation.return_value = ("", 0)
        IndexService(gcs, MagicMock()).update_books_index("B", "Au", "Business")
        self.assertEqual(gcs.write_to_obsidian_vault.call_args.kwargs["if_generation_match"], 0)

    def test_non_conflict_errors_are_not_retried(self):
        gcs = MagicMock()
        gcs.read_obsidian_file_with_generation.return_value = ("", 7)
        gcs.write_to_obsidian_vault.side_effect = RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            IndexService(gcs, MagicMock()).update_books_index("B", "Au", "Business")
        self.assertEqual(gcs.write_to_obsidian_vault.call_count, 1)


class TestTocPageRanges(unittest.TestCase):
    def test_back_matter_bounds_last_chapter_and_is_excluded(self):
        entries = [
            {"number": "", "title": "はじめに", "content_start_page": 3, "section_type": "front_matter"},
            {"number": "第1章", "title": "a", "content_start_page": 10, "section_type": "chapter"},
            {"number": "第2章", "title": "b", "content_start_page": 40, "section_type": "chapter"},
            {"number": "", "title": "あとがき", "content_start_page": 80, "section_type": "back_matter"},
            {"number": "", "title": "索引", "content_start_page": 90, "section_type": "back_matter"},
        ]
        chapters, info = resolve_toc_page_ranges(entries, 100)
        self.assertEqual([(c["title"], c["content_start_page"], c["content_end_page"]) for c in chapters],
                         [("a", 10, 39), ("b", 40, 79)])
        self.assertEqual([e["title"] for e in info["excluded"]], ["はじめに", "あとがき", "索引"])

    def test_title_heuristic_when_section_type_missing(self):
        entries = [
            {"number": "", "title": "まえがき", "content_start_page": 5},
            {"number": "序章", "title": "問いの所在", "content_start_page": 9},
            {"number": "第1章", "title": "x", "content_start_page": 20},
            {"number": "", "title": "参考文献", "content_start_page": 70},
        ]
        chapters, _ = resolve_toc_page_ranges(entries, 80)
        self.assertEqual([c["title"] for c in chapters], ["問いの所在", "x"])
        self.assertEqual(chapters[-1]["content_end_page"], 69)

    def test_same_start_page_never_inverts_and_bad_pages_dropped(self):
        entries = [
            {"number": "第1章", "title": "a", "content_start_page": 10},
            {"number": "第2章", "title": "b", "content_start_page": 10},
            {"number": "第3章", "title": "c", "content_start_page": "30"},
            {"number": "第4章", "title": "d", "content_start_page": 999},
            {"number": "第5章", "title": "e", "content_start_page": None},
            "garbage",
        ]
        chapters, info = resolve_toc_page_ranges(entries, 50)
        self.assertEqual([(c["title"], c["content_start_page"], c["content_end_page"]) for c in chapters],
                         [("a", 10, 29), ("b", 10, 29), ("c", 30, 50)])
        self.assertEqual(info["dropped_invalid"], 3)
        for c in chapters:
            self.assertLessEqual(c["content_start_page"], c["content_end_page"])

    def test_flags_unusually_long_last_chapter_without_back_matter(self):
        entries = [{"number": f"第{i}章", "title": str(i), "content_start_page": 10 + 10 * i} for i in range(4)]
        _, info = resolve_toc_page_ranges(entries, 300)
        self.assertTrue(info["last_chapter_runs_to_end"])
        _, info2 = resolve_toc_page_ranges(entries + [{"title": "索引", "content_start_page": 60}], 300)
        self.assertFalse(info2["last_chapter_runs_to_end"])


class TestFinalizerSummaryRetry(unittest.TestCase):
    GOOD = {
        "title": "T", "author": "A", "category": "Business", "coreThesis": "c", "whenToUse": "w",
        "executiveSummary": {"coreThesis": "c", "decisionRules": ["r"], "boundaries": ["b"], "whenToUse": "w"},
        "uniqueConcepts": [],
    }

    def test_retries_until_required_fields_present(self):
        gemini = MagicMock()
        incomplete = dict(self.GOOD, executiveSummary={"coreThesis": "c", "decisionRules": ["r"]})
        incomplete.pop("whenToUse")
        gemini.generate_content.side_effect = [[1, 2], incomplete, self.GOOD]
        result = finalizer._generate_book_summary(gemini, "T", "Business", [{"title": "c", "summary": "s"}])
        self.assertEqual(gemini.generate_content.call_count, 3)
        self.assertEqual(result["executiveSummary"]["boundaries"], ["b"])

    def test_raises_after_max_attempts(self):
        gemini = MagicMock()
        gemini.generate_content.return_value = {"title": "T"}
        with self.assertRaises(finalizer.BookSummaryError):
            finalizer._generate_book_summary(gemini, "T", "Business", [])
        self.assertEqual(gemini.generate_content.call_count, finalizer.BOOK_SUMMARY_ATTEMPTS)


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
                }
            ),
        }

        fake_gcs = MagicMock()
        fake_gcs.bucket.blob.side_effect = lambda path: FakeBlob(
            path, exists_val=path in blobs, text_val=blobs.get(path, "")
        )
        fake_gcs.read_obsidian_file.side_effect = lambda path: written_files.get(path, "")
        fake_gcs.read_obsidian_file_with_generation.side_effect = lambda path: (
            written_files.get(path, ""), 0
        )

        def fake_write(path, content, if_generation_match=None):
            written_files[path] = content
            return f"gs://obsidian/{path}"

        fake_gcs.write_to_obsidian_vault.side_effect = fake_write

        fake_gemini = MagicMock()
        fake_gemini.generate_content.return_value = {
            "title": "Test Book",
            "author": "Author A",
            "category": "Business",
            "coreThesis": "核心の一文。",
            "whenToUse": "迷ったとき",
            "executiveSummary": {
                "coreThesis": "中心結論。",
                "decisionRules": ["r1", "r2", "r3"],
                "boundaries": ["b1"],
                "whenToUse": "場面。",
            },
            "uniqueConcepts": [{"name": "造語X", "definition": "定義。", "aiPromptHint": "指示。"}],
        }

        fake_tracker = MagicMock()

        with patch.object(finalizer, "GcsService", return_value=fake_gcs), patch.object(
            finalizer, "GeminiService", return_value=fake_gemini
        ), patch.object(finalizer, "JobLogger", return_value=MagicMock()), patch.object(
            finalizer, "JobTracker", return_value=fake_tracker
        ), patch.object(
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
        book_md = written_files["90_Library/books/Test Book.md"]
        self.assertNotIn("[[", book_md)
        self.assertIn('category: "Business & Management"', book_md)
        self.assertIn("### 造語X", book_md)
        index_md = written_files["90_Library/00_Books_Index.md"]
        self.assertIn(
            "## Business & Management\n\n- [Test Book](books/Test%20Book.md) — Author A\n"
            "  - **核心**: 核心の一文。\n  - **参照場面**: 迷ったとき",
            index_md,
        )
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
