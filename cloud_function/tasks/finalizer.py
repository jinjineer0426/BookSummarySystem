"""
Finalizer - Aggregates chapter results and produces final output.

This finalizer:
1. Checks if all chapters are processed for a given job.
2. Reads all chapter results from GCS.
3. Generates a book-level summary (core thesis / routing info / unique concept cards).
4. Creates the final Markdown file.
5. Upserts the AI-routing Books Index (and the optional Concepts index).
"""
import json
import re
import os
from datetime import datetime
from typing import Dict, Any, List, Optional
import functions_framework

from config import BUCKET_NAME, get_obsidian_output_config
from services.gcs_service import GcsService
from services.gemini_service import GeminiService
from services.index_service import IndexService
from services.book_format import (
    build_book_summary_prompt,
    clean_book_title,
    format_book_markdown,
    missing_summary_fields,
    sanitize_book_summary,
)

BOOK_SUMMARY_ATTEMPTS = 3


class BookSummaryError(RuntimeError):
    """Raised when the book-level summary cannot be generated with all required fields."""
from services.logging_service import JobLogger
from services.job_tracker import JobTracker


@functions_framework.http
def finalize_book(request):
    """
    Cloud Tasks handler for finalizing a book summary.
    
    Expected payload:
    {
        "job_id": "uuid-xxx"
    }
    
    Can also be triggered by a scheduler to check for completed jobs.
    """
    try:
        request_json = request.get_json(silent=True) or {}
        job_id = request_json.get("job_id")
        
        # Initialize structured logger and job tracker
        logger = JobLogger(job_id)
        gcs = GcsService()
        tracker = JobTracker(gcs, job_id)
        
        if not job_id:
            logger.log_error("finalizer", "job_id missing in payload")
            return json.dumps({"error": "job_id required"}), 400
        
        logger.log_stage("finalization", "started")
        
        # Initialize services
        gcs = GcsService()
        gemini = GeminiService()
        index_service = IndexService(gcs, gemini)
        
        # 1. Check if all chapters are complete
        metadata = _read_job_metadata(gcs, job_id)
        if not metadata:
            return json.dumps({"error": "Job not found"}), 404
        
        total_chapters = metadata.get("total_chapters", 0)
        
        # Check completion by counting existing chapter result files
        # This avoids race conditions from concurrent metadata.json updates
        completed_count = sum(
            1 for i in range(total_chapters)
            if gcs.bucket.blob(f"jobs/{job_id}/chapter_{i}.json").exists()
        )
        
        if completed_count < total_chapters:
            return json.dumps({
                "message": f"Waiting for chapters: {completed_count}/{total_chapters} complete"
            }), 429
        
        # 2. Read all chapter results
        chapter_summaries = _read_all_chapter_results(gcs, job_id, total_chapters)
        
        # 3. Generate book-level summary
        book_summary = _generate_book_summary(
            gemini,
            metadata.get("book_title", "Unknown"),
            metadata.get("category", ""),
            chapter_summaries
        )

        output_cfg = get_obsidian_output_config()
        enable_concept_index = output_cfg["enable_concept_index"]

        # 4. Assemble final payload
        final_data = _prepare_final_data(metadata, book_summary, chapter_summaries)

        # 5. Generate markdown
        md_content = _format_as_markdown(final_data, metadata.get("file_id", ""))

        # 6. Write to Obsidian Vault (isolated library folder)
        clean_title = clean_book_title(final_data["title"])
        books_dir = output_cfg["books_dir"].strip("/")
        md_path = f"{books_dir}/{clean_title}.md" if books_dir else f"{clean_title}.md"
        gcs_uri = gcs.write_to_obsidian_vault(md_path, md_content)
        logger.log_stage("finalization", "file_written", gcs_uri=gcs_uri)

        # 7. Upsert AI-routing Books Index
        index_service.update_books_index(
            final_data["title"],
            final_data["author"],
            final_data["category"],
            index_path=output_cfg["books_index_path"],
            books_dir=output_cfg["books_dir"],
            core_thesis=final_data["coreThesis"],
            when_to_use=final_data["whenToUse"],
            clean_title=clean_title,
        )
        if enable_concept_index:
            # Optional legacy concept index, now fed only by curated unique concepts.
            index_service.update_concepts_index(
                [c["name"] for c in final_data["uniqueConcepts"]],
                final_data["title"]
            )
            gcs.flush_all_pending()
        
        # 8. Mark job as complete
        tracker.mark_completed(gcs_uri)
        logger.log_stage("finalization", "completed")
        
        return json.dumps({
            "status": "success",
            "gcs_uri": gcs_uri,
            "title": final_data["title"]
        }), 200
        
    except Exception as e:
        if 'logger' in locals() and logger:
            logger.log_error("finalizer", str(e))
        if 'tracker' in locals() and tracker:
            tracker.mark_failed(str(e), "finalization")
        import traceback
        traceback.print_exc()
        return json.dumps({"error": str(e)}), 500


def _read_job_metadata(gcs: GcsService, job_id: str) -> Optional[Dict]:
    """Reads job metadata from GCS."""
    blob = gcs.bucket.blob(f"jobs/{job_id}/metadata.json")
    if not blob.exists():
        return None
    return json.loads(blob.download_as_text())


def _read_all_chapter_results(gcs: GcsService, job_id: str, total_chapters: int) -> List[Dict]:
    """Reads all chapter result files from GCS."""
    results = []
    for i in range(total_chapters):
        blob = gcs.bucket.blob(f"jobs/{job_id}/chapter_{i}.json")
        if blob.exists():
            results.append(json.loads(blob.download_as_text()))
        else:
            results.append({
                "title": f"Chapter {i}",
                "summary": "(Result not found)",
            })
    return results


def _generate_book_summary(
    gemini: GeminiService,
    book_title: str,
    category: str,
    chapter_summaries: List[Dict]
) -> Dict[str, Any]:
    """Generates the book-level summary JSON (案B) from chapter summaries."""
    chapter_summaries_text = "\n\n".join(
        f"### {cs.get('title', 'Unknown')}\n{cs.get('summary', '')}"
        for cs in chapter_summaries
    )
    prompt = build_book_summary_prompt(book_title, category, chapter_summaries_text)

    last_problem = "no response"
    for attempt in range(1, BOOK_SUMMARY_ATTEMPTS + 1):
        result = gemini.generate_content(prompt, max_retries=3)
        if not isinstance(result, dict):
            last_problem = f"invalid response type: {type(result).__name__}"
            print(f"Book summary attempt {attempt}: {last_problem}")
            continue

        # If Gemini echoed the "Author_Title" input, strip the author prefix.
        author = result.get("author")
        if result.get("title") == book_title and isinstance(author, str) and author and "_" in book_title:
            author_prefix = f"{author}_"
            if book_title.startswith(author_prefix):
                result["title"] = book_title[len(author_prefix):]

        summary = sanitize_book_summary(result, input_title=book_title, input_category=category)
        missing = missing_summary_fields(summary)
        if not missing:
            return summary
        last_problem = f"missing required fields: {', '.join(missing)}"
        print(f"Book summary attempt {attempt}: {last_problem}")

    # Raise so the finalizer returns 500 and Cloud Tasks retries instead of
    # publishing a book file with an empty Summary.
    raise BookSummaryError(f"Book summary generation failed after {BOOK_SUMMARY_ATTEMPTS} attempts ({last_problem})")


def _prepare_final_data(
    metadata: Dict[str, Any],
    book_summary: Dict[str, Any],
    chapter_summaries: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Builds the final book payload (no per-chapter keyword lists)."""
    data = dict(book_summary)
    data["title"] = book_summary.get("title") or metadata.get("book_title", "Untitled")
    data["chapters"] = [
        {"title": ch.get("title", "Chapter"), "summary": ch.get("summary", "")}
        for ch in chapter_summaries
    ]
    return data


def _format_as_markdown(data: Dict[str, Any], original_file_id: str) -> str:
    """Formats the summary data into the canonical book Markdown."""
    pdf_url = f"https://drive.google.com/file/d/{original_file_id}/view" if original_file_id else ""
    return format_book_markdown(
        data,
        processed_date=datetime.now().strftime('%Y-%m-%d'),
        source_url=pdf_url,
    )
