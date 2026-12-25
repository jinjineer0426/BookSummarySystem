#!/usr/bin/env python3
"""
Nightly, resumable migration of the legacy book summaries (旧 90 冊) into the
new 案B format under 90_Library/.

Design ("事実改変ゼロ"):
- Chapter summaries are NOT rewritten by an LLM. They are only cleansed
  deterministically (Key Concepts lines removed, [[wiki-links]] flattened,
  blank lines normalized).
- Gemini is called exactly once per book to produce the book-level JSON
  (category / coreThesis / whenToUse / executiveSummary / uniqueConcepts) with
  the very same prompt + sanitizer as cloud_function/tasks/finalizer.py.
- The source directory (99_Archive/...) is opened read-only and never modified.
- Progress is checkpointed after every book (state JSON + index, atomic writes),
  so an interrupted run resumes where it stopped.

Standard library only (urllib for the Gemini REST API) so it runs under launchd
with /Users/takagishota/.local/bin/python3 without any venv.
"""
import argparse
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "cloud_function"))

from services.book_format import (  # noqa: E402
    build_book_summary_prompt,
    clean_book_title,
    format_book_markdown,
    missing_summary_fields,
    normalize_book_category,
    sanitize_book_summary,
    upsert_books_index_content,
)

VAULT = Path("/Users/takagishota/Documents/Obsidian_Vault")
DEFAULT_SOURCE_DIR = VAULT / "99_Archive/2026-05_legacy/01_Reading"
DEFAULT_LIBRARY_DIR = VAULT / "90_Library"
DEFAULT_STATE_PATH = Path("/Users/takagishota/.agents/personal/state/book_migration_state.json")
DEFAULT_ENV_PATH = REPO_ROOT / ".env"
DEFAULT_MODEL = "gemini-3-flash-preview"
INDEX_FILENAME = "00_Books_Index.md"
BOOKS_SUBDIR = "books"
MAX_ATTEMPTS = 3              # per-book failures before the book is skipped
SUMMARY_ATTEMPTS = 3          # Gemini calls per book when required fields are missing
MAX_CONSECUTIVE_API_FAILURES = 3
EXIT_ABORTED = 3
EXIT_STATE_ERROR = 2

LAUNCHD_LABEL = "local.book-summary.nightly-migration"
LAUNCHD_TEMPLATE = REPO_ROOT / "scripts" / f"{LAUNCHD_LABEL}.plist"
LAUNCHD_TARGET = Path.home() / "Library/LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
LAUNCHD_LOG = Path("/Users/takagishota/.agents/personal/logs/book-migration-nightly.log")

GEMINI_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


def log(message: str) -> None:
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {message}", flush=True)


# ---------------------------------------------------------------------------
# Legacy Markdown parsing & deterministic cleansing
# ---------------------------------------------------------------------------

class LegacyParseError(ValueError):
    pass


def _parse_scalar(value: str) -> Any:
    value = value.strip()
    if not value:
        return ""
    if value.startswith("[") and value.endswith("]"):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            inner = value[1:-1]
            return [v.strip().strip('"').strip("'") for v in inner.split(",") if v.strip()]
    if value.startswith('"') and value.endswith('"'):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value[1:-1]
    if value.startswith("'") and value.endswith("'"):
        return value[1:-1].replace("''", "'")
    return value


def parse_frontmatter(text: str) -> Tuple[Dict[str, Any], str]:
    """Minimal YAML front matter parser (scalars, flow lists, block lists)."""
    if not text.startswith("---"):
        return {}, text
    lines = text.splitlines()
    end = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end = i
            break
    if end is None:
        raise LegacyParseError("front matter is not closed")
    data: Dict[str, Any] = {}
    current_key: Optional[str] = None
    for line in lines[1:end]:
        if not line.strip():
            continue
        block_item = re.match(r"^\s+-\s*(.*)$", line) or re.match(r"^-\s+(.*)$", line)
        if block_item and current_key is not None:
            if not isinstance(data.get(current_key), list):
                data[current_key] = []
            data[current_key].append(_parse_scalar(block_item.group(1)))
            continue
        kv = re.match(r"^([A-Za-z0-9_\-]+):\s*(.*)$", line)
        if kv:
            current_key = kv.group(1)
            data[current_key] = _parse_scalar(kv.group(2))
    body = "\n".join(lines[end + 1:])
    return data, body


KEY_CONCEPTS_RE = re.compile(r"^\s*\*\*Key Concepts\*\*\s*[:：].*$", re.MULTILINE)
WIKI_ALIAS_RE = re.compile(r"\[\[([^\[\]|]+)\|([^\[\]]+)\]\]")
WIKI_RE = re.compile(r"\[\[([^\[\]]+)\]\]")


def cleanse_chapter_text(text: str) -> Tuple[str, Dict[str, int]]:
    """Deterministic cleansing. Returns (text, stats)."""
    stats = {"key_concepts_lines": 0, "wiki_links": 0}
    text, n = KEY_CONCEPTS_RE.subn("", text)
    stats["key_concepts_lines"] += n
    text, n = WIKI_ALIAS_RE.subn(lambda m: m.group(2), text)
    stats["wiki_links"] += n
    text, n = WIKI_RE.subn(lambda m: m.group(1), text)
    stats["wiki_links"] += n
    text = "\n".join(line.rstrip() for line in text.splitlines())
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text, stats


class VerificationError(ValueError):
    """Chapter text was not preserved 1:1 by cleansing / rendering."""


def _chapter_section(body: str) -> str:
    """Text after `## Chapter Summaries`; any further `## ` heading is an error (not truncated)."""
    match = re.search(r"^## Chapter Summaries\s*$", body, re.MULTILINE)
    if not match:
        raise LegacyParseError("'## Chapter Summaries' section not found")
    section = body[match.end():]
    stray = re.search(r"^## .*$", section, re.MULTILINE)
    if stray:
        raise LegacyParseError(
            f"unexpected H2 heading after Chapter Summaries (would truncate chapters): {stray.group(0)!r}"
        )
    return section


def parse_legacy_book(path: Path) -> Dict[str, Any]:
    raw = path.read_text(encoding="utf-8")
    fm, body = parse_frontmatter(raw)
    section = _chapter_section(body)

    chapters: List[Dict[str, str]] = []
    stats = {"key_concepts_lines": 0, "wiki_links": 0}
    pieces = re.split(r"^### (.*)$", section, flags=re.MULTILINE)
    if pieces[0].strip():
        raise LegacyParseError(f"text before the first '### ' chapter would be lost: {pieces[0].strip()[:80]!r}")
    for i in range(1, len(pieces), 2):
        summary, s = cleanse_chapter_text(pieces[i + 1] if i + 1 < len(pieces) else "")
        for k in stats:
            stats[k] += s[k]
        title, t = cleanse_chapter_text(pieces[i].strip())
        stats["wiki_links"] += t["wiki_links"]
        chapters.append({"title": title, "summary": summary})
    if not chapters:
        raise LegacyParseError("no '### ' chapters under Chapter Summaries")
    empty = [c["title"] for c in chapters if not c["summary"].strip()]
    if empty:
        raise LegacyParseError(f"chapter(s) with empty body: {empty}")

    verify_cleansing(section, chapters)

    author_match = re.search(r"^- \*\*Author\*\*:\s*(.+)$", body, re.MULTILINE)
    source_match = re.search(r"^- \*\*Source\*\*:\s*\[[^\]]*\]\(([^)]*)\)", body, re.MULTILINE)
    title = str(fm.get("title") or path.stem).strip()
    author = str(fm.get("author") or (author_match.group(1).strip() if author_match else "")).strip()
    processed = str(fm.get("processed_date") or "").strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", processed):
        processed = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d")
    source_url = str(fm.get("source_url") or (source_match.group(1) if source_match else "")).strip()
    legacy_category = fm.get("category", "")

    return {
        "source_file": path.name,
        "title": title,
        "author": author,
        "processed_date": processed,
        "source_url": source_url,
        "legacy_category": legacy_category,
        "chapters": chapters,
        "stats": stats,
    }


# --- Independent re-implementation of the cleansing rules (used only for verification) ---

def _is_key_concepts_line(line: str) -> bool:
    stripped = line.lstrip()
    marker = "**Key Concepts**"
    return stripped.startswith(marker) and stripped[len(marker):].lstrip()[:1] in (":", "：")


def _flatten_wiki_manual(line: str) -> str:
    out: List[str] = []
    i = 0
    while i < len(line):
        if line.startswith("[[", i):
            j = line.find("]]", i + 2)
            inner = line[i + 2:j] if j != -1 else ""
            if j != -1 and inner and "[" not in inner and "]" not in inner:
                out.append(inner.split("|", 1)[1] if "|" in inner else inner)
                i = j + 2
                continue
        out.append(line[i])
        i += 1
    return "".join(out)


def verify_cleansing(section: str, chapters: List[Dict[str, str]]) -> None:
    """Asserts chapter count and every non-blank line survive cleansing 1:1.

    Expected lines are derived from the raw section by an independent, line-based
    implementation of the rules (drop Key Concepts lines, flatten wiki-links,
    rstrip). Any difference means text would be lost or altered.
    """
    expected: List[str] = []
    for line in section.splitlines():
        if _is_key_concepts_line(line):
            continue
        line = _flatten_wiki_manual(line).rstrip()
        if not line.strip():
            continue
        if line.startswith("### "):
            line = "### " + line[4:].strip()
        expected.append(line)
    actual: List[str] = []
    for chapter in chapters:
        actual.append(f"### {chapter['title']}")
        actual.extend(l for l in chapter["summary"].splitlines() if l.strip())
    raw_count = len(re.findall(r"^### ", section, re.MULTILINE))
    if raw_count != len(chapters):
        raise VerificationError(f"chapter count mismatch: source {raw_count} vs parsed {len(chapters)}")
    if expected != actual:
        for idx, (e, a) in enumerate(zip(expected, actual)):
            if e != a:
                raise VerificationError(f"line {idx} differs after cleansing: {e[:60]!r} != {a[:60]!r}")
        raise VerificationError(f"line count differs after cleansing: {len(expected)} vs {len(actual)}")


def verify_rendered_chapters(markdown: str, chapters: List[Dict[str, str]]) -> None:
    """Re-parses the rendered book Markdown and asserts chapters are byte-identical."""
    match = re.search(r"^## Chapter Summaries\s*$", markdown, re.MULTILINE)
    if not match:
        raise VerificationError("rendered Markdown has no Chapter Summaries section")
    section = markdown[match.end():]
    unique = re.search(r"^## Unique Concepts\s*$", section, re.MULTILINE)
    if unique:
        section = section[:unique.start()]
    pieces = re.split(r"^### (.*)$", section, flags=re.MULTILINE)
    rendered = [
        {"title": pieces[i].strip(), "summary": (pieces[i + 1] if i + 1 < len(pieces) else "").strip()}
        for i in range(1, len(pieces), 2)
    ]
    if len(rendered) != len(chapters):
        raise VerificationError(f"rendered chapter count {len(rendered)} != source {len(chapters)}")
    for src, out in zip(chapters, rendered):
        if src["title"] != out["title"] or src["summary"].strip() != out["summary"]:
            raise VerificationError(f"rendered chapter differs from source: {src['title'][:60]!r}")


def chapters_as_prompt_text(chapters: List[Dict[str, str]]) -> str:
    return "\n\n".join(f"### {c['title']}\n{c['summary']}" for c in chapters)


def _title_candidates(legacy_title: str, author: str) -> List[str]:
    base = re.sub(r"\.pdf$", "", legacy_title.strip(), flags=re.IGNORECASE).strip()
    candidates = [base]
    author = (author or "").strip()
    if author:
        for sep in ("_", " ", "\u3000"):
            prefix = author + sep
            if base.startswith(prefix) and base[len(prefix):].strip():
                candidates.append(base[len(prefix):].strip())
    return candidates


def resolve_title(legacy_title: str, llm_title: str, author: str = "") -> str:
    """Adopts the LLM title only when it equals the legacy title minus an author
    prefix (`著者_` / `著者 `) and/or a `.pdf` extension, or when there is no legacy
    title. Subtitles or trailing parts are never dropped."""
    legacy_title = (legacy_title or "").strip()
    llm_title = (llm_title or "").strip()
    if not legacy_title:
        return llm_title or "Untitled"
    if llm_title and llm_title in _title_candidates(legacy_title, author):
        return llm_title
    return legacy_title


# ---------------------------------------------------------------------------
# Gemini REST (stdlib only)
# ---------------------------------------------------------------------------

def load_api_key(env_path: Path) -> str:
    key = os.environ.get("GEMINI_API_KEY", "")
    if key:
        return key
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("export "):
                line = line[len("export "):]
            if line.startswith("GEMINI_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


class GeminiError(RuntimeError):
    """API-level failure. `fatal` (auth / permission / invalid key) aborts the whole batch."""

    def __init__(self, message: str, status: Optional[int] = None, fatal: bool = False):
        super().__init__(message)
        self.status = status
        self.fatal = fatal


class RequiredFieldsError(RuntimeError):
    """Model kept omitting one of the 4 mandatory Summary items."""


class OutputConflictError(RuntimeError):
    pass


class StateFileError(RuntimeError):
    pass


def _strip_code_fence(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text


def call_gemini_json(
    prompt: str,
    api_key: str,
    model: str,
    temperature: float = 0.2,
    timeout: float = 180.0,
    max_retries: int = 4,
    opener=urllib.request.urlopen,
    sleeper=time.sleep,
) -> Dict[str, Any]:
    """POSTs to generateContent and returns the parsed JSON object.

    The API key is sent in the x-goog-api-key header (never in the URL), and
    error messages never include it.
    """
    body = json.dumps({
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": temperature,
            "responseMimeType": "application/json",
            "maxOutputTokens": 16384,
        },
    }).encode("utf-8")
    url = GEMINI_ENDPOINT.format(model=model)
    last_error = "unknown error"
    last_status: Optional[int] = None
    fatal = False
    for attempt in range(1, max_retries + 1):
        request = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        )
        retryable = True
        try:
            with opener(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
            candidates = payload.get("candidates") or []
            if not candidates:
                feedback = payload.get("promptFeedback", {})
                raise GeminiError(f"no candidates (promptFeedback={feedback})")
            parts = (candidates[0].get("content") or {}).get("parts") or []
            text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
            if not text.strip():
                raise GeminiError(f"empty text (finishReason={candidates[0].get('finishReason')})")
            result = json.loads(_strip_code_fence(text))
            if not isinstance(result, dict):
                raise GeminiError("response JSON is not an object")
            return result
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            last_error = f"HTTP {e.code}: {detail}"
            last_status = e.code
            fatal = e.code in (401, 403) or (e.code == 400 and "API_KEY_INVALID" in detail)
            retryable = (e.code in (408, 429) or e.code >= 500) and not fatal
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last_error = f"network error: {getattr(e, 'reason', e)}"
            last_status = None
        except json.JSONDecodeError as e:
            last_error = f"invalid JSON from model: {e}"
        except GeminiError as e:
            last_error = str(e)
        if api_key and api_key in last_error:
            last_error = last_error.replace(api_key, "***")
        if not retryable or attempt == max_retries:
            break
        wait = 60 if "HTTP 429" in last_error else 5 * (3 ** (attempt - 1))
        log(f"  Gemini attempt {attempt}/{max_retries} failed ({last_error[:160]}); retry in {wait}s")
        sleeper(wait)
    raise GeminiError(last_error, status=last_status, fatal=fatal)


# ---------------------------------------------------------------------------
# State & atomic IO
# ---------------------------------------------------------------------------

def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _backup_path(path: Path) -> Path:
    return path.with_name(path.name + ".bak")


def load_state(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {"version": 1, "books": {}}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(state, dict) or not isinstance(state.get("books", {}), dict):
            raise ValueError("unexpected structure")
    except (json.JSONDecodeError, ValueError) as e:
        backup = _backup_path(path)
        hint = (f"The previous generation is at {backup}. Inspect it and restore with: cp '{backup}' '{path}'"
                if backup.exists() else "No backup file exists.")
        raise StateFileError(f"State file is corrupted ({path}): {e}. {hint}") from e
    state.setdefault("books", {})
    return state


def save_state(path: Path, state: Dict[str, Any]) -> None:
    """Atomic write; the previous generation is kept as <name>.bak."""
    state["updated_at"] = datetime.now().isoformat(timespec="seconds")
    if path.exists():
        shutil.copy2(path, _backup_path(path))
    atomic_write_text(path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")


def list_source_books(source_dir: Path) -> List[Path]:
    return sorted(
        p for p in source_dir.glob("*.md")
        if p.is_file() and p.name != INDEX_FILENAME and not p.name.startswith(".")
    )


def classify(books: List[Path], state: Dict[str, Any]) -> Dict[str, List[Path]]:
    """Groups books. `done` requires the recorded output file to still exist."""
    groups: Dict[str, List[Path]] = {
        "done": [], "pending": [], "resume": [], "missing_output": [], "retry": [], "exhausted": [],
    }
    entries = state.get("books", {})
    for book in books:
        entry = entries.get(book.name)
        if not entry:
            groups["pending"].append(book)
        elif entry.get("status") == "done":
            output = entry.get("output_path")
            if output and Path(output).is_file():
                groups["done"].append(book)
            else:
                groups["missing_output"].append(book)
        elif entry.get("status") == "in_progress":
            groups["resume"].append(book)
        elif entry.get("attempts", 0) >= MAX_ATTEMPTS:
            groups["exhausted"].append(book)
        else:
            groups["retry"].append(book)
    return groups


def batch_targets(groups: Dict[str, List[Path]], batch_size: int) -> List[Path]:
    ordered = groups["resume"] + groups["missing_output"] + groups["pending"] + groups["retry"]
    return ordered[: max(0, batch_size)]


# ---------------------------------------------------------------------------
# Migration of one book
# ---------------------------------------------------------------------------

def _source_sha256(path: Path) -> str:
    import hashlib
    return hashlib.sha256(path.read_bytes()).hexdigest()


def generate_book_summary(
    prompt: str, api_key: str, model: str, title: str, category_hint: str, gemini_caller=None,
) -> Dict[str, Any]:
    """Calls Gemini until all 4 mandatory Summary items are present (max SUMMARY_ATTEMPTS)."""
    caller = gemini_caller or call_gemini_json
    missing: List[str] = []
    for attempt in range(1, SUMMARY_ATTEMPTS + 1):
        raw = caller(prompt, api_key, model)
        summary = sanitize_book_summary(raw, input_title=title, input_category=category_hint)
        missing = missing_summary_fields(summary)
        if not missing:
            return summary
        log(f"  summary attempt {attempt}/{SUMMARY_ATTEMPTS}: missing {', '.join(missing)}")
    raise RequiredFieldsError(f"model omitted required Summary fields after {SUMMARY_ATTEMPTS} attempts: {missing}")


def migrate_one(
    book_path: Path,
    library_dir: Path,
    api_key: str,
    model: str,
    state: Dict[str, Any],
    force: bool,
    checkpoint=None,
    gemini_caller=None,
) -> Dict[str, Any]:
    """Migrates one book.

    Order: parse+verify -> Gemini -> render+verify -> checkpoint(in_progress) ->
    write book -> upsert index. `checkpoint` persists the in_progress record
    (with output_path) BEFORE any file is written, so an interrupted run is
    recognized as ours and completed on the next run.
    """
    parsed = parse_legacy_book(book_path)
    file_title = clean_book_title(book_path.stem)
    output_path = library_dir / BOOKS_SUBDIR / f"{file_title}.md"
    index_path = library_dir / INDEX_FILENAME

    previous = state.get("books", {}).get(book_path.name, {})
    owned = previous.get("output_path") == str(output_path)
    if output_path.exists() and not owned and not force:
        raise OutputConflictError(
            f"output already exists and was not created by this migration: {output_path} (use --force)"
        )

    legacy_category = parsed["legacy_category"]
    category_hint = ", ".join(map(str, legacy_category)) if isinstance(legacy_category, list) else str(legacy_category)
    prompt = build_book_summary_prompt(parsed["title"], category_hint, chapters_as_prompt_text(parsed["chapters"]))
    summary = generate_book_summary(prompt, api_key, model, parsed["title"], category_hint, gemini_caller)

    data = dict(summary)
    data["title"] = resolve_title(parsed["title"], summary["title"], parsed["author"])
    data["author"] = parsed["author"] or summary["author"]
    data["category"] = normalize_book_category(summary["category"], category_hint)
    data["chapters"] = parsed["chapters"]

    markdown = format_book_markdown(data, processed_date=parsed["processed_date"], source_url=parsed["source_url"])
    verify_rendered_chapters(markdown, parsed["chapters"])

    if checkpoint is not None:
        checkpoint({
            "status": "in_progress",
            "output_path": str(output_path),
            "source_path": str(book_path),
            "source_sha256": _source_sha256(book_path),
            "started_at": datetime.now().isoformat(timespec="seconds"),
        })

    atomic_write_text(output_path, markdown)

    current_index = index_path.read_text(encoding="utf-8") if index_path.exists() else ""
    new_index = upsert_books_index_content(
        current_index,
        title=data["title"],
        author=data["author"],
        category=data["category"],
        core_thesis=data["coreThesis"],
        when_to_use=data["whenToUse"],
        index_path=f"90_Library/{INDEX_FILENAME}",
        books_dir=f"90_Library/{BOOKS_SUBDIR}",
        clean_title=file_title,
    )
    if new_index != current_index:
        atomic_write_text(index_path, new_index)

    return {
        "output_path": str(output_path),
        "title": data["title"],
        "category": data["category"],
        "chapters": len(parsed["chapters"]),
        "unique_concepts": len(data["uniqueConcepts"]),
        "stats": parsed["stats"],
    }


# ---------------------------------------------------------------------------
# launchd helpers
# ---------------------------------------------------------------------------

def install_launchd() -> int:
    if not LAUNCHD_TEMPLATE.exists():
        log(f"plist template not found: {LAUNCHD_TEMPLATE}")
        return 1
    LAUNCHD_LOG.parent.mkdir(parents=True, exist_ok=True)
    LAUNCHD_TARGET.parent.mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{LAUNCHD_LABEL}"], capture_output=True)
    shutil.copyfile(LAUNCHD_TEMPLATE, LAUNCHD_TARGET)
    result = subprocess.run(["launchctl", "bootstrap", domain, str(LAUNCHD_TARGET)], capture_output=True, text=True)
    if result.returncode != 0:
        log(f"launchctl bootstrap failed: {result.stderr.strip()}")
        return result.returncode
    log(f"Installed {LAUNCHD_TARGET} and bootstrapped into {domain} (runs daily 02:30).")
    return 0


def uninstall_launchd() -> int:
    domain = f"gui/{os.getuid()}"
    result = subprocess.run(["launchctl", "bootout", f"{domain}/{LAUNCHD_LABEL}"], capture_output=True, text=True)
    if result.returncode != 0:
        log(f"launchctl bootout: {result.stderr.strip() or 'not loaded'}")
    if LAUNCHD_TARGET.exists():
        LAUNCHD_TARGET.unlink()
        log(f"Removed {LAUNCHD_TARGET}")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Migrate legacy book summaries into 90_Library (案B format).")
    p.add_argument("--batch-size", type=int, default=15, help="books per run (default 15)")
    p.add_argument("--sleep-seconds", type=float, default=4.0, help="pause between API calls (default 4.0)")
    p.add_argument("--book", help="migrate only the book whose file name matches (exact or substring)")
    p.add_argument("--force", action="store_true", help="re-run even if already migrated / overwrite output")
    p.add_argument("--dry-run", action="store_true", help="parse only; no API calls, no writes")
    p.add_argument("--status", action="store_true", help="show progress and exit")
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--source-dir", type=Path, default=DEFAULT_SOURCE_DIR)
    p.add_argument("--library-dir", type=Path, default=DEFAULT_LIBRARY_DIR)
    p.add_argument("--state-path", type=Path, default=DEFAULT_STATE_PATH)
    p.add_argument("--env-path", type=Path, default=DEFAULT_ENV_PATH)
    p.add_argument("--install-launchd", action="store_true", help="copy plist to ~/Library/LaunchAgents and bootstrap")
    p.add_argument("--uninstall-launchd", action="store_true", help="bootout and remove the LaunchAgent")
    return p


def select_book(books: List[Path], query: str) -> Path:
    query_stem = query[:-3] if query.endswith(".md") else query
    exact = [b for b in books if b.name == query or b.stem == query_stem]
    if exact:
        return exact[0]
    partial = [b for b in books if query_stem in b.stem]
    if len(partial) == 1:
        return partial[0]
    if not partial:
        raise SystemExit(f"No legacy book matches: {query}")
    names = "\n  ".join(b.name for b in partial)
    raise SystemExit(f"Ambiguous --book '{query}'. Candidates:\n  {names}")


def print_status(books: List[Path], state: Dict[str, Any]) -> None:
    groups = classify(books, state)
    total = len(books)
    log(f"Total {total} | done {len(groups['done'])} | pending {len(groups['pending'])} | "
        f"in_progress(resume) {len(groups['resume'])} | done-but-output-missing {len(groups['missing_output'])} | "
        f"failed(retryable) {len(groups['retry'])} | failed(max attempts) {len(groups['exhausted'])}")
    for book in groups["retry"] + groups["exhausted"]:
        entry = state["books"][book.name]
        log(f"  FAILED x{entry.get('attempts', 0)}: {book.name} -> {(entry.get('error') or '')[:200]}")
    for book in groups["missing_output"]:
        log(f"  OUTPUT MISSING (will re-run): {book.name} -> {state['books'][book.name].get('output_path')}")


_DRY_RUN_SUMMARY = {
    "title": "dry-run", "author": "dry-run", "category": "Other",
    "coreThesis": "dry-run", "whenToUse": "dry-run",
    "executiveSummary": {"coreThesis": "dry-run", "decisionRules": ["dry-run"],
                         "boundaries": ["dry-run"], "whenToUse": "dry-run"},
    "uniqueConcepts": [],
}


def run_dry(books: List[Path], targets: List[Path], state: Dict[str, Any]) -> int:
    """Strict parse + cleansing verification + render round-trip for every book. No API, no writes."""
    errors = 0
    totals = {"chapters": 0, "key_concepts_lines": 0, "wiki_links": 0}
    for book in books:
        try:
            parsed = parse_legacy_book(book)  # includes verify_cleansing
            data = dict(_DRY_RUN_SUMMARY, chapters=parsed["chapters"])
            verify_rendered_chapters(format_book_markdown(data, parsed["processed_date"], parsed["source_url"]),
                                     parsed["chapters"])
            totals["chapters"] += len(parsed["chapters"])
            totals["key_concepts_lines"] += parsed["stats"]["key_concepts_lines"]
            totals["wiki_links"] += parsed["stats"]["wiki_links"]
        except Exception as e:  # noqa: BLE001
            errors += 1
            log(f"  PARSE/VERIFY ERROR: {book.name}: {e}")
    print_status(books, state)
    log(f"Parsed+verified {len(books) - errors}/{len(books)} books (errors: {errors}) | chapters {totals['chapters']} | "
        f"Key Concepts lines removed {totals['key_concepts_lines']} | wiki-links flattened {totals['wiki_links']}")
    log(f"Next run would migrate {len(targets)} book(s):")
    for book in targets:
        log(f"  - {book.name}")
    return 1 if errors else 0


def _select_targets(args, books: List[Path], groups: Dict[str, List[Path]]) -> Optional[List[Path]]:
    """Returns the target list, or None when a --book target is already done (no-op)."""
    if args.book:
        target = select_book(books, args.book)
        if target in groups["done"] and not args.force:
            log(f"Already migrated: {target.name} (use --force to redo). Exiting.")
            return None
        return [target]
    if args.force:
        return books[: args.batch_size]
    return batch_targets(groups, args.batch_size)


def _run_batch(args, books: List[Path], api_key: str) -> int:
    state = load_state(args.state_path)  # read under the lock
    state["source_dir"] = str(args.source_dir)
    state["total"] = len(books)
    groups = classify(books, state)
    targets = _select_targets(args, books, groups)
    if targets is None:
        return 0
    if not targets:
        if groups["exhausted"]:
            log(f"WARNING: No migratable books left, but {len(groups['exhausted'])} book(s) failed "
                f"{MAX_ATTEMPTS} times and are skipped (done {len(groups['done'])}/{len(books)}). "
                f"This is NOT a complete migration; see --status.")
        else:
            log(f"All books already migrated ({len(groups['done'])}/{len(books)}). Exiting.")
        return 0

    failures = 0
    consecutive_api_failures = 0
    log(f"Migrating {len(targets)} book(s) with model {args.model}")
    for i, book in enumerate(targets, start=1):
        previous = dict(state["books"].get(book.name, {}))
        attempts = previous.get("attempts", 0) + 1
        log(f"[{i}/{len(targets)}] {book.name}")

        def checkpoint(record, _name=book.name, _attempts=attempts):
            state["books"][_name] = {**state["books"].get(_name, {}), **record, "attempts": _attempts, "error": None}
            save_state(args.state_path, state)

        try:
            info = migrate_one(book, args.library_dir, api_key, args.model, state, args.force, checkpoint=checkpoint)
        except GeminiError as e:
            message = str(e).replace(api_key, "***")
            failures += 1
            consecutive_api_failures += 1
            # Fatal (auth/permission) errors are not the book's fault: do not consume its attempts.
            counted = previous.get("attempts", 0) if e.fatal else attempts
            state["books"][book.name] = {**previous, "status": "failed", "attempts": counted,
                                         "processed_at": datetime.now().isoformat(timespec="seconds"),
                                         "error": f"API: {message[:480]}"}
            save_state(args.state_path, state)
            log(f"  API FAILED: {message[:300]}")
            if e.fatal:
                log(f"ABORT: authentication/permission error (HTTP {e.status}); remaining books untouched.")
                return EXIT_ABORTED
            if consecutive_api_failures >= MAX_CONSECUTIVE_API_FAILURES:
                log(f"ABORT: {consecutive_api_failures} consecutive API failures; remaining books untouched.")
                return EXIT_ABORTED
        except Exception as e:  # noqa: BLE001  (book-specific failure)
            message = str(e).replace(api_key, "***")
            failures += 1
            consecutive_api_failures = 0
            current = state["books"].get(book.name, previous)
            state["books"][book.name] = {**current, "status": "failed", "attempts": attempts,
                                         "processed_at": datetime.now().isoformat(timespec="seconds"),
                                         "error": f"{type(e).__name__}: {message[:480]}"}
            save_state(args.state_path, state)
            log(f"  FAILED: {type(e).__name__}: {message[:300]}")
        else:
            consecutive_api_failures = 0
            state["books"][book.name] = {
                **state["books"].get(book.name, {}),
                "status": "done",
                "output_path": info["output_path"],
                "processed_at": datetime.now().isoformat(timespec="seconds"),
                "attempts": attempts,
                "title": info["title"],
                "category": info["category"],
                "chapters": info["chapters"],
                "unique_concepts": info["unique_concepts"],
                "error": None,
            }
            save_state(args.state_path, state)
            log(f"  OK -> {info['output_path']} [{info['category']}] chapters={info['chapters']} "
                f"unique_concepts={info['unique_concepts']}")
        if i < len(targets) and args.sleep_seconds > 0:
            time.sleep(args.sleep_seconds)

    done = len(classify(books, state)["done"])
    log(f"Run finished: {done}/{len(books)} migrated, {failures} failure(s) in this run.")
    return 1 if failures and failures == len(targets) else 0


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    if args.install_launchd:
        return install_launchd()
    if args.uninstall_launchd:
        return uninstall_launchd()

    if not args.source_dir.is_dir():
        log(f"Source dir not found: {args.source_dir}")
        return 1
    books = list_source_books(args.source_dir)

    try:
        if args.status or args.dry_run:
            # Read-only paths: no lock, no writes.
            state = load_state(args.state_path)
            if args.status:
                print_status(books, state)
                return 0
            groups = classify(books, state)
            targets = _select_targets(args, books, groups) or []
            return run_dry(books, targets, state)

        api_key = load_api_key(args.env_path)
        if not api_key:
            log(f"GEMINI_API_KEY not found (env or {args.env_path}).")
            return 1

        args.state_path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = open(args.state_path.with_suffix(".lock"), "w")
        try:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                log("Another migration run holds the lock. Exiting.")
                return 0
            # State is loaded and targets are selected only after the lock is held.
            return _run_batch(args, books, api_key)
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            lock_file.close()
    except StateFileError as e:
        log(f"ERROR: {e}")
        return EXIT_STATE_ERROR


if __name__ == "__main__":
    sys.exit(main())
