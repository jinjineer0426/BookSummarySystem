"""
Main Entry Point - Orchestrator for Book Summary System.

This module provides HTTP endpoints for:
1. process_book - Main orchestrator that downloads PDF, splits into chapters, and enqueues tasks.
2. process_chapter - Worker for individual chapter processing (from chapter_worker).
3. finalize_book - Aggregates chapter results (from finalizer).
4. process_gcs_inbox - Processes clips from Obsidian inbox.

Architecture:
- Orchestrator receives file_id, downloads PDF, splits into chapters.
- Each chapter is enqueued to Cloud Tasks with 60s delay between tasks.
- Workers process individual chapters and save results to GCS.
- Finalizer aggregates results and produces the final Markdown.
"""
import json
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Any

import functions_framework
import google.auth
import sys
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from config import (
    PROJECT_ID, BUCKET_NAME, OBSIDIAN_BUCKET_NAME,
    REGION, QUEUE_NAME, FUNCTION_URL, GEMINI_API_KEY,
    get_obsidian_output_config
)
from services.pdf_processor import PdfProcessor
from services.gcs_service import GcsService
from services.gemini_service import GeminiService
from services.index_service import IndexService, ConceptNormalizer
from services.analysis_service import AnalysisService
from services.logging_service import JobLogger, get_logger, set_global_job_id
from services.job_tracker import JobTracker

# Import task handlers for routing
from tasks.chapter_worker import process_chapter
from tasks.finalizer import finalize_book

print("DEBUG: main.py - all modules imported successfully", file=sys.stderr)


# ... imports ...

@functions_framework.http
def main_http_entry(request):
    """
    Main HTTP entry point that routes requests based on path.
    Enables Single-Function deployment for multiple handlers.
    """
    path = request.path
    print(f"Routing request: method={request.method}, path={path}, args={request.args}")
    
    if path == "/" or path.endswith("/process_book"):
        return process_book(request)
    elif path.endswith("/prepare_book"):
        data = request.get_json(silent=True) or {}
        set_global_job_id(data.get('job_id'))
        return prepare_book(request)
    elif path.endswith("/process_chapter"):
        data = request.get_json(silent=True) or {}
        set_global_job_id(data.get('job_id'))
        return process_chapter(request)
    elif path.endswith("/finalize_book"):
        data = request.get_json(silent=True) or {}
        set_global_job_id(data.get('job_id'))
        return finalize_book(request)
    elif path.endswith("/process_gcs_inbox"):
        return process_gcs_inbox(request)
    elif path.endswith("/analyze_concepts"):
        return analyze_concepts(request)
    elif path.endswith("/cleanup_jobs"):
        return cleanup_jobs(request)
    else:
        return json.dumps({"error": f"Path {path} not found"}), 404

def _is_valid_drive_file_id(file_id: str) -> bool:
    """
    Validates Google Drive File ID format.
    Typically ~33-44 characters, alphanumeric with underscores and hyphens.
    """
    if not file_id or len(file_id) < 20:
        return False
    if file_id.startswith("test_"):
        return False
    # Google Drive IDs usually match this pattern
    return bool(re.match(r'^[a-zA-Z0-9_-]+$', file_id))

def _create_cloud_task(
    gcs: GcsService,
    queue_path: str,
    handler_url: str,
    payload: dict,
    delay_seconds: int = 0
):
    """Creates a Cloud Task to call the specified handler."""
    from google.cloud import tasks_v2
    from google.protobuf import timestamp_pb2
    import datetime as dt
    
    client = tasks_v2.CloudTasksClient()
    
    task = {
        "http_request": {
            "http_method": tasks_v2.HttpMethod.POST,
            "url": handler_url,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps(payload).encode(),
            "oidc_token": {
                "service_account_email": f"{PROJECT_ID}@appspot.gserviceaccount.com"
            }
        }
    }
    
    if delay_seconds > 0:
        d = dt.datetime.utcnow() + dt.timedelta(seconds=delay_seconds)
        timestamp = timestamp_pb2.Timestamp()
        timestamp.FromDatetime(d)
        task["schedule_time"] = timestamp
    
    response = client.create_task(parent=queue_path, task=task)
    get_logger().debug(f"Created task: {response.name}")
    return response.name


@functions_framework.http
def process_book(request):
    """
    Cloud Function Entry Point - Initial Receiver.
    
    1. Receives file_id and category from GAS.
    2. Generates job_id.
    3. Enqueues a 'prepare_book' task to do the heavy lifting.
    4. Returns immediately to GAS.
    """
    from services.logging_service import StructuredLogger
    
    logger = StructuredLogger()
    
    try:
        request_json = request.get_json(silent=True)
        if not request_json or 'file_id' not in request_json:
            logger.error("Invalid request", error="file_id required")
            return json.dumps({'error': 'file_id required'}), 400
        
        file_id = request_json['file_id']
        category = request_json.get('category', 'Business')
        
        if not _is_valid_drive_file_id(file_id):
            logger.error("Invalid file_id format", file_id=file_id)
            return json.dumps({'error': f'Invalid file_id format: {file_id}'}), 400
        job_id = str(uuid.uuid4())
        
        set_global_job_id(job_id)
        logger = JobLogger(job_id)
        
        logger.info("New book processing request", 
                   file_id=file_id, category=category)
        
        # Enqueue preparation task
        gcs = GcsService()
        queue_path = f"projects/{PROJECT_ID}/locations/{REGION}/queues/{QUEUE_NAME}"
        prepare_url = f"{FUNCTION_URL}/prepare_book"
        
        _create_cloud_task(
            gcs, queue_path, prepare_url,
            {"file_id": file_id, "category": category, "job_id": job_id}
        )
        
        logger.info("Book processing accepted", job_id=job_id, status="queued")
        
        return json.dumps({
            'status': 'accepted',
            'job_id': job_id,
            'message': 'Book processing started in background'
        }), 200
        
    except Exception as e:
        logger.error("Error in process_book", error=str(e))
        return json.dumps({'error': str(e)}), 500

@functions_framework.http
def prepare_book(request):
    """
    Cloud Task Handler - Heavy Lifting.
    1. Downloads PDF.
    2. TOC Extraction (Vision AI) & Regex Splitting.
    3. Saves chapters & Metadata.
    4. Enqueues individual chapter tasks.
    """
    from services.logging_service import JobLogger
    from services.job_tracker import JobTracker
    
    job_id = None
    logger = None
    
    try:
        data = request.get_json(silent=True)
        file_id = data.get('file_id')
        category = data.get('category')
        job_id = data.get('job_id')
        
        # Initialize structured logger and job tracker
        set_global_job_id(job_id)
        logger = JobLogger(job_id)
        logger.log_stage("prepare_book", "started", file_id=file_id, category=category)
        
        gcs = GcsService()
        tracker = JobTracker(gcs, job_id)
        tracker.update_status("processing", {"stage": "initialization"})
        
        pdf_processor = PdfProcessor()
        gemini = GeminiService()
        
        creds, _ = google.auth.default(scopes=['https://www.googleapis.com/auth/drive.readonly'])
        drive_service = build('drive', 'v3', credentials=creds)
        
        try:
            file_metadata = drive_service.files().get(fileId=file_id).execute()
        except HttpError as e:
            if e.resp.status == 404:
                error_msg = f"File not found in Google Drive: {file_id}"
                logger.error(error_msg)
                tracker.mark_failed(error_msg, "file_not_found")
                # Return 200 to stop Cloud Tasks from retrying a permanent failure
                return json.dumps({'error': error_msg}), 200
            raise
            
        file_name = file_metadata.get('name', 'Untitled')
        if file_name.lower().endswith('.pdf'):
            file_name = file_name[:-4]
        
        logger.log_stage("download", "started", file_name=file_name)
        pdf_path = pdf_processor.download_file_to_temp(drive_service, file_id, file_name)
        logger.log_stage("download", "completed")
        
        try:
            # 1. Extraction (TOC Priority with Retry)
            logger.log_stage("toc_extraction", "attempt_1")
            tracker.update_status("processing", {"stage": "toc_extraction"})
            
            toc_data = pdf_processor.extract_toc_with_ai(pdf_path, gemini, gcs, job_id)
            toc_chapters = []
            if toc_data and toc_data.get("chapters_in_this_volume"):
                toc_chapters = pdf_processor.extract_chapters_from_toc(pdf_path, toc_data)
            
            # Retry TOC if less than 2 chapters found
            if len(toc_chapters) < 2:
                logger.log_stage("toc_extraction", "retry", chapters_found=len(toc_chapters))
                toc_data_retry = pdf_processor.extract_toc_with_ai(pdf_path, gemini, gcs, job_id, override_end_page=50)
                if toc_data_retry and toc_data_retry.get("chapters_in_this_volume"):
                    toc_chapters_retry = pdf_processor.extract_chapters_from_toc(pdf_path, toc_data_retry)
                    if len(toc_chapters_retry) >= 2:
                        logger.log_stage("toc_extraction", "retry_success", chapters_found=len(toc_chapters_retry))
                        toc_chapters = toc_chapters_retry
            
            # 2. Decision Logic
            if len(toc_chapters) >= 2:
                logger.log_stage("chapter_extraction", "using_toc", chapter_count=len(toc_chapters))
                chapters = toc_chapters
            else:
                # TOC failed or insufficient structure. Try Regex.
                logger.log_stage("chapter_extraction", "fallback_regex")
                text = pdf_processor.extract_text_from_pdf_file(pdf_path)
                regex_chapters = pdf_processor.split_into_chapters(text)
                
                if len(regex_chapters) > 100:
                    error_msg = f"Regex runaway detected: {len(regex_chapters)} potential chapters found (limit 100). Aborting."
                    logger.log_error("chapter_extraction", error_msg, chapter_count=len(regex_chapters))
                    tracker.mark_failed(error_msg, "regex_runaway")
                    pdf_processor._save_toc_error(gcs, job_id, {"stage": "regex", "error": error_msg})
                    raise Exception(error_msg)
                
                if len(regex_chapters) >= 2:
                    logger.log_stage("chapter_extraction", "using_regex", chapter_count=len(regex_chapters))
                    chapters = regex_chapters
                else:
                    # Final fallback: use whatever TOC found (even 1 chapter), or full text
                    if len(toc_chapters) > 0:
                        logger.log_stage("chapter_extraction", "fallback_single_toc")
                        chapters = toc_chapters
                    else:
                        logger.log_stage("chapter_extraction", "fallback_full_text")
                        chapters = [{"title": "Full Text", "content": text}]
            
            # 2. Setup Job in GCS
            output_cfg = get_obsidian_output_config()
            master_concepts = (
                list(gcs.get_concepts().get("concepts", {}).keys())
                if output_cfg["enable_concept_index"]
                else []
            )
            
            job_metadata = {
                "job_id": job_id, "file_id": file_id, "book_title": file_name,
                "category": category, "total_chapters": len(chapters),
                "completed_chapters": [], "status": "processing",
                "created_at": datetime.now().isoformat()
            }
            if len(chapters) == 1:
                job_metadata["detection_warning"] = "only_1_chapter_detected"
            
            gcs.bucket.blob(f"jobs/{job_id}/metadata.json").upload_from_string(
                json.dumps(job_metadata, ensure_ascii=False, indent=2),
                content_type="application/json"
            )
            gcs.bucket.blob(f"jobs/{job_id}/input_chapters.json").upload_from_string(
                json.dumps(chapters, ensure_ascii=False),
                content_type="application/json"
            )
            
            # 3. Enqueue Workers
            queue_path = f"projects/{PROJECT_ID}/locations/{REGION}/queues/{QUEUE_NAME}"
            chapter_url = f"{FUNCTION_URL}/process_chapter"
            final_url = f"{FUNCTION_URL}/finalize_book"
            
            for i, chapter in enumerate(chapters):
                _create_cloud_task(gcs, queue_path, chapter_url, {
                    "job_id": job_id, "chapter_number": i,
                    "book_title": file_name, "existing_concepts": master_concepts[:100]
                }, delay_seconds=i * 60)
            
            _create_cloud_task(gcs, queue_path, final_url, {"job_id": job_id}, 
                               delay_seconds=len(chapters) * 60 + 120)
            
            logger.log_stage("prepare_book", "completed", chapter_count=len(chapters))
            logger.log_metric("chapters_enqueued", len(chapters))
            tracker.mark_queued(len(chapters))
            return "OK", 200
            
        finally:
            if pdf_path and os.path.exists(pdf_path):
                os.remove(pdf_path)
                logger.logger.debug("Cleaned up temp PDF file")
    except Exception as e:
        if logger:
            logger.log_error("prepare_book", str(e))
        if job_id:
            try:
                tracker = JobTracker(GcsService(), job_id)
                tracker.mark_failed(str(e), "prepare_book")
            except:
                pass
        import traceback
        traceback.print_exc()
        return f"Error: {e}", 500



# === Clip Processing (unchanged from original) ===

@functions_framework.http
def process_gcs_inbox(request):
    """
    Scans 00_Inbox in GCS and processes new clips.
    """
    try:
        output_cfg = get_obsidian_output_config()
        if not output_cfg["enable_inbox_processing"]:
            return json.dumps({
                "status": "disabled",
                "message": "GCS inbox processing is disabled by config",
            }), 200, {"Content-Type": "application/json; charset=utf-8"}

        gcs = GcsService()
        gemini = GeminiService()
        concept_normalizer = ConceptNormalizer(gcs, gemini)
        
        blobs = list(gcs.obsidian_bucket.list_blobs(prefix="00_Inbox/"))
        
        processed_count = 0
        
        for blob in blobs:
            if not blob.name.endswith(".md"):
                continue
                
            content = blob.download_as_text()
            filename = os.path.basename(blob.name)
            
            # Check if already processed
            if "## Auto-Generated Links" in content:
                continue
            
            # Process clip
            enhanced, concepts = _process_clip(gemini, concept_normalizer, content, filename)
            
            if enhanced:
                blob.upload_from_string(enhanced.encode('utf-8'), content_type='text/markdown')
                print(f"Processed: {blob.name}")
                
                # Update index
                index_service = IndexService(gcs, gemini)
                index_service.update_concepts_index(concepts, filename.replace(".md", ""))
                
                processed_count += 1
                
        return json.dumps({"status": "success", "processed": processed_count}), 200
        
    except Exception as e:
        import traceback
        traceback.print_exc()
        return json.dumps({"error": str(e)}), 500


def _process_clip(gemini: GeminiService, normalizer: ConceptNormalizer, content: str, filename: str):
    """Process a single clip content."""
    title = filename.replace(".md", "")
    
    prompt = f"""
    Analyze this web article clip and extract key concepts.
    
    Title: {title}
    Content: {content[:10000]}
    
    Output JSON:
    {{"summary": "3-line summary in Japanese", "concepts": ["C1", "C2"], "category": "Business"}}
    """
    
    try:
        data = gemini.generate_content(prompt)
        if not data:
            return None, []
        
        normalized = normalizer.normalize(data.get("concepts", []), title)
        concept_names = [c["normalized"] for c in normalized]
        
        links = f"""

---

## Auto-Generated Links

### Summary
{data.get("summary", "")}

### Key Concepts
"""
        for c in concept_names:
            links += f"- [[{c}]]\n"
        
        return content + links, concept_names
        
    except Exception as e:
        print(f"Error processing clip {filename}: {e}")
        return None, []


@functions_framework.http
def analyze_concepts(request):
    """
    Analyzes the Concepts Index and returns a report.
    
    Triggered by GAS weekly job.
    Returns: JSON report with hub concepts, duplicates, etc.
    """
    try:
        output_cfg = get_obsidian_output_config()
        if not output_cfg["enable_weekly_report"]:
            return json.dumps({
                "status": "disabled",
                "message": "Weekly concepts report is disabled by config",
            }), 200, {"Content-Type": "application/json; charset=utf-8"}

        gcs = GcsService()
        analyzer = AnalysisService(gcs)
        
        result = analyzer.publish_weekly_report()
        
        return json.dumps(result, ensure_ascii=False), 200, {"Content-Type": "application/json; charset=utf-8"}
        
    except Exception as e:
        print(f"Error in analyze_concepts: {e}")
        import traceback
        traceback.print_exc()
        return json.dumps({"status": "error", "message": str(e)}), 500


@functions_framework.http
def cleanup_jobs(request):
    """
    Cleans up old job folders from GCS.
    - Completed jobs: deleted after 7 days
    - Failed jobs: deleted after 3 days
    """
    try:
        gcs = GcsService()
        bucket = gcs.bucket
        
        # List all objects in jobs/
        blobs = list(bucket.list_blobs(prefix="jobs/"))
        
        # Group by jobId
        jobs = {}
        for blob in blobs:
            parts = blob.name.split("/")
            if len(parts) >= 2 and parts[1]:
                job_id = parts[1]
                if job_id not in jobs:
                    jobs[job_id] = []
                jobs[job_id].append(blob)
        
        now = datetime.now(timezone.utc)
        deleted_count = 0
        
        for job_id, job_blobs in jobs.items():
            # Try to get metadata.json
            metadata_blob = next((b for b in job_blobs if b.name.endswith("metadata.json")), None)
            status_blob = next((b for b in job_blobs if b.name.endswith("status.json")), None)
            
            if not metadata_blob:
                continue
                
            try:
                metadata = json.loads(metadata_blob.download_as_text())
                status_data = None
                if status_blob:
                    status_data = json.loads(status_blob.download_as_text())
                
                # Determine status
                effective_status = (status_data.get("status") if status_data and status_data.get("status") 
                                 else metadata.get("status", "unknown"))
                
                # Determine last update time
                updated_at_str = (status_data.get("updated_at") if status_data and status_data.get("updated_at")
                                 else metadata.get("completed_at") or metadata.get("created_at"))
                
                if not updated_at_str:
                    continue
                
                # Parse datetime (handling ISO format)
                # handle formats like 2023-10-27T10:00:00Z or 2023-10-27T10:00:00.000000
                if updated_at_str.endswith('Z'):
                    updated_at_str = updated_at_str[:-1] + '+00:00'
                
                updated_at = datetime.fromisoformat(updated_at_str)
                if updated_at.tzinfo is None:
                    updated_at = updated_at.replace(tzinfo=timezone.utc)
                
                days_since_update = (now - updated_at).days
                
                should_delete = False
                if effective_status in ['complete', 'completed', 'success'] and days_since_update > 7:
                    should_delete = True
                elif effective_status == 'failed' and days_since_update > 3:
                    should_delete = True
                
                if should_delete:
                    # Delete all blobs in this job folder
                    for blob in job_blobs:
                        blob.delete()
                    deleted_count += 1
                    print(f"Deleted job folder: {job_id} ({effective_status}, {days_since_update} days old)")
                    
            except Exception as e:
                print(f"Error checking job {job_id}: {e}")
                
        return json.dumps({"status": "success", "deleted_jobs": deleted_count}), 200
        
    except Exception as e:
        print(f"Error in cleanup_jobs: {e}")
        import traceback
        traceback.print_exc()
        return json.dumps({"status": "error", "message": str(e)}), 500


# Entry point alias for Cloud Functions
router = main_http_entry
