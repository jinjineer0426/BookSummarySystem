"""
Book output formatting helpers shared by the Cloud Run finalizer and the
local legacy-migration script (scripts/migrate_legacy_books.py).

This module MUST stay standard-library only (no google-* imports) so that it
can be imported by launchd-driven local scripts on any Python 3.9+.

Responsibilities:
- Fixed 6-way book category taxonomy and normalization.
- Shared book-level summary prompt (案B: unique concept cards).
- Sanitizing LLM output (category / executive summary / unique concepts).
- Markdown rendering of a book file.
- 00_Books_Index.md AI-routing catalog rendering with key-based upsert.
"""
import json
import posixpath
import re
import unicodedata
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote

# ---------------------------------------------------------------------------
# Categories
# ---------------------------------------------------------------------------

ALLOWED_BOOK_CATEGORIES: Tuple[str, ...] = (
    "Business & Management",
    "Tech & Data",
    "Science & Engineering",
    "Humanities & Society",
    "Career & Self",
    "Other",
)

# Ordered keyword rules. First matching rule wins for a single token
# (Humanities precedes Science so that 人文科学/社会科学 are not caught by 科学).
# English keywords are matched on word boundaries; Japanese ones as substrings.
_CATEGORY_RULES: List[Tuple[str, List[str], List[str]]] = [
    (
        "Tech & Data",
        ["tech", "technical", "technology", "data", "it", "ai", "software",
         "programming", "computer", "computing", "machine learning", "statistics",
         "analytics", "digital", "information"],
        ["技術", "テクノロジ", "データ", "統計", "情報", "プログラ", "ソフトウェア",
         "機械学習", "人工知能", "コンピュータ", "解析"],
    ),
    (
        "Humanities & Society",
        ["humanities", "humanity", "society", "social", "sociology", "history",
         "philosophy", "culture", "religion", "politics", "economics", "psychology",
         "anthropology", "literature", "art", "arts"],
        ["人文", "社会", "歴史", "哲学", "文化", "宗教", "政治", "経済学", "心理",
         "人類", "文学", "芸術", "教養"],
    ),
    (
        "Science & Engineering",
        ["science", "sciences", "engineering", "physics", "biology", "chemistry",
         "medicine", "medical", "math", "mathematics", "health", "neuroscience",
         "demography", "manufacturing"],
        ["科学", "工学", "物理", "生物", "化学", "医学", "医療", "数学", "健康",
         "脳科学", "人口", "製造", "製パン", "建設", "材料"],
    ),
    (
        "Career & Self",
        ["career", "self", "self-help", "selfhelp", "personal", "life", "lifestyle",
         "productivity", "habit", "habits", "wellbeing", "well-being"],
        ["キャリア", "自己", "自分", "生き方", "人生", "習慣", "働き方", "生産性",
         "時間術", "時間管理", "ライフ"],
    ),
    (
        "Business & Management",
        ["business", "management", "manager", "strategy", "marketing", "leadership",
         "organization", "organisation", "finance", "economy", "sales", "team",
         "entrepreneurship", "startup", "operations"],
        ["ビジネス", "経営", "マネジメント", "管理", "戦略", "組織", "マーケティング",
         "リーダー", "営業", "財務", "会計", "チーム", "起業", "経済", "仕事"],
    ),
    (
        "Other",
        ["other", "misc", "miscellaneous", "unknown", "general"],
        ["その他"],
    ),
]

_CATEGORY_SPLIT_RE = re.compile(r"\s*(?:/|／|,|、|・|\||;|＞|>)\s*")


def _canonical_key(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").lower()
    text = re.sub(r"\band\b", "&", text)
    return re.sub(r"[\s_\-]+", "", text)


_CANONICAL_ALLOWED = {_canonical_key(c): c for c in ALLOWED_BOOK_CATEGORIES}


def _match_category_token(token: str) -> Optional[str]:
    token = (token or "").strip()
    if not token:
        return None
    direct = _CANONICAL_ALLOWED.get(_canonical_key(token))
    if direct:
        return direct
    lowered = unicodedata.normalize("NFKC", token).lower()
    for category, en_words, ja_words in _CATEGORY_RULES:
        for word in en_words:
            if re.search(r"(?<![a-z])" + re.escape(word) + r"(?![a-z])", lowered):
                return category
        for word in ja_words:
            if word.lower() in lowered:
                return category
    return None


def _match_category(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)):
        for item in raw:
            hit = _match_category(item)
            if hit:
                return hit
        return None
    text = str(raw).strip().strip('"').strip("'")
    if not text:
        return None
    direct = _CANONICAL_ALLOWED.get(_canonical_key(text))
    if direct:
        return direct
    # Compound labels such as "Humanities/Business": the first token is primary.
    for token in _CATEGORY_SPLIT_RE.split(text):
        hit = _match_category_token(token)
        if hit:
            return hit
    return _match_category_token(text)


def normalize_book_category(raw_category: Any, fallback_input_category: Any = "") -> str:
    """Maps any LLM / legacy category label to exactly one ALLOWED_BOOK_CATEGORIES value."""
    hit = _match_category(raw_category)
    if hit and hit != "Other":
        return hit
    fallback_hit = _match_category(fallback_input_category)
    if fallback_hit:
        return fallback_hit
    return hit or "Other"


# ---------------------------------------------------------------------------
# Titles / paths
# ---------------------------------------------------------------------------

def clean_book_title(title: str) -> str:
    """File-system safe title (same rule as the historical finalizer)."""
    cleaned = re.sub(r'[\\/:*?"<>|]', "_", (title or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or "Untitled"


_LINK_ESCAPES = [
    ("%", "%25"),
    (" ", "%20"),
    ("\u3000", "%E3%80%80"),
    ("(", "%28"),
    (")", "%29"),
    ("[", "%5B"),
    ("]", "%5D"),
    ("<", "%3C"),
    (">", "%3E"),
    ("#", "%23"),
    ("^", "%5E"),
    ("|", "%7C"),
]


def encode_markdown_link_path(path: str) -> str:
    """Escapes characters that break `[text](path)` links. Japanese stays as-is."""
    out = path
    for src, dst in _LINK_ESCAPES:
        out = out.replace(src, dst)
    return out


def escape_link_text(text: str) -> str:
    return (text or "").replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def _unescape_link_text(text: str) -> str:
    return re.sub(r"\\([\[\]\\])", r"\1", text or "")


def book_relative_link(clean_title: str, index_path: str, books_dir: str) -> str:
    """Relative (un-encoded) path from the index file to the book file."""
    clean_books_dir = (books_dir or "").strip("/")
    book_path = f"{clean_books_dir}/{clean_title}.md" if clean_books_dir else f"{clean_title}.md"
    index_dir = posixpath.dirname((index_path or "").strip("/")) or "."
    return posixpath.relpath(book_path, index_dir)


def _link_key(raw_path: str) -> str:
    path = unquote((raw_path or "").strip().strip("<>"))
    path = posixpath.normpath(path)
    return unicodedata.normalize("NFC", path)


def _one_line(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


# ---------------------------------------------------------------------------
# 00_Books_Index.md catalog
# ---------------------------------------------------------------------------

INDEX_TITLE = "# Books Index"
INDEX_DESCRIPTION = (
    "> AI ルーティング用カタログ。カテゴリ → 書籍 → 核心（中心命題）/ 参照場面 の順に引く。"
)

_LEGACY_SUFFIX_RE = re.compile(r"^\s*\((?P<author>.*)\)\s*-\s*(?P<category>.+?)\s*$")
_GENERATED_CHILD_RE = re.compile(r"^\s*- \*\*(?:核心|参照場面)\*\*:")


def parse_index_link_line(line: str) -> Optional[Tuple[str, str, str]]:
    """Parses `- [text](path)rest` with balanced brackets/parentheses.

    Handles raw parentheses in paths (`books/A(B).md`), bracketed titles
    (`[[A]](books/[A].md)`) and backslash escapes. Returns (raw_text, path, rest)
    or None when the line is not a Markdown link entry (e.g. `- [[Wiki]]`).
    """
    if not line.startswith("- ["):
        return None
    i, depth, n = 3, 1, len(line)
    text_start = i
    while i < n:
        ch = line[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                break
        i += 1
    else:
        return None
    raw_text = line[text_start:i]
    i += 1
    if i >= n or line[i] != "(":
        return None
    i += 1
    path_start, depth = i, 1
    while i < n:
        ch = line[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                break
        i += 1
    else:
        return None
    return raw_text, line[path_start:i], line[i + 1:]


def _new_index_model() -> Dict[str, Any]:
    return {
        "preamble": [],
        "entries": [],
        "notes": {c: [] for c in ALLOWED_BOOK_CATEGORIES},
        "extra_sections": [],
    }


def _parse_index(content: str) -> Dict[str, Any]:
    """Parses the index into preamble / entries / per-category notes / extra sections.

    Nothing that is not a recognized entry is dropped: unrecognized lines inside a
    category section are kept as that category's notes, lines before the first
    heading stay in the preamble, and unknown `## ` sections are kept verbatim.
    """
    model = _new_index_model()
    current_category: Optional[str] = None
    in_extra: Optional[List[str]] = None
    seen_heading = False
    current_entry: Optional[Dict[str, Any]] = None

    for line in (content or "").splitlines():
        if line.startswith("## "):
            seen_heading = True
            current_entry = None
            heading = line[3:].strip()
            if heading in ALLOWED_BOOK_CATEGORIES:
                current_category = heading
                in_extra = None
            else:
                current_category = None
                in_extra = [line]
                model["extra_sections"].append(in_extra)
            continue

        if in_extra is not None:
            in_extra.append(line)
            continue

        parsed = parse_index_link_line(line)
        if parsed:
            raw_text, path, rest = parsed
            category = current_category
            author = ""
            legacy = _LEGACY_SUFFIX_RE.match(rest)
            if legacy:
                author = legacy.group("author").strip()
                if category is None:
                    category = normalize_book_category(legacy.group("category"))
            else:
                dash = re.match(r"^\s*[—–-]\s*(.*)$", rest)
                if dash:
                    author = dash.group(1).strip()
            current_entry = {
                "key": _link_key(path),
                "title": _unescape_link_text(raw_text),
                "path": path,
                "author": author,
                "category": category or "Other",
                "children": [],
            }
            model["entries"].append(current_entry)
            continue

        if current_entry is not None and line[:1] in (" ", "\t") and line.strip():
            current_entry["children"].append(line.rstrip())
            continue

        current_entry = None
        if not seen_heading:
            model["preamble"].append(line)
        elif line.strip():
            model["notes"][current_category].append(line.rstrip())

    return model


def _render_entry(entry: Dict[str, Any]) -> List[str]:
    line = f"- [{escape_link_text(entry['title'])}]({entry['path']})"
    if entry.get("author"):
        line += f" — {entry['author']}"
    return [line] + list(entry.get("children", []))


def upsert_books_index_content(
    content: str,
    title: str,
    author: str,
    category: str,
    core_thesis: str = "",
    when_to_use: str = "",
    index_path: str = "90_Library/00_Books_Index.md",
    books_dir: str = "90_Library/books",
    clean_title: Optional[str] = None,
) -> str:
    """Returns the new index text with this book inserted/replaced exactly once.

    The upsert key is the URL-decoded, normalized relative link target, so the same
    book is replaced/moved even if it previously sat under another category, used
    the legacy single-line format, or was linked with/without %-escapes.
    """
    model = _parse_index(content or "")

    file_title = clean_title or clean_book_title(title)
    encoded_path = encode_markdown_link_path(book_relative_link(file_title, index_path, books_dir))
    key = _link_key(encoded_path)
    children: List[str] = []
    if _one_line(core_thesis):
        children.append(f"  - **核心**: {_one_line(core_thesis)}")
    if _one_line(when_to_use):
        children.append(f"  - **参照場面**: {_one_line(when_to_use)}")

    merged: Dict[str, Dict[str, Any]] = {}
    for entry in model["entries"]:
        merged.setdefault(entry["key"], entry)  # drop pre-existing duplicates
    previous = merged.get(key)
    if previous:
        # Keep hand-written child notes; regenerate only our own fields.
        children += [c for c in previous["children"] if not _GENERATED_CHILD_RE.match(c)]
    merged[key] = {
        "key": key,
        "title": _one_line(title) or file_title,
        "path": encoded_path,
        "author": _one_line(author),
        "category": normalize_book_category(category),
        "children": children,
    }

    # Preamble: keep user text, but guarantee title + description.
    pre = [l.rstrip() for l in model["preamble"]]
    while pre and not pre[-1].strip():
        pre.pop()
    if not any(l.strip().startswith("# ") for l in pre):
        pre = [INDEX_TITLE] + ([""] if pre else []) + pre
    if not any(l.strip() == INDEX_DESCRIPTION for l in pre):
        pre = pre + ["", INDEX_DESCRIPTION]

    out: List[str] = pre
    for cat in ALLOWED_BOOK_CATEGORIES:
        bucket = [e for e in merged.values() if e["category"] == cat]
        notes = model["notes"][cat]
        if not bucket and not notes:
            continue
        bucket.sort(key=lambda e: unicodedata.normalize("NFKC", e["title"]).lower())
        out.extend(["", f"## {cat}", ""])
        for entry in bucket:
            out.extend(_render_entry(entry))
        if notes:
            if bucket:
                out.append("")
            out.extend(notes)
    for section in model["extra_sections"]:
        body = [l.rstrip() for l in section]
        while body and not body[-1].strip():
            body.pop()
        out.append("")
        out.extend(body)
    return "\n".join(out).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Book-level summary prompt (shared by finalizer and migration)
# ---------------------------------------------------------------------------

# Safety net for the prompt rule: generic single terms are never concept cards.
GENERIC_CONCEPT_BLOCKLIST = {
    "リーダーシップ", "対話", "コミュニケーション", "フィードバック", "変数", "確率",
    "多様性", "イノベーション", "自己認識", "マネジメント", "チームワーク", "モチベーション",
    "マイクロアグレッション", "アンコンシャスバイアス",
}

BOOK_SUMMARY_JSON_SCHEMA_TEXT = """{
  "title": "著者名プレフィックスや拡張子を除いた純粋な書籍タイトル",
  "author": "著者名",
  "category": "Business & Management | Tech & Data | Science & Engineering | Humanities & Society | Career & Self | Other のいずれか1つ",
  "coreThesis": "本書の中心命題を1文（60〜120字・常体）で要約",
  "whenToUse": "どんな課題・問い・意思決定に直面したときにこの本を開くべきか（40〜90字・『〜とき』または体言止め）",
  "executiveSummary": {
    "coreThesis": "著者が最も主張したい中心結論（1〜2文・常体）",
    "decisionRules": ["実務や思考に転用できる判断軸・原則1（常体）", "判断軸・原則2（常体）", "判断軸・原則3（常体）"],
    "boundaries": ["この主張が成り立たない前提条件・限界・誤用リスク（1〜3点・常体）"],
    "whenToUse": "参照すべき具体的な場面・問い（1〜2文・常体）"
  },
  "uniqueConcepts": [
    {
      "name": "概念名",
      "definition": "1行定義（常体・1〜2文以内）",
      "aiPromptHint": "AIへの壁打ちや指示でどう使うと効くか（具体的な指示例を1文で）"
    }
  ]
}"""


def build_book_summary_prompt(book_title: str, category_hint: str, chapter_summaries_text: str) -> str:
    """Prompt that turns chapter summaries into the 案B book-level JSON."""
    categories = " / ".join(ALLOWED_BOOK_CATEGORIES)
    return f"""あなたは書籍要約を AI 参照用カタログへ整理する編集者である。
以下の章要約群だけを根拠に、本書全体の要約 JSON を日本語で作成せよ。

【入力】
- Book Title (Input): {book_title}
- Category Hint (Input): {category_hint or "(なし)"}
- 注意: Book Title は「著者名_タイトル」形式や拡張子付きの場合がある。title には純粋な書籍タイトルだけを入れる。

【章要約群】
{chapter_summaries_text}

【作成ルール】
1. 事実の厳守: 章要約に書かれていない事実・数値・固有名詞・事例を追加しない。数値や固有名詞は改変しない。
2. 文体: すべて常体（だ・である調／体言止め）で書く。「です・ます」調は使わない。
3. category: 次の固定 6 種から本書の主題に最も近いものを 1 つだけ選ぶ（表記は完全一致）。
   {categories}
4. coreThesis（60〜120字・1文）と whenToUse（40〜90字・「〜とき」または体言止め）は、AI が本書を参照すべきか判断するためのルーティング情報として具体的に書く。
5. executiveSummary:
   - coreThesis: 著者が最も主張したい中心結論を 1〜2 文。
   - decisionRules: 実務や思考に転用できる判断軸・原則を 3 点（多くても 5 点）。
   - boundaries: 主張が成り立たない前提条件・限界・誤用リスクを 1〜3 点。章要約に根拠が乏しい場合は「本書の前提（例：対象とする組織規模や状況）」の範囲で控えめに書く。
   - whenToUse: 参照すべき具体的な場面・問いを 1〜2 文。
6. uniqueConcepts（独自概念カード）の厳格な抽出ルール:
   - 最大 5 個まで。該当する独自概念が少ない本は無理に数を埋めず 0〜2 個でよい（空配列も可）。
   - 抽出してよいのは、本書固有の次のものに限る:
     ① 著者固有の造語・独自フレームワーク・実践ツール（例:「マネジャーの取扱説明書」）
     ② 日常語とは明確に対比・再定義された概念（例:「Niceな職場 vs Kindな職場」「慈悲的差別」「反脆弱性」）
   - 抽出禁止:
     - 一般名詞・広く知られた基本用語単体（例:「リーダーシップ」「対話」「コミュニケーション」「フィードバック」「変数」「確率」「多様性」「イノベーション」「自己認識」）
     - 本書が独自に再定義していない既存の学術・ビジネス用語（例: 単なる「マイクロアグレッション」「アンコンシャスバイアス」）
     - 単なる章見出しの言い換え（例:「旧約聖書の意義」）
   - name・definition・aiPromptHint の 3 項目はすべて必須。definition は章要約の記述に基づく 1〜2 文。aiPromptHint は「〜と指示すると効く」と分かる具体的な指示例を 1 文。
7. 日本語の品質:
   - 主語と述語を対応させる。
     - ×「心理的安全性は…構築することを目指す」（主語「心理的安全性」と述語「目指す」が対応しない）
     - ○「心理的安全性とは…な状態であり、構造の明確化と自己開示によって建設的な対立を歓迎する職場をつくる」
   - 根拠の範囲を正確に書く。章要約が「〜とされた」「〜の傾向が見られた」と書く内容を「必ず〜する」と断定に強めない。
8. coreThesis / executiveSummary.decisionRules / executiveSummary.boundaries / whenToUse は必須（空にしない）。

【出力】JSON のみを出力する（説明文・コードフェンス不要）。
{BOOK_SUMMARY_JSON_SCHEMA_TEXT}
"""


def _text(value: Any) -> str:
    """Type-safe single-line text: only str values are accepted (dict/list/int -> "")."""
    if not isinstance(value, str):
        return ""
    return _one_line(value)


def _as_str_list(value: Any, limit: int) -> List[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    items = [_text(v) for v in value]
    return [v for v in items if v][:limit]


def sanitize_unique_concepts(raw: Any, limit: int = 5) -> List[Dict[str, str]]:
    """Validates uniqueConcepts: all 3 fields required (str), de-dup, generic blocklist, max 5."""
    if not isinstance(raw, (list, tuple)):
        return []
    seen = set()
    cleaned: List[Dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = _text(item.get("name"))
        definition = _text(item.get("definition"))
        hint = _text(item.get("aiPromptHint"))
        if not (name and definition and hint):
            continue
        key = unicodedata.normalize("NFKC", name).lower()
        if key in seen or name in GENERIC_CONCEPT_BLOCKLIST:
            continue
        seen.add(key)
        cleaned.append({"name": name, "definition": definition, "aiPromptHint": hint})
        if len(cleaned) >= limit:
            break
    return cleaned


def sanitize_book_summary(
    result: Any,
    input_title: str = "",
    input_category: str = "",
) -> Dict[str, Any]:
    """Normalizes the LLM book summary JSON into the canonical structure.

    Tolerates non-dict responses (list / str / None) and wrongly typed fields.
    """
    result = result if isinstance(result, dict) else {}
    exec_raw = result.get("executiveSummary")
    exec_raw = exec_raw if isinstance(exec_raw, dict) else {}

    core = _text(result.get("coreThesis")) or _text(exec_raw.get("coreThesis"))
    when = _text(result.get("whenToUse")) or _text(exec_raw.get("whenToUse"))
    executive = {
        "coreThesis": _text(exec_raw.get("coreThesis")) or core,
        "decisionRules": _as_str_list(exec_raw.get("decisionRules"), 5),
        "boundaries": _as_str_list(exec_raw.get("boundaries"), 3),
        "whenToUse": _text(exec_raw.get("whenToUse")) or when,
    }
    category_raw = result.get("category")
    if not isinstance(category_raw, (str, list, tuple)):
        category_raw = ""
    return {
        "title": _text(result.get("title")) or _one_line(input_title) or "Untitled",
        "author": _text(result.get("author")) or "Unknown",
        "category": normalize_book_category(category_raw, input_category),
        "coreThesis": core,
        "whenToUse": when,
        "executiveSummary": executive,
        "uniqueConcepts": sanitize_unique_concepts(result.get("uniqueConcepts")),
    }


REQUIRED_SUMMARY_FIELDS = ("coreThesis", "decisionRules", "boundaries", "whenToUse")


def missing_summary_fields(summary: Dict[str, Any]) -> List[str]:
    """Returns which of the 4 mandatory Summary items are empty (after sanitizing)."""
    executive = summary.get("executiveSummary") or {}
    checks = {
        "coreThesis": executive.get("coreThesis") or summary.get("coreThesis"),
        "decisionRules": executive.get("decisionRules"),
        "boundaries": executive.get("boundaries"),
        "whenToUse": executive.get("whenToUse") or summary.get("whenToUse"),
    }
    return [name for name in REQUIRED_SUMMARY_FIELDS if not checks[name]]


# ---------------------------------------------------------------------------
# Book Markdown
# ---------------------------------------------------------------------------

def _yaml_str(value: Any) -> str:
    return json.dumps(_one_line(value), ensure_ascii=False)


def _chapter_body(summary: Any) -> str:
    if isinstance(summary, list):
        summary = "\n".join(str(item) for item in summary if isinstance(item, (str, int, float)))
    summary = summary.strip() if isinstance(summary, str) else ""
    # Only a truly empty body is replaced; short legitimate text is kept verbatim.
    return summary if summary else "(Summary generation failed)"


def format_book_markdown(
    data: Dict[str, Any],
    processed_date: str,
    source_url: str = "",
) -> str:
    """Renders the canonical book Markdown (案B format).

    `data` keys: title, author, category, whenToUse, coreThesis,
    executiveSummary{coreThesis, decisionRules, boundaries, whenToUse},
    uniqueConcepts[{name, definition, aiPromptHint}], chapters[{title, summary}].
    """
    title = _text(data.get("title")) or "Untitled"
    author = _text(data.get("author")) or "Unknown"
    category = normalize_book_category(data.get("category"))
    executive = data.get("executiveSummary") if isinstance(data.get("executiveSummary"), dict) else {}
    # NOTE: `data` is normally sanitize_book_summary() output; _text() guards odd types anyway.
    core = _text(executive.get("coreThesis")) or _text(data.get("coreThesis"))
    when_summary = _text(executive.get("whenToUse")) or _text(data.get("whenToUse"))
    when_front = _text(data.get("whenToUse")) or when_summary
    rules = _as_str_list(executive.get("decisionRules"), 5)
    boundaries = _as_str_list(executive.get("boundaries"), 3)

    lines = [
        "---",
        f"title: {_yaml_str(title)}",
        f"author: {_yaml_str(author)}",
        f"category: {_yaml_str(category)}",
        f"when_to_use: {_yaml_str(when_front)}",
        f"processed_date: {processed_date}",
        f"source_url: {_yaml_str(source_url)}",
        "---",
        "",
        f"# {title}",
        "",
        "## Metadata",
        f"- **Author**: {author}",
        f"- **Category**: {category}",
        f"- **Source**: [Original PDF]({source_url})" if source_url else "- **Source**: (なし)",
        "",
        "## Summary",
        f"- **中心命題**: {core or '(未生成)'}",
        "- **判断軸・原則**:",
    ]
    lines.extend([f"  - {r}" for r in rules] or ["  - (未生成)"])
    lines.append("- **成立条件・限界**:")
    lines.extend([f"  - {b}" for b in boundaries] or ["  - (未生成)"])
    lines.append(f"- **参照すべき場面**: {when_summary or '(未生成)'}")
    lines.extend(["", "## Chapter Summaries"])

    for chapter in data.get("chapters", []) or []:
        lines.extend(["", f"### {_one_line(chapter.get('title')) or 'Chapter'}", _chapter_body(chapter.get("summary"))])

    concepts = sanitize_unique_concepts(data.get("uniqueConcepts"))
    if concepts:
        lines.extend(["", "## Unique Concepts"])
        for concept in concepts:
            lines.extend([
                "",
                f"### {concept['name']}",
                f"- **1行定義**: {concept['definition']}",
                f"- **AIにこう指示すると効く**: {concept['aiPromptHint']}",
            ])

    return "\n".join(lines).rstrip() + "\n"
