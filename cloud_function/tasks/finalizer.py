"""
Finalizer - Aggregates chapter results and produces final output.

This finalizer:
1. Checks if all chapters are processed for a given job.
2. Reads all chapter results from GCS.
3. Generates a book-level summary.
4. Creates the final Markdown file.
5. Updates the Books/Concepts indexes.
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
from services.index_service import IndexService, ConceptNormalizer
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
            metadata.get("category", "Business"),
            chapter_summaries
        )
        
        output_cfg = get_obsidian_output_config()
        enable_concept_index = output_cfg["enable_concept_index"]
        emit_wiki_links = output_cfg["emit_wiki_links"]

        # 4. Prepare and optionally normalize concepts
        final_data = _prepare_final_data(
            gcs,
            gemini,
            metadata,
            book_summary,
            chapter_summaries,
            enable_concept_index=enable_concept_index,
        )

        # 6. Generate markdown
        md_content = _format_as_markdown(
            final_data,
            metadata.get("file_id", ""),
            emit_wiki_links=emit_wiki_links,
        )

        # 7. Write to Obsidian Vault (isolated library folder)
        clean_title = re.sub(r'[\\/:*?"<>|]', '_', final_data["title"])
        books_dir = output_cfg["books_dir"].strip("/")
        md_path = f"{books_dir}/{clean_title}.md" if books_dir else f"{clean_title}.md"
        gcs_uri = gcs.write_to_obsidian_vault(md_path, md_content)
        logger.log_stage("finalization", "file_written", gcs_uri=gcs_uri)

        # 8. Update indexes
        index_service.update_books_index(
            final_data["title"],
            final_data["author"],
            final_data["suggestedSubfolder"],
            index_path=output_cfg["books_index_path"],
            books_dir=output_cfg["books_dir"],
        )
        if enable_concept_index:
            index_service.update_concepts_index(
                final_data["allKeyConcepts"],
                final_data["title"]
            )
            # 9. Flush all pending concepts/categories to GCS (batch write)
            gcs.flush_all_pending()
        
        # 10. Mark job as complete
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
                "keyConcepts": []
            })
    return results


def _generate_book_summary(
    gemini: GeminiService,
    book_title: str,
    category: str,
    chapter_summaries: List[Dict]
) -> Dict[str, Any]:
    """Generates the overall book summary from chapter summaries."""
    
    # Collect all concepts
    all_concepts = set()
    for cs in chapter_summaries:
        all_concepts.update(cs.get("keyConcepts", []))
    
    chapter_summaries_text = "\n".join([
        f"### {cs.get('title', 'Unknown')}\n{cs.get('summary', '')}"
        for cs in chapter_summaries
    ])
    
    prompt = f"""
    Based on these chapter summaries, create an overall book summary in Japanese.
    
    Book Title (Input): {book_title}
    Category (Input): {category}
    
    Note: The input "Book Title" might be in the format "Author_Title". 
    Please extract identifying information carefully.
    
    Chapter Summaries:
    {chapter_summaries_text}
    
    All Extracted Concepts: {", ".join(list(all_concepts)[:50])}
    
    Output JSON:
    {{
      "title": "Pure book title ONLY (Japanese, without author name, without .pdf)",
      "author": "Author name",
      "suggestedSubfolder": "Subcategory",
      "allKeyConcepts": ["Top 10 most important concepts"],
      "summary": "Comprehensive executive summary (400-600 characters)"
    }}
    """
    
    result = gemini.generate_content(prompt, max_retries=3)
    
    if not result:
        return {
            "title": book_title,
            "author": "Unknown",
            "suggestedSubfolder": "Other",
            "allKeyConcepts": list(all_concepts)[:10],
            "summary": "Book summary generation failed."
        }
    
    # Post-processing: If Gemini returned the same string as the input Author_Title, 
    # and we have a valid author, try to strip the author prefix strictly to be safe.
    if result.get("title") == book_title and result.get("author") and "_" in book_title:
        author_prefix = result["author"] + "_"
        if book_title.startswith(author_prefix):
            result["title"] = book_title[len(author_prefix):]
    
    return result


def _dedupe_concepts(concepts: List[Any]) -> List[str]:
    """Returns unique stripped concept strings while preserving order."""
    seen = set()
    unique: List[str] = []
    for item in concepts or []:
        text = str(item).strip()
        if text and text not in seen:
            seen.add(text)
            unique.append(text)
    return unique


def _prepare_final_data(
    gcs: GcsService,
    gemini: GeminiService,
    metadata: Dict[str, Any],
    book_summary: Dict[str, Any],
    chapter_summaries: List[Dict[str, Any]],
    enable_concept_index: bool,
) -> Dict[str, Any]:
    """Builds final book payload, normalizing concepts only when enabled."""
    if enable_concept_index:
        concept_normalizer = ConceptNormalizer(gcs, gemini)
        normalized_concepts = concept_normalizer.normalize(
            book_summary.get("allKeyConcepts", []),
            metadata.get("book_title", "Unknown"),
        )
        book_concepts = [c["normalized"] for c in normalized_concepts]
    else:
        concept_normalizer = None
        book_concepts = _dedupe_concepts(book_summary.get("allKeyConcepts", []))

    final_data = {
        "title": book_summary.get("title", metadata.get("book_title")),
        "author": book_summary.get("author", "Unknown"),
        "suggestedSubfolder": book_summary.get("suggestedSubfolder", "Other"),
        "allKeyConcepts": book_concepts,
        "summary": book_summary.get("summary", ""),
        "chapters": chapter_summaries,
    }

    for chapter in final_data["chapters"]:
        if concept_normalizer is not None:
            chapter_concepts = concept_normalizer.normalize(
                chapter.get("keyConcepts", []),
                final_data["title"],
            )
            chapter["keyConcepts"] = [c["normalized"] for c in chapter_concepts]
        else:
            chapter["keyConcepts"] = _dedupe_concepts(chapter.get("keyConcepts", []))

    return final_data


def _format_concepts(concepts: List[str], emit_wiki_links: bool) -> str:
    """Formats concepts either as Obsidian wiki links or plain text."""
    if emit_wiki_links:
        return " ".join(f"[[{c}]]" for c in concepts)
    return ", ".join(str(c) for c in concepts)


def _format_as_markdown(
    data: Dict[str, Any],
    original_file_id: str,
    emit_wiki_links: bool = False,
) -> str:
    """Formats the summary data into a Markdown string."""
    today = datetime.now().strftime('%Y-%m-%d')
    pdf_url = f"https://drive.google.com/file/d/{original_file_id}/view" if original_file_id else ""

    concepts_links = _format_concepts(data.get('allKeyConcepts', []), emit_wiki_links)

    md = f"""---
title: "{data.get('title')}"
author: "{data.get('author')}"
category: ["{data.get('suggestedSubfolder')}", "Business"]
processed_date: {today}
concepts: {json.dumps(data.get('allKeyConcepts', []), ensure_ascii=False)}
source_url: "{pdf_url}"
---

# {data.get('title')}

## Metadata
- **Author**: {data.get('author')}
- **Source**: [Original PDF]({pdf_url})
- **Topics**: {concepts_links}

## Summary
{data.get('summary')}

## Chapter Summaries
"""

    for chapter in data.get('chapters', []):
        chapter_summary = chapter.get('summary', '')

        # Handle case where summary is returned as a list
        if isinstance(chapter_summary, list):
            chapter_summary = '\n'.join(str(item) for item in chapter_summary)

        if not chapter_summary or (isinstance(chapter_summary, str) and len(chapter_summary.strip()) < 10):
            chapter_summary = "(Summary generation failed)"

        chapter_concepts = _format_concepts(chapter.get('keyConcepts', []), emit_wiki_links)
        md += f"""
### {chapter.get('title')}
{chapter_summary}

**Key Concepts**: {chapter_concepts}
"""

    return md


# _mark_job_complete is now handled by tracker.mark_completed()
