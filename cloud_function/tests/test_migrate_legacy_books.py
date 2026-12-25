"""Unit tests for scripts/migrate_legacy_books.py (no network, temp dirs only)."""
import contextlib
import fcntl
import hashlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "migrate_legacy_books.py"
spec = importlib.util.spec_from_file_location("migrate_legacy_books", SCRIPT)
mig = importlib.util.module_from_spec(spec)
sys.modules["migrate_legacy_books"] = mig
spec.loader.exec_module(mig)

FLOW_STYLE_BOOK = """---
title: "心理的安全性 最強の教科書"
author: "ピョートル・フェリクス・グジバチ"
category: ["Business", "Business"]
processed_date: 2025-12-18
concepts: ["心理的安全性", "対話"]
source_url: "https://drive.google.com/file/d/abc/view"
---

# 心理的安全性 最強の教科書

## Metadata
- **Author**: ピョートル・フェリクス・グジバチ
- **Source**: [Original PDF](https://drive.google.com/file/d/abc/view)
- **Topics**: [[心理的安全性]] [[対話]]

## Summary
旧サマリー。

## Chapter Summaries

### 第1章 心理的安全性の重要性
Googleの「プロジェクト・アリストテレス」で5つの要素が特定された。[[Niceな職場 vs Kindな職場|Nice/Kind]] の対比。



詳細は[[構造の明確化]]を参照。

**Key Concepts**: [[心理的安全性]] [[プロジェクト・アリストテレス]]

### 第2章 心理的安全性を高める
- 構造の明確化: 役割とゴールを明確にする。

**Key Concepts**: [[構造の明確化]]
"""

BLOCK_STYLE_BOOK = """---
title: 関根嘉香 品質管理の統計学
author: 関根嘉香
category:
  - Technical
processed_date: 2025-12-20
concepts:
  - 品質管理
  - 統計学
source_url: "https://drive.google.com/file/d/xyz/view"
---

# 関根嘉香 品質管理の統計学

## Metadata
- **Author**: 関根嘉香

## Summary
x

## Chapter Summaries

### Full Text
管理図の3σ限界は0.27%の誤警報率に対応する。

**Key Concepts**: [[管理図]]
"""

LLM_RESULT = {
    "title": "心理的安全性 最強の教科書",
    "author": "LLM Author",
    "category": "Business",
    "coreThesis": "心理的安全性は構造の明確化と対話で高まる。",
    "whenToUse": "チームで本音の議論が出ないとき",
    "executiveSummary": {
        "coreThesis": "中心結論である。",
        "decisionRules": ["r1", "r2", "r3"],
        "boundaries": ["b1"],
        "whenToUse": "場面である。",
    },
    "uniqueConcepts": [
        {"name": "Niceな職場 vs Kindな職場", "definition": "定義。", "aiPromptHint": "指示。"},
        {"name": "対話", "definition": "一般語", "aiPromptHint": "x"},
    ],
}


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class MigrationTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.source = root / "src"
        self.library = root / "90_Library"
        self.state = root / "state" / "book_migration_state.json"
        self.source.mkdir()
        (self.source / "00_Books_Index.md").write_text("# Books Index\n- [[x]]\n", encoding="utf-8")
        (self.source / "心理的安全性 最強の教科書.md").write_text(FLOW_STYLE_BOOK, encoding="utf-8")
        (self.source / "品質管理の統計学.md").write_text(BLOCK_STYLE_BOOK, encoding="utf-8")
        self.env = root / ".env"
        self.env.write_text("GEMINI_API_KEY=test-secret-key\nOTHER=1\n", encoding="utf-8")
        self.source_hashes = {p.name: sha(p) for p in self.source.iterdir()}

    def tearDown(self):
        self._tmp.cleanup()

    def run_main(self, *extra, caller=None):
        argv = [
            "--source-dir", str(self.source),
            "--library-dir", str(self.library),
            "--state-path", str(self.state),
            "--env-path", str(self.env),
            "--sleep-seconds", "0",
            *extra,
        ]
        calls = []

        def default_caller(prompt, api_key, model):
            calls.append((prompt, api_key, model))
            result = json.loads(json.dumps(LLM_RESULT))
            if "品質管理" in prompt.split("【章要約群】")[0]:
                result.update({"title": "品質管理の統計学", "category": "Technical", "uniqueConcepts": []})
            return result

        buf = io.StringIO()
        with patch.object(mig, "call_gemini_json", side_effect=caller or default_caller), \
                contextlib.redirect_stdout(buf):
            code = mig.main(argv)
        return code, buf.getvalue(), calls

    def assert_source_untouched(self):
        self.assertEqual({p.name: sha(p) for p in self.source.iterdir()}, self.source_hashes)


class TestParsingAndCleansing(MigrationTestBase):
    def test_flow_style_front_matter_and_chapters(self):
        parsed = mig.parse_legacy_book(self.source / "心理的安全性 最強の教科書.md")
        self.assertEqual(parsed["title"], "心理的安全性 最強の教科書")
        self.assertEqual(parsed["author"], "ピョートル・フェリクス・グジバチ")
        self.assertEqual(parsed["processed_date"], "2025-12-18")
        self.assertEqual(parsed["source_url"], "https://drive.google.com/file/d/abc/view")
        self.assertEqual(parsed["legacy_category"], ["Business", "Business"])
        self.assertEqual([c["title"] for c in parsed["chapters"]], ["第1章 心理的安全性の重要性", "第2章 心理的安全性を高める"])
        ch1 = parsed["chapters"][0]["summary"]
        self.assertNotIn("Key Concepts", ch1)
        self.assertNotIn("[[", ch1)
        self.assertIn("Nice/Kind の対比", ch1)
        self.assertIn("詳細は構造の明確化を参照。", ch1)
        self.assertIn("5つの要素", ch1)  # facts kept verbatim
        self.assertNotIn("\n\n\n", ch1)
        self.assertEqual(parsed["stats"], {"key_concepts_lines": 2, "wiki_links": 2})

    def test_block_style_front_matter(self):
        parsed = mig.parse_legacy_book(self.source / "品質管理の統計学.md")
        self.assertEqual(parsed["title"], "関根嘉香 品質管理の統計学")
        self.assertEqual(parsed["legacy_category"], ["Technical"])
        self.assertEqual(parsed["chapters"][0]["summary"], "管理図の3σ限界は0.27%の誤警報率に対応する。")

    def test_missing_chapter_section_raises(self):
        bad = self.source / "bad.md"
        bad.write_text("---\ntitle: x\n---\n## Summary\nx\n", encoding="utf-8")
        with self.assertRaises(mig.LegacyParseError):
            mig.parse_legacy_book(bad)

    def test_resolve_title_only_strips_author_prefix_or_pdf(self):
        r = mig.resolve_title
        self.assertEqual(r("関根嘉香 品質管理の統計学", "品質管理の統計学", "関根嘉香"), "品質管理の統計学")
        self.assertEqual(r("関根嘉香_品質管理の統計学.pdf", "品質管理の統計学", "関根嘉香"), "品質管理の統計学")
        self.assertEqual(r("Book.pdf", "Book", ""), "Book")
        # Substrings that drop a subtitle / later part are rejected.
        self.assertEqual(r("insight いまの自分を正しく知り", "insight", "ターシャ・ユーリック"), "insight いまの自分を正しく知り")
        self.assertEqual(r("反脆弱性 上", "反脆弱性", "ナシーム・ニコラス・タレブ"), "反脆弱性 上")
        self.assertEqual(r("関根嘉香 品質管理の統計学", "品質管理", "関根嘉香"), "関根嘉香 品質管理の統計学")
        # Author prefix only counts when it matches the actual author.
        self.assertEqual(r("関根嘉香 品質管理の統計学", "品質管理の統計学", "別人"), "関根嘉香 品質管理の統計学")
        self.assertEqual(r("反脆弱性 上", "Antifragile", ""), "反脆弱性 上")
        self.assertEqual(r("", "LLM Title", ""), "LLM Title")
        self.assertEqual(r("A", "", ""), "A")

    def test_unexpected_h2_after_chapters_is_an_error(self):
        bad = self.source / "extra_h2.md"
        bad.write_text(FLOW_STYLE_BOOK + "\n## Notes\n### 第3章 消えるはずの章\n本文\n", encoding="utf-8")
        with self.assertRaises(mig.LegacyParseError) as ctx:
            mig.parse_legacy_book(bad)
        self.assertIn("unexpected H2", str(ctx.exception))

    def test_text_before_first_chapter_is_an_error(self):
        bad = self.source / "lead.md"
        bad.write_text(FLOW_STYLE_BOOK.replace("## Chapter Summaries\n", "## Chapter Summaries\n導入文がここにある。\n"),
                       encoding="utf-8")
        with self.assertRaises(mig.LegacyParseError):
            mig.parse_legacy_book(bad)

    def test_empty_chapter_body_is_an_error(self):
        bad = self.source / "empty.md"
        bad.write_text(FLOW_STYLE_BOOK.replace("- 構造の明確化: 役割とゴールを明確にする。\n", ""), encoding="utf-8")
        with self.assertRaises(mig.LegacyParseError):
            mig.parse_legacy_book(bad)

    def test_verify_cleansing_detects_lost_or_altered_text(self):
        section = "\n### C1\n本文1\n**Key Concepts**: [[x]]\n\n### C2\n本文2 [[A|B]]\n"
        good = [{"title": "C1", "summary": "本文1"}, {"title": "C2", "summary": "本文2 B"}]
        mig.verify_cleansing(section, good)
        with self.assertRaises(mig.VerificationError):
            mig.verify_cleansing(section, [{"title": "C1", "summary": "本文1"}])
        with self.assertRaises(mig.VerificationError):
            mig.verify_cleansing(section, [{"title": "C1", "summary": "本文1"}, {"title": "C2", "summary": "本文2"}])

    def test_verify_rendered_chapters_detects_differences(self):
        chapters = [{"title": "C1", "summary": "短い。"}]
        md = "## Chapter Summaries\n\n### C1\n短い。\n\n## Unique Concepts\n\n### X\n- d\n"
        mig.verify_rendered_chapters(md, chapters)
        with self.assertRaises(mig.VerificationError):
            mig.verify_rendered_chapters(md.replace("短い。", "(Summary generation failed)"), chapters)
        with self.assertRaises(mig.VerificationError):
            mig.verify_rendered_chapters(md, chapters + [{"title": "C2", "summary": "x"}])

    def test_load_api_key_from_env_file(self):
        with patch.dict(mig.os.environ, {}, clear=True):
            self.assertEqual(mig.load_api_key(self.env), "test-secret-key")


class TestMainFlow(MigrationTestBase):
    def test_dry_run_writes_nothing(self):
        code, out, calls = self.run_main("--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(calls, [])
        self.assertIn("Parsed+verified 2/2 books (errors: 0)", out)
        self.assertIn("Key Concepts lines removed 3", out)
        self.assertFalse(self.library.exists())
        self.assertFalse(self.state.exists())
        self.assert_source_untouched()

    def test_single_book_migration_outputs(self):
        code, out, calls = self.run_main("--book", "心理的安全性 最強の教科書.md")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(calls), 1)
        prompt, api_key, model = calls[0]
        self.assertEqual(model, "gemini-3-flash-preview")
        self.assertNotIn("Key Concepts", prompt)
        self.assertNotIn("test-secret-key", out)

        book = (self.library / "books" / "心理的安全性 最強の教科書.md").read_text(encoding="utf-8")
        self.assertIn('author: "ピョートル・フェリクス・グジバチ"', book)  # legacy author wins
        self.assertIn('category: "Business & Management"', book)
        self.assertIn("processed_date: 2025-12-18", book)
        self.assertIn('source_url: "https://drive.google.com/file/d/abc/view"', book)
        self.assertIn("- **中心命題**: 中心結論である。", book)
        self.assertIn("### Niceな職場 vs Kindな職場", book)
        self.assertNotIn("### 対話", book)
        self.assertNotIn("Key Concepts", book)
        self.assertNotIn("[[", book)
        self.assertIn("Googleの「プロジェクト・アリストテレス」で5つの要素が特定された。", book)

        index = (self.library / "00_Books_Index.md").read_text(encoding="utf-8")
        self.assertIn(
            "- [心理的安全性 最強の教科書](books/心理的安全性%20最強の教科書.md) — ピョートル・フェリクス・グジバチ\n"
            "  - **核心**: 心理的安全性は構造の明確化と対話で高まる。\n"
            "  - **参照場面**: チームで本音の議論が出ないとき",
            index,
        )

        state = json.loads(self.state.read_text(encoding="utf-8"))
        entry = state["books"]["心理的安全性 最強の教科書.md"]
        self.assertEqual(entry["status"], "done")
        self.assertEqual(entry["attempts"], 1)
        self.assertTrue(entry["output_path"].endswith("books/心理的安全性 最強の教科書.md"))
        self.assertEqual(state["total"], 2)
        self.assert_source_untouched()

        # Re-running the same book without --force is a no-op.
        code, out, calls = self.run_main("--book", "心理的安全性")
        self.assertEqual(calls, [])
        self.assertIn("Already migrated", out)

    def test_batch_then_all_done_noop_and_idempotent_index(self):
        code, out, calls = self.run_main("--batch-size", "1")
        self.assertEqual(len(calls), 1)
        code, out, calls = self.run_main("--batch-size", "15")
        self.assertEqual(len(calls), 1)
        self.assertIn("Run finished: 2/2 migrated", out)

        index = (self.library / "00_Books_Index.md").read_text(encoding="utf-8")
        self.assertIn("## Tech & Data", index)
        self.assertIn("[品質管理の統計学](books/品質管理の統計学.md) — 関根嘉香", index)
        self.assertEqual(index.count("](books/"), 2)
        book2 = (self.library / "books" / "品質管理の統計学.md").read_text(encoding="utf-8")
        self.assertIn('title: "品質管理の統計学"', book2)  # author prefix stripped by LLM title
        self.assertNotIn("## Unique Concepts", book2)

        code, out, calls = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(calls, [])
        self.assertIn("All books already migrated (2/2). Exiting.", out)

        # --force re-run must not duplicate index entries.
        self.run_main("--book", "心理的安全性", "--force")
        index_after = (self.library / "00_Books_Index.md").read_text(encoding="utf-8")
        self.assertEqual(index_after.count("](books/"), 2)
        self.assert_source_untouched()

    def test_failure_is_recorded_and_retried_until_max_attempts(self):
        def failing(prompt, api_key, model):
            raise mig.GeminiError("HTTP 500: boom")

        for attempt in range(1, mig.MAX_ATTEMPTS + 1):
            code, out, _ = self.run_main("--book", "品質管理", caller=failing)
            self.assertEqual(code, 1)
        state = json.loads(self.state.read_text(encoding="utf-8"))
        entry = state["books"]["品質管理の統計学.md"]
        self.assertEqual(entry["status"], "failed")
        self.assertEqual(entry["attempts"], mig.MAX_ATTEMPTS)
        self.assertIn("boom", entry["error"])
        self.assertFalse((self.library / "books" / "品質管理の統計学.md").exists())

        code, out, _ = self.run_main("--status")
        self.assertIn("failed(max attempts) 1", out)
        # Batch run skips the exhausted book but processes the pending one.
        code, out, calls = self.run_main()
        self.assertEqual(len(calls), 1)
        code, out, calls = self.run_main()
        self.assertEqual(calls, [])
        self.assertIn("WARNING: No migratable books left", out)
        self.assertIn("NOT a complete migration", out)
        self.assertNotIn("All books already migrated", out)

    def test_existing_foreign_output_is_not_overwritten_without_force(self):
        target = self.library / "books" / "心理的安全性 最強の教科書.md"
        target.parent.mkdir(parents=True)
        target.write_text("user file", encoding="utf-8")
        code, out, calls = self.run_main("--book", "心理的安全性")
        self.assertEqual(calls, [])
        self.assertEqual(target.read_text(encoding="utf-8"), "user file")
        self.assertIn("use --force", out)

    def test_ambiguous_book_query(self):
        (self.source / "心理的安全性 入門.md").write_text(FLOW_STYLE_BOOK, encoding="utf-8")
        with self.assertRaises(SystemExit):
            self.run_main("--book", "心理的安全性", "--dry-run")


class CrashAfterCheckpoint(BaseException):
    """Simulates a hard kill (not caught by `except Exception`)."""


class TestRobustness(MigrationTestBase):
    def add_books(self, n):
        for i in range(n):
            (self.source / f"zz追加{i}.md").write_text(
                FLOW_STYLE_BOOK.replace("心理的安全性 最強の教科書", f"追加本{i}"), encoding="utf-8")

    def test_crash_after_checkpoint_resumes_and_overwrites_own_partial_output(self):
        original = mig.atomic_write_text

        def crashing_write(path, content):
            if Path(path).parent.name != "books":
                return original(path, content)  # state file etc.
            original(path, content[:50])  # partial book file on disk
            raise CrashAfterCheckpoint()

        with patch.object(mig, "atomic_write_text", side_effect=crashing_write):
            with self.assertRaises(CrashAfterCheckpoint):
                self.run_main("--book", "心理的安全性")
        state = json.loads(self.state.read_text(encoding="utf-8"))
        entry = state["books"]["心理的安全性 最強の教科書.md"]
        self.assertEqual(entry["status"], "in_progress")
        self.assertTrue(entry["output_path"].endswith("心理的安全性 最強の教科書.md"))
        self.assertEqual(len(entry["source_sha256"]), 64)
        self.assertTrue(Path(entry["output_path"]).exists())  # partial file

        code, out, _ = self.run_main("--status")
        self.assertIn("in_progress(resume) 1", out)
        code, out, calls = self.run_main("--batch-size", "1")  # resume is picked first
        self.assertEqual(code, 0, out)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("use --force", out)
        book = Path(entry["output_path"]).read_text(encoding="utf-8")
        self.assertIn("## Unique Concepts", book)
        index = (self.library / "00_Books_Index.md").read_text(encoding="utf-8")
        self.assertEqual(index.count("](books/"), 1)
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(state["books"]["心理的安全性 最強の教科書.md"]["status"], "done")

    def test_done_with_missing_output_is_reprocessed(self):
        self.run_main("--book", "心理的安全性")
        out_file = self.library / "books" / "心理的安全性 最強の教科書.md"
        out_file.unlink()
        code, out, _ = self.run_main("--status")
        self.assertIn("done 0", out)
        self.assertIn("done-but-output-missing 1", out)
        code, out, calls = self.run_main("--book", "心理的安全性")  # not "Already migrated"
        self.assertEqual(len(calls), 1)
        self.assertTrue(out_file.exists())

    def test_state_backup_and_corruption_error(self):
        self.run_main("--batch-size", "1")
        self.run_main("--batch-size", "1")
        backup = self.state.with_name(self.state.name + ".bak")
        self.assertTrue(backup.exists())
        json.loads(backup.read_text(encoding="utf-8"))  # previous generation is valid JSON
        self.state.write_text("{broken", encoding="utf-8")
        code, out, calls = self.run_main()
        self.assertEqual(code, mig.EXIT_STATE_ERROR)
        self.assertEqual(calls, [])
        self.assertIn("State file is corrupted", out)
        self.assertIn(".bak", out)
        self.assertEqual(self.state.read_text(encoding="utf-8"), "{broken")  # not auto-overwritten

    def test_auth_error_aborts_immediately_without_consuming_attempts(self):
        self.add_books(3)

        def unauthorized(prompt, api_key, model):
            raise mig.GeminiError("HTTP 403: PERMISSION_DENIED", status=403, fatal=True)

        code, out, _ = self.run_main(caller=unauthorized)
        self.assertEqual(code, mig.EXIT_ABORTED)
        self.assertIn("ABORT: authentication/permission error", out)
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(len(state["books"]), 1)  # remaining books untouched
        only = next(iter(state["books"].values()))
        self.assertEqual(only["attempts"], 0)
        self.assertEqual(only["status"], "failed")

    def test_three_consecutive_api_failures_abort_batch(self):
        self.add_books(3)  # 5 books total

        def server_error(prompt, api_key, model):
            raise mig.GeminiError("HTTP 503: unavailable", status=503)

        code, out, _ = self.run_main(caller=server_error)
        self.assertEqual(code, mig.EXIT_ABORTED)
        self.assertIn("3 consecutive API failures", out)
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(len(state["books"]), 3)
        self.assertTrue(all(e["attempts"] == 1 for e in state["books"].values()))

    def test_book_specific_failures_do_not_trigger_api_abort(self):
        self.add_books(3)

        def incomplete(prompt, api_key, model):
            return {"title": "x", "coreThesis": "c"}  # missing required fields

        code, out, calls = self.run_main(caller=incomplete)
        self.assertNotIn("ABORT", out)
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(len(state["books"]), 5)
        for entry in state["books"].values():
            self.assertEqual(entry["status"], "failed")
            self.assertIn("RequiredFieldsError", entry["error"])
        self.assertFalse((self.library / "books").exists())

    def test_required_fields_retry_then_success(self):
        responses = [
            [1, 2, 3],  # non-dict
            {"title": "x", "coreThesis": "c", "executiveSummary": {"decisionRules": ["r"]}},
            json.loads(json.dumps(LLM_RESULT)),
        ]
        seen = []

        def flaky(prompt, api_key, model):
            seen.append(1)
            return responses[len(seen) - 1]

        code, out, _ = self.run_main("--book", "心理的安全性", caller=flaky)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(seen), 3)
        self.assertIn("missing", out)

    def test_lock_held_by_another_run(self):
        self.state.parent.mkdir(parents=True, exist_ok=True)
        with open(self.state.with_suffix(".lock"), "w") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
            code, out, calls = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(calls, [])
        self.assertIn("holds the lock", out)
        self.assertFalse(self.state.exists())

    def test_state_is_read_after_lock(self):
        order = []
        real_flock, real_load = mig.fcntl.flock, mig.load_state

        def flock(fd, op):
            if op & fcntl.LOCK_EX:
                order.append("lock")
            return real_flock(fd, op)

        def load(path):
            order.append("load")
            return real_load(path)

        with patch.object(mig.fcntl, "flock", side_effect=flock), patch.object(mig, "load_state", side_effect=load):
            self.run_main("--batch-size", "1")
        self.assertEqual(order[0], "lock")
        self.assertIn("load", order)

    def test_short_chapter_kept_verbatim_in_output(self):
        (self.source / "short.md").write_text(
            BLOCK_STYLE_BOOK.replace("管理図の3σ限界は0.27%の誤警報率に対応する。", "略。"), encoding="utf-8")
        code, out, _ = self.run_main("--book", "short.md")
        self.assertEqual(code, 0, out)
        book = (self.library / "books" / "short.md").read_text(encoding="utf-8")
        self.assertIn("### Full Text\n略。", book)
        self.assertNotIn("Summary generation failed", book)


class FakeResponse:
    def __init__(self, payload):
        self._data = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestGeminiRest(unittest.TestCase):
    def test_success_parses_json_and_uses_header_auth(self):
        seen = {}

        def opener(request, timeout):
            seen["url"] = request.full_url
            seen["headers"] = {k.lower(): v for k, v in request.header_items()}
            seen["body"] = json.loads(request.data.decode("utf-8"))
            return FakeResponse({"candidates": [{"content": {"parts": [
                {"text": "thinking...", "thought": True},
                {"text": "```json\n{\"a\": 1}\n```"},
            ]}}]})

        result = mig.call_gemini_json("p", "SECRET", "gemini-3-flash-preview", opener=opener, sleeper=lambda s: None)
        self.assertEqual(result, {"a": 1})
        self.assertNotIn("SECRET", seen["url"])
        self.assertIn("gemini-3-flash-preview:generateContent", seen["url"])
        self.assertEqual(seen["headers"]["x-goog-api-key"], "SECRET")
        self.assertEqual(seen["body"]["generationConfig"]["responseMimeType"], "application/json")

    def test_retries_on_429_then_succeeds(self):
        attempts = {"n": 0}
        sleeps = []

        def opener(request, timeout):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise urllib.error.HTTPError(request.full_url, 429, "quota", {}, io.BytesIO(b"quota"))
            return FakeResponse({"candidates": [{"content": {"parts": [{"text": "{\"ok\": true}"}]}}]})

        result = mig.call_gemini_json("p", "K", "m", opener=opener, sleeper=sleeps.append)
        self.assertEqual(result, {"ok": True})
        self.assertEqual(sleeps, [60])

    def test_non_retryable_error_raises_without_leaking_key(self):
        def opener(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 400, "bad", {}, io.BytesIO(b"bad key SECRET"))

        with self.assertRaises(mig.GeminiError) as ctx:
            mig.call_gemini_json("p", "SECRET", "m", opener=opener, sleeper=lambda s: None)
        self.assertNotIn("SECRET", str(ctx.exception))
        self.assertIn("HTTP 400", str(ctx.exception))
        self.assertFalse(ctx.exception.fatal)

    def test_auth_errors_are_fatal_and_not_retried(self):
        for code, body in ((401, b"unauthenticated"), (403, b"denied"), (400, b'{"reason": "API_KEY_INVALID"}')):
            calls = []

            def opener(request, timeout, _code=code, _body=body):
                calls.append(1)
                raise urllib.error.HTTPError(request.full_url, _code, "x", {}, io.BytesIO(_body))

            with self.subTest(code=code), self.assertRaises(mig.GeminiError) as ctx:
                mig.call_gemini_json("p", "K", "m", opener=opener, sleeper=lambda s: None)
            self.assertTrue(ctx.exception.fatal)
            self.assertEqual(ctx.exception.status, code)
            self.assertEqual(len(calls), 1)

    def test_invalid_json_exhausts_retries(self):
        sleeps = []

        def opener(request, timeout):
            return FakeResponse({"candidates": [{"content": {"parts": [{"text": "not json"}]}}]})

        with self.assertRaises(mig.GeminiError):
            mig.call_gemini_json("p", "K", "m", max_retries=3, opener=opener, sleeper=sleeps.append)
        self.assertEqual(len(sleeps), 2)


class TestLaunchdTemplate(unittest.TestCase):
    def test_plist_matches_spec(self):
        import plistlib

        with open(mig.LAUNCHD_TEMPLATE, "rb") as f:
            plist = plistlib.load(f)
        self.assertEqual(plist["Label"], "local.book-summary.nightly-migration")
        self.assertEqual(plist["ProgramArguments"][0], "/Users/takagishota/.local/bin/python3")
        self.assertIn(str(SCRIPT), plist["ProgramArguments"])
        self.assertEqual(plist["ProgramArguments"][-2:], ["--batch-size", "15"])
        self.assertEqual(plist["StartCalendarInterval"], {"Hour": 2, "Minute": 30})
        self.assertEqual(plist["StandardOutPath"], "/Users/takagishota/.agents/personal/logs/book-migration-nightly.log")
        self.assertFalse(plist.get("RunAtLoad", False))


if __name__ == "__main__":
    unittest.main()
