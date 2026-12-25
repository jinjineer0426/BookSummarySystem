"""
Chapter Worker - Processes a single chapter via Cloud Tasks.

This worker:
1. Receives job_id and chapter_number from the task payload.
2. Reads chapter content from GCS (jobs/{job_id}/input_chapters.json).
3. Calls Gemini to generate a summary.
4. Saves the result to GCS (jobs/{job_id}/chapter_{n}.json).
"""
import json
import math
import functions_framework
from typing import Dict, Any, List

from config import BUCKET_NAME
from services.gcs_service import GcsService
from services.gemini_service import GeminiService
from services.logging_service import JobLogger
from services.job_tracker import JobTracker


@functions_framework.http
def process_chapter(request):
    """
    Cloud Tasks handler for processing a single chapter.
    
    Expected payload:
    {
        "job_id": "uuid-xxx",
        "chapter_number": 0,
        "book_title": "Book Title"
    }
    (Legacy payloads may still carry "existing_concepts"; it is ignored.)
    """
    try:
        # Debug logging
        print(f"Chapter Process Request: method={request.method}, path={request.path}")
        # print(f"Headers: {dict(request.headers)}") 
        
        request_json = request.get_json(silent=True)
        if not request_json:
            print("Error: No JSON payload found for chapter worker.")
            print(f"Raw Data: {request.get_data(as_text=True)[:500]}")
            return json.dumps({"error": "No payload"}), 400
        
        job_id = request_json.get("job_id")
        chapter_number = request_json.get("chapter_number")
        book_title = request_json.get("book_title", "Unknown")
        
        # Initialize structured logger and job tracker
        logger = JobLogger(job_id)
        gcs = GcsService()
        tracker = JobTracker(gcs, job_id)
        
        if job_id is None or chapter_number is None:
            logger.log_error("chapter_worker", "job_id or chapter_number missing", keys=list(request_json.keys()))
            return json.dumps({"error": "job_id and chapter_number required"}), 400
        
        logger.log_stage("chapter_processing", "started", chapter_number=chapter_number, book_title=book_title)
        
        # Initialize gemini service
        gemini = GeminiService()
        
        # 1. Read chapter content from GCS
        chapter_data = _read_chapter_input(gcs, job_id, chapter_number)
        if not chapter_data:
            return json.dumps({"error": f"Chapter {chapter_number} not found"}), 404
        
        # 2. Generate summary via Gemini
        summary_result = _generate_chapter_summary(gemini, chapter_data, book_title)
        
        # 3. Save result to GCS
        _save_chapter_result(gcs, job_id, chapter_number, summary_result, logger)
        
        # Note: Progress tracking now done via chapter_N.json file existence (checked by finalizer)
        
        logger.log_stage("chapter_processing", "completed", chapter_number=chapter_number)
        
        return json.dumps({
            "status": "success",
            "job_id": job_id,
            "chapter_number": chapter_number
        }), 200
        
    except Exception as e:
        if 'logger' in locals() and logger:
            logger.log_error("chapter_worker", str(e), chapter_number=request_json.get("chapter_number"))
        import traceback
        traceback.print_exc()
        return json.dumps({"error": str(e)}), 500


def _read_chapter_input(gcs: GcsService, job_id: str, chapter_number: int) -> Dict:
    """Reads the chapter content from GCS input file."""
    blob = gcs.bucket.blob(f"jobs/{job_id}/input_chapters.json")
    if not blob.exists():
        return None
    
    all_chapters = json.loads(blob.download_as_text())
    if chapter_number >= len(all_chapters):
        return None
    
    return all_chapters[chapter_number]


# Chapters longer than this are summarized in two stages instead of truncated.
CHUNK_THRESHOLD_CHARS = 45000
CHUNK_TARGET_CHARS = 38000
MAX_CHUNKS = 6

class ChapterSummaryError(RuntimeError):
    """Raised when a chapter (or any chunk of a long chapter) could not be summarized.

    process_chapter turns this into HTTP 500 so Cloud Tasks retries the task, and no
    partial / placeholder result is ever saved as a completed chapter.
    """

_STYLE_RULES = """【文体・内容ルール】
- 日本語の常体（だ・である調／体言止め）で書く。「です・ます」調は使わない。
- ジャンル（ビジネス・歴史・科学・技術・人文など）を問わず、その章の内容に即して自然に要約する。ビジネス応用を無理に付け足さない。
- 具体例・数値・実験結果・固有名詞は削らずに保持する。本文にない事実を追加しない。"""


def split_long_text(text: str, target_chars: int = CHUNK_TARGET_CHARS, max_chunks: int = MAX_CHUNKS) -> List[str]:
    """Splits text into <= max_chunks parts of roughly equal size, preferring paragraph/line breaks.

    If the text needs more than max_chunks parts of target_chars, the part size grows
    instead of dropping text, so nothing is truncated.
    """
    if not text:
        return []
    n_chunks = min(max_chunks, max(1, math.ceil(len(text) / target_chars)))
    size = math.ceil(len(text) / n_chunks)
    chunks: List[str] = []
    start = 0
    while start < len(text):
        if len(chunks) == n_chunks - 1:
            chunks.append(text[start:])
            break
        end = min(len(text), start + size)
        if end < len(text):
            window_start = start + int(size * 0.8)
            cut = max(text.rfind("\n\n", window_start, end), text.rfind("\n", window_start, end))
            if cut > start:
                end = cut + 1
        chunks.append(text[start:end])
        start = end
    return [c for c in chunks if c.strip()]


def _single_pass_prompt(book_title: str, title: str, content: str) -> str:
    return f"""次の章を日本語で要約せよ。

Book Title: {book_title}
Chapter Title: {title}

{_STYLE_RULES}

【出力構造】
1. 章の中心主張・結論（1〜2文・常体）
2. 空行
3. 主要論点と根拠を `- **論点ラベル**: 内容` 形式で 3〜5 点

Chapter Content:
{content}

Output JSON:
{{
  "summary": "章の中心主張・結論（1〜2文）\\n\\n- **論点ラベル1**: 内容\\n- **論点ラベル2**: 内容\\n- **論点ラベル3**: 内容"
}}
"""


def _part_prompt(book_title: str, title: str, part_index: int, part_total: int, content: str) -> str:
    return f"""次は長い章（または本全体）の一部（パート {part_index}/{part_total}）である。このパートの要点を日本語で抽出せよ。

Book Title: {book_title}
Chapter Title: {title}

{_STYLE_RULES}

【出力】このパートの主要論点と根拠を `- **論点ラベル**: 内容` 形式で 3〜6 点。

Part Content:
{content}

Output JSON:
{{
  "partSummary": "- **論点ラベル1**: 内容\\n- **論点ラベル2**: 内容\\n- **論点ラベル3**: 内容"
}}
"""


def _merge_prompt(book_title: str, title: str, part_summaries: List[str]) -> str:
    joined = "\n\n".join(f"#### Part {i + 1}\n{p}" for i, p in enumerate(part_summaries))
    return f"""次は 1 つの章（または本全体）を {len(part_summaries)} パートに分けて抽出した要点である。これらを統合し、章全体の要約を日本語で作成せよ。

Book Title: {book_title}
Chapter Title: {title}

{_STYLE_RULES}
- パートの要点にない事実を追加しない。重複する論点は 1 つにまとめる。

【出力構造】
1. 章全体の中心主張・結論（1〜2文・常体）
2. 空行
3. 主要論点と根拠を `- **論点ラベル**: 内容` 形式で 3〜5 点

Part Summaries:
{joined}

Output JSON:
{{
  "summary": "章の中心主張・結論（1〜2文）\\n\\n- **論点ラベル1**: 内容\\n- **論点ラベル2**: 内容\\n- **論点ラベル3**: 内容"
}}
"""


def _text_field(result: Any, key: str) -> str:
    """Type-safe extraction: only str (or a list of str) counts as text."""
    if not isinstance(result, dict):
        return ""
    value = result.get(key, "")
    if isinstance(value, list):
        if not all(isinstance(v, str) for v in value):
            return ""
        value = "\n".join(value)
    if not isinstance(value, str):
        return ""
    return value.strip()


def _generate_chapter_summary(
    gemini: GeminiService,
    chapter_data: Dict,
    book_title: str,
) -> Dict[str, Any]:
    """Generates the summary for a single chapter.

    <= CHUNK_THRESHOLD_CHARS: one Gemini call.
    >  CHUNK_THRESHOLD_CHARS: split into <= MAX_CHUNKS parts, summarize each part,
       then merge the part summaries (no truncation).
    Any failure raises ChapterSummaryError (no placeholder text is returned).
    """
    content = chapter_data.get("content", "") or ""
    title = chapter_data.get("title", "Chapter")

    if len(content) <= CHUNK_THRESHOLD_CHARS:
        summary = _text_field(
            gemini.generate_content(_single_pass_prompt(book_title, title, content), max_retries=3),
            "summary",
        )
        if not summary:
            raise ChapterSummaryError(f"summary generation failed for chapter '{title}'")
        return {"title": title, "summary": summary}

    parts = split_long_text(content)
    part_summaries: List[str] = []
    for i, part in enumerate(parts, start=1):
        part_summary = _text_field(
            gemini.generate_content(_part_prompt(book_title, title, i, len(parts), part), max_retries=3),
            "partSummary",
        )
        if not part_summary:
            # Every chunk is mandatory: merging only the surviving parts would
            # silently drop part of the chapter.
            raise ChapterSummaryError(f"part {i}/{len(parts)} summary failed for chapter '{title}'")
        part_summaries.append(part_summary)

    merged = _text_field(
        gemini.generate_content(_merge_prompt(book_title, title, part_summaries), max_retries=3),
        "summary",
    )
    if not merged:
        raise ChapterSummaryError(f"merge of {len(parts)} parts failed for chapter '{title}'")
    return {"title": title, "summary": merged, "chunks": len(parts)}


def _save_chapter_result(gcs: GcsService, job_id: str, chapter_number: int, result: Dict, logger: JobLogger):
    """Saves the chapter summary result to GCS."""
    blob = gcs.bucket.blob(f"jobs/{job_id}/chapter_{chapter_number}.json")
    blob.upload_from_string(
        json.dumps(result, ensure_ascii=False, indent=2),
        content_type="application/json"
    )
    logger.logger.debug(f"Saved chapter {chapter_number} result to GCS")



