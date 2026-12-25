import re
import os
import json
import pypdf
import fitz  # PyMuPDF
import base64
import sys
from typing import List, Dict, Any, Optional, Tuple
from googleapiclient.http import MediaIoBaseDownload
from config import TOC_EXTRACTION_MODEL, TOC_IMAGE_DPI, TOC_SCAN_START_PAGE, TOC_SCAN_END_PAGE
from services.logging_service import get_logger


SECTION_CHAPTER = "chapter"
SECTION_FRONT = "front_matter"
SECTION_BACK = "back_matter"

_FRONT_MATTER_RE = re.compile(
    r"^(表紙|はじめに|まえがき|序文|序言|緒言|目次|推薦の言葉|推薦文|本書の(読み方|使い方|構成)|"
    r"preface|foreword|introduction to the .* edition|contents|table of contents|prologue)\s*$",
    re.IGNORECASE,
)
_BACK_MATTER_RE = re.compile(
    r"^(謝辞|おわりに|あとがき|訳者あとがき|解説|監訳者あとがき|監修者あとがき|参考文献|引用文献|文献|注|原注|訳注|"
    r"索引|著者紹介|著者略歴|訳者紹介|監訳者紹介|奥付|出典|付録|"
    r"acknowledg(e)?ments?|afterword|epilogue|bibliography|references|notes|index|about the authors?)\s*$",
    re.IGNORECASE,
)


def _classify_section(entry: Dict[str, Any]) -> str:
    """Returns chapter / front_matter / back_matter (model label first, title heuristic second)."""
    raw = str(entry.get("section_type") or "").strip().lower()
    if raw in (SECTION_CHAPTER, SECTION_FRONT, SECTION_BACK):
        return raw
    if raw in ("front", "frontmatter"):
        return SECTION_FRONT
    if raw in ("back", "backmatter"):
        return SECTION_BACK
    title = re.sub(r"\s+", "", str(entry.get("title") or ""))
    number = re.sub(r"\s+", "", str(entry.get("number") or ""))
    label = title or number
    # Numbered items (第N章 / Chapter N) are always body chapters.
    if re.match(r"^(第.+[章部編]|chapter|ch\.?\d|\d)", number, re.IGNORECASE):
        return SECTION_CHAPTER
    if _FRONT_MATTER_RE.match(label):
        return SECTION_FRONT
    if _BACK_MATTER_RE.match(label):
        return SECTION_BACK
    return SECTION_CHAPTER


def resolve_toc_page_ranges(entries: List[Dict[str, Any]], total_pages: int) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Computes each TOC item's page range using ALL items, then keeps only body chapters.

    1. Every item (front matter, chapters, back matter) gets an integer start page.
    2. End page = (start page of the next item with a strictly larger start) - 1,
       so the last chapter stops right before あとがき/参考文献/索引 instead of running
       to the end of the PDF. Items sharing a start page never get inverted ranges.
    3. Only `chapter` items are returned.
    """
    info: Dict[str, Any] = {"dropped_invalid": 0, "excluded": [], "last_chapter_runs_to_end": False}
    items: List[Dict[str, Any]] = []
    for order, raw in enumerate(entries or []):
        if not isinstance(raw, dict):
            info["dropped_invalid"] += 1
            continue
        item = dict(raw)
        start = item.get("content_start_page")
        if isinstance(start, str):
            digits = re.sub(r"\D", "", start)
            start = int(digits) if digits else None
        if isinstance(start, bool) or not isinstance(start, int) or start < 1 or start > total_pages:
            info["dropped_invalid"] += 1
            continue
        item["content_start_page"] = start
        item["section_type"] = _classify_section(item)
        item["_order"] = order
        items.append(item)

    items.sort(key=lambda x: (x["content_start_page"], x["_order"]))
    starts = [it["content_start_page"] for it in items]
    for i, item in enumerate(items):
        start = item["content_start_page"]
        next_start = next((s for s in starts[i + 1:] if s > start), None)
        end = (next_start - 1) if next_start is not None else total_pages
        item["content_end_page"] = max(start, min(end, total_pages))

    chapters = []
    for item in items:
        item.pop("_order", None)
        if item["section_type"] == SECTION_CHAPTER:
            chapters.append(item)
        else:
            info["excluded"].append({"title": item.get("title"), "section_type": item["section_type"],
                                     "pages": [item["content_start_page"], item["content_end_page"]]})

    if chapters and chapters[-1] is items[-1] and len(chapters) >= 3:
        spans = sorted(c["content_end_page"] - c["content_start_page"] + 1 for c in chapters[:-1])
        median = spans[len(spans) // 2]
        last_span = chapters[-1]["content_end_page"] - chapters[-1]["content_start_page"] + 1
        if last_span > max(3 * median, median + 40):
            # No back matter detected after the last chapter: it may include the
            # afterword/references. Flag it (we do not cut text we cannot classify).
            info["last_chapter_runs_to_end"] = True
    return chapters, info


class PdfProcessor:
    def download_file_to_temp(self, drive_service, file_id: str, file_name: str) -> str:
        """Downloads file content from Google Drive to a temporary file."""
        logger = get_logger()
        logger.info(f"Starting download for {file_name} ({file_id})")
        request = drive_service.files().get_media(fileId=file_id)
        
        # Use a temp file path - simpler than NamedTemporaryFile for windows/unix compat in cloud run
        temp_path = f"/tmp/{file_id}.pdf"
        
        with open(temp_path, "wb") as fh:
            downloader = MediaIoBaseDownload(fh, request)
            done = False
            while done is False:
                status, done = downloader.next_chunk()
                if status:
                    logger.debug(f"Download progress: {int(status.progress() * 100)}%")
                    
        logger.info(f"Download complete: {temp_path}")
        return temp_path

    def extract_text_from_pdf_file(self, pdf_path: str) -> str:
        """Extracts text from PDF file path using pypdf (Pure Python)."""
        logger = get_logger()
        logger.info(f"Extracting text from: {pdf_path}")
        reader = pypdf.PdfReader(pdf_path)
        text_parts = []
        
        # pypdf might be slower but safer from segfaults
        for i, page in enumerate(reader.pages):
            try:
                text = page.extract_text()
                if text:
                    text_parts.append(text)
            except Exception as e:
                logger.warning(f"Failed to extract text from page {i}: {e}")
                
        full_text = "".join(text_parts)
        
        # Clean OCR noise
        full_text = self.clean_extracted_text(full_text)
        
        logger.info(f"Text extraction complete. Length: {len(full_text)} chars")
        return full_text

    def clean_extracted_text(self, text: str) -> str:
        """
        Removes OCR noise from extracted PDF text.
        - Repeated symbols (:::, !!!, ..., etc.)
        - Stray I/i/l characters that are OCR artifacts
        - Extra whitespace
        """
        # Remove sequences of 3+ repeated punctuation/symbols
        # Matches patterns like :::, !!!, ..., ;;;, ：：：, など
        text = re.sub(r'[：:；;！!．.…‐\-ｉｌI]{3,}', ' ', text)
        
        # Remove isolated single I/i/l surrounded by spaces or punctuation (OCR artifacts)
        text = re.sub(r'(?<=[：:；;！!．.\s])[IiｉｌＩ](?=[：:；;！!．.\s])', '', text)
        
        # Collapse multiple spaces/newlines into single space
        text = re.sub(r'[ \t]+', ' ', text)
        text = re.sub(r'\n{3,}', '\n\n', text)
        
        return text.strip()

    def split_into_chapters(self, text: str) -> List[Dict[str, str]]:
        """
        Splits text into chapters/parts with improved pattern matching.
        Handles multiple formats: Chapter X, 第X章, Part X, PART X, 第X部, パートX, etc.
        Includes fallback logic when initial detection fails.
        """
        # Primary pattern - strict matching with separators
        # Matches: 第1部, 第一章, Chapter 1, Part I, etc.
        # Changed to Positive Lookahead (?=[\s　\n\r:：\.．]) to REQUIRE a separator after the logic type.
        # This excludes "第三部隊" (followed by 隊), "第一部は" (followed by は), etc.
        primary_pattern = r'(?:^|[\n\r]+)\s*(?:第\s*([0-9０-９一二三四五六七八九十百壱弐参]+)\s*[部章編節](?=[\s　\n\r:：\.．])|(?:Chapter|CHAPTER|Part|PART|パート)\s*([0-9０-９IVXivx]+))[　\s:：\-−—.．]*([^\n\r]{0,80})'
        
        matches = list(re.finditer(primary_pattern, text, re.IGNORECASE))
        logger = get_logger()
        logger.debug(f"Chapter detection (primary): Found {len(matches)} chapters/parts")
        for m in matches[:10]:  # Log first 10 matches
            logger.debug(f"  - Detected: {m.group(0).strip()[:60]}...")
        
        # Fallback: If only 0-1 chapters detected, try more lenient pattern
        if len(matches) <= 1:
            logger.warning("Only 0-1 chapters detected. Trying fallback pattern...")
            # More lenient pattern - just looks for 第X部 or 第X章 anywhere
            # Added Positive Lookahead here too
            fallback_pattern = r'第\s*[0-9０-９一二三四五六七八九十壱弐参]+\s*[部章](?=[\s　\n\r:：\.．])'
            fallback_positions = [(m.start(), m.group()) for m in re.finditer(fallback_pattern, text)]
            logger.debug(f"  Fallback pattern found {len(fallback_positions)} matches")
            
            if len(fallback_positions) > len(matches):
                # Use fallback matches to split the text
                chapters = []
                for i, (pos, title) in enumerate(fallback_positions):
                    start = pos + len(title)
                    end = fallback_positions[i+1][0] if i + 1 < len(fallback_positions) else len(text)
                    content = text[start:end].strip()
                    # Get a better title by looking ahead a bit
                    title_extended = self._clean_chapter_title(
                        text[pos:min(pos+100, len(text))].split('\n')[0].strip()
                    )
                    if content:
                        chapters.append({"title": title_extended, "content": content})
                        logger.debug(f"  [Fallback] Chapter '{title_extended[:40]}...' has {len(content)} chars")
                
                if chapters:
                    return chapters
        
        # Process primary matches
        chapters = []
        if not matches:
            logger.warning("No chapters detected, treating entire text as one chapter")
            chapters.append({"title": "Full Text", "content": text})
            return chapters

        for i in range(len(matches)):
            start = matches[i].end()
            end = matches[i+1].start() if i + 1 < len(matches) else len(text)
            title = self._clean_chapter_title(matches[i].group(0).strip())
            content = text[start:end].strip()
            if content:
                chapters.append({"title": title, "content": content})
                logger.debug(f"  Chapter '{title[:40]}...' has {len(content)} chars")
        
        # Runaway detection and deduplication
        if len(chapters) > 30:
            logger.warning(f"Potentially too many chapters detected: {len(chapters)}")
            unique_ch_nums = set(self._normalize_chapter_number(ch['title']) for ch in chapters)
            unique_ch_nums.discard(None)
            
            duplication_rate = 1 - (len(unique_ch_nums) / len(chapters)) if chapters else 0
            logger.debug(f"Unique chapter numbers: {len(unique_ch_nums)}, Duplication rate: {duplication_rate:.2%}")
            
            if duplication_rate > 0.5:
                logger.warning(f"High duplication detected ({duplication_rate:.2%}). Applying deduplication...")
                chapters = self._deduplicate_chapters(chapters)
                logger.info(f"After deduplication: {len(chapters)} chapters")
                
        return chapters
    
    def _normalize_chapter_number(self, title: str) -> Optional[str]:
        """
        章番号部分のみを正規化して抽出。
        OCRノイズ（〃、″など）を除去し、全角→半角変換。
        """
        import unicodedata
        
        # 全角→半角、OCRノイズ除去
        title = unicodedata.normalize('NFKC', title)
        title = re.sub(r'[〃″′"｜]', '', title)
        
        # 第X章、第X部などを抽出
        m = re.search(r'第\s*(\d+)\s*[章部編節]', title)
        if m:
            return f"第{m.group(1)}章"
        
        # Chapter X, Part X などを抽出
        m = re.search(r'(?:Chapter|Part|PART|パート)\s*(\d+)', title, re.IGNORECASE)
        if m:
            return f"Chapter{m.group(1)}"
            
        return None
    
    def _deduplicate_chapters(self, chapters: List[Dict[str, str]]) -> List[Dict[str, str]]:
        """
        同一章の重複を除去し、最も長いコンテンツを採用。
        章番号（第X章）のみで判定し、OCRノイズを無視。
        """
        logger = get_logger()
        seen = {}  # chapter_number -> (index, content_length, chapter_dict)
        result = []
        
        for ch in chapters:
            ch_num = self._normalize_chapter_number(ch['title'])
            if ch_num:
                if ch_num in seen:
                    # 既存より長いコンテンツなら置換
                    old_idx, old_len, old_ch = seen[ch_num]
                    if len(ch['content']) > old_len:
                        result[old_idx] = ch
                        seen[ch_num] = (old_idx, len(ch['content']), ch)
                        logger.debug(f"  Replaced duplicate {ch_num}: {old_len} -> {len(ch['content'])} chars")
                else:
                    seen[ch_num] = (len(result), len(ch['content']), ch)
                    result.append(ch)
            else:
                # 章番号が抽出できないものはそのまま追加
                result.append(ch)
                
        return result
    
    def _clean_chapter_title(self, title: str) -> str:
        """章タイトルからOCRノイズを除去"""
        import unicodedata
        import re
        
        # 全角→半角正規化
        title = unicodedata.normalize('NFKC', title)
        
        # ゴミパターン除去
        patterns = [
            (r'Contents$', ''),           # 末尾の "Contents"
            (r'目次$', ''),               # 末尾の "目次"
            (r'\d{3,}第', ' 第'),         # ページ番号+「第」
            (r'[\'\"''""`|]', ''),        # 引用符・パイプ
            (r'^\s*[：:]+\s*', ''),       # 先頭コロン
            (r'\s{2,}', ' '),             # 連続空白
            (r'[■□◆◇●○]+', ''),         # OCR記号ノイズ
        ]
        
        for pattern, replacement in patterns:
            title = re.sub(pattern, replacement, title)
        
        # 長すぎるタイトルを切り詰め（80文字まで）
        if len(title) > 80:
            # 最初の句読点で切る
            for sep in ['。', '、', ' ', '　']:
                idx = title.find(sep)
                if 10 < idx < 80:
                    title = title[:idx]
                    break
            else:
                title = title[:80]
        
        return title.strip()


    def extract_toc_with_ai(self, pdf_path: str, gemini_service: Any, gcs_service: Any = None, job_id: str = None, override_end_page: Optional[int] = None, is_retry: bool = False) -> Optional[Dict]:
        """
        Extracts TOC structure using Gemini Vision API.
        Converts first few pages to images and asks Gemini to parse content.
        
        Args:
            pdf_path: Path to the PDF file
            gemini_service: GeminiService instance
            gcs_service: Optional GcsService for error logging
            job_id: Optional job_id for error logging
            override_end_page: Optional override for TOC_SCAN_END_PAGE
        """
        scan_end = override_end_page if override_end_page else TOC_SCAN_END_PAGE
        logger = get_logger()
        logger.info("Starting Vision-based TOC extraction...")
        logger.info(f"  Config: Model={TOC_EXTRACTION_MODEL}, DPI={TOC_IMAGE_DPI}, Pages={TOC_SCAN_START_PAGE+1}-{scan_end}")
        
        error_details = None
        
        try:
            doc = fitz.open(pdf_path)
            total_pages = len(doc)
            filename = os.path.basename(pdf_path)
            
            # Use configurable scan range
            start_page = TOC_SCAN_START_PAGE
            end_page = min(scan_end, total_pages)
            
            images = []
            logger.info(f"Converting pages {start_page+1}-{end_page} to images (DPI={TOC_IMAGE_DPI})...")
            
            for i in range(start_page, end_page):
                page = doc[i]
                pix = page.get_pixmap(dpi=TOC_IMAGE_DPI)
                img_bytes = pix.tobytes("png")
                
                images.append({
                    "mime_type": "image/png",
                    "data": base64.b64encode(img_bytes).decode("utf-8")
                })
            
            doc.close()
            
            prompt = f"""あなたは日本語書籍の目次（Table of Contents）を解析する専門家です。

【タスク】
添付画像から目次ページを特定し、**原則として「章（Chapter / 第N章 / 部内の章）」レベルの主要構成単位**を抽出してください。
節・項・小見出しまで細分化しないでください（目安は 1 冊あたり 5〜25 章程度）。

【PDF情報】
- 総ページ数: {total_pages}
- ファイル名: {filename}
- スキャン範囲: 1〜{scan_end}ページ目

【抽出単位の判断基準】
- 「第一部」「第二部」のような**大区分（部）**がある場合：
  → 「部」そのものではなく、**各部に属する章を漏れなく**抽出してください。
  → 例：「第1部」に第1〜4章が含まれる場合、第1章・第2章・第3章・第4章をすべて個別に抽出します。

- 「第1章」「第2章」のような**章**がある場合：
  → 章を抽出単位とし、その下の節（1-1、1.2 など）・項・小見出しは抽出しないでください。

- 章番号のない書籍（「01 概念名」のような短い項目が多数並ぶ辞書型など）：
  → 目次上で最上位にある見出しのまとまりを抽出し、目安（5〜25 件）を大きく超える場合は、上位の区分（パート・グループ）単位で抽出してください。

【前付・後付（Front/Back matter）の扱い】
- 目次に載っている前付・後付も**開始ページ付きで必ず列挙**し、`section_type` で区別してください（本編章の終了ページを正確に決めるために使います。要約対象にはなりません）。
  - `"front_matter"`: 表紙・はじめに・まえがき・序文・目次 など本編より前のもの
  - `"back_matter"`: 謝辞・おわりに・あとがき・訳者あとがき・解説・参考文献・注・索引・著者紹介・奥付 など本編より後のもの
  - `"chapter"`: 本編の章。実質的な内容を持つ**序章・終章**（「序章 ○○とは何か」「終章 これからの○○」など）は `"chapter"` とします。

【重要な区別】
⚠️ 以下は目次ではありません。無視してください：
- 各ページの**ヘッダー/フッター**に繰り返し表示される章タイトル
- 本文中に現れる「第X章で述べたように…」のような**参照テキスト**
- 奥付、著者紹介、索引のページ
- **「Contents」「目次」というラベル自体**（これらは章タイトルではありません）

✅ 目次ページの特徴：
- 複数の章/節がリスト形式で並んでいる
- 各項目に対応するページ番号が記載されている
- 通常、書籍の冒頭（3〜15ページ目あたり）に配置

【重要：完全性の確認】
- 章番号が連続しているか確認してください（第1章→第2章→第3章...）
- 途中の章が抜けていないか確認してください
- **目次が複数ページにまたがる場合、すべてのページを確認してください**

【抽出ルール】
1. **目次ページが見つかった場合**:
   - 「部」は含めず、その下の「章」をフラットなリストとして抽出（節・項は含めない）
   - 前付・後付も目次順に含め、`section_type` を `front_matter` / `back_matter` にする
   - ページ番号が {total_pages} を超える項目は除外
   - 同じ章番号が複数回現れる場合は、最初の1つのみ採用

2. **目次ページが見つからない場合**:
   - `has_toc_page: false` を設定
   - `chapters_in_this_volume: []` を返す（空配列）

3. **出力形式**（JSON以外の説明は不要）:

{{
  "volume_info": "上巻/下巻/全1巻",
  "has_toc_page": true,
  "toc_page_numbers": [4, 5],
  "chapters_in_this_volume": [
    {{
      "number": "",
      "title": "はじめに",
      "content_start_page": 3,
      "section_type": "front_matter"
    }},
    {{
      "number": "第1章",
      "title": "脳科学と時間管理",
      "content_start_page": 15,
      "section_type": "chapter"
    }},
    {{
      "number": "第2章",
      "title": "朝のルーティン",
      "content_start_page": 45,
      "section_type": "chapter"
    }},
    {{
      "number": "",
      "title": "あとがき",
      "content_start_page": 201,
      "section_type": "back_matter"
    }}
  ]
}}
"""
            
            content = [prompt] + images
            
            # Define Schema for robust JSON generation
            toc_schema = {
                "type": "object",
                "properties": {
                    "volume_info": {"type": "string"},
                    "has_toc_page": {"type": "boolean"},
                    "toc_page_numbers": {
                        "type": "array",
                        "items": {"type": "integer"}
                    },
                    "chapters_in_this_volume": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "number": {"type": "string"},
                                "title": {"type": "string"},
                                "content_start_page": {"type": "integer"},
                                "section_type": {"type": "string"}
                            },
                            "required": ["number", "title", "content_start_page"]
                        }
                    }
                },
                "required": ["has_toc_page", "chapters_in_this_volume"]
            }

            # Use configurable model with enforced schema
            result = gemini_service.generate_content(
                content, 
                model_name=TOC_EXTRACTION_MODEL,
                # Note: google-generativeai >= 0.5.0 supports response_schema
                response_schema=toc_schema
            )
            
            if not result:
                error_details = {"stage": "api_call", "error": "Vision API returned None"}
                logger.warning("Vision TOC extraction returned None")
                self._save_toc_error(gcs_service, job_id, error_details)
                return None
                
            # Compute page ranges with front/back matter included, then keep only
            # body chapters (so the last chapter does not swallow あとがき/索引).
            chapters, range_info = resolve_toc_page_ranges(
                result.get("chapters_in_this_volume", []), total_pages
            )
            if range_info["excluded"]:
                logger.info(f"Excluded front/back matter from TOC: {range_info['excluded']}")
            if range_info["last_chapter_runs_to_end"]:
                logger.warning("Last chapter runs to the end of the PDF and is unusually long; "
                               "back matter may be included (no back_matter item detected).")
            result["range_info"] = range_info
            
            # Quality validation
            is_valid, reason = self._validate_toc_quality(chapters)
            if not is_valid:
                logger.warning(f"TOC quality validation failed: {reason}")
                # Don't return None, just log it so calling side can decide retry
            
            # Chapter continuity check
            is_continuous, gaps = self._check_chapter_continuity(chapters)
            if not is_continuous:
                logger.warning(f"Chapter continuity gaps detected: {gaps}")
                if not is_retry:
                    logger.info("Retrying with expanded scan range (50 pages)...")
                    return self.extract_toc_with_ai(
                        pdf_path, gemini_service, gcs_service, job_id,
                        override_end_page=50, is_retry=True
                    )
                else:
                    logger.warning("Gaps still present after retry. Proceeding with current result.")
                
            result["chapters_in_this_volume"] = chapters
            
            # ALWAYS Save debug info for analysis
            logger.info(f"Vision TOC extraction success: Found {len(chapters)} chapters. Saving debug info...")
            self._save_toc_error(gcs_service, job_id, {
                "stage": "extraction_result",
                "extracted_chapters_count": len(chapters),
                "is_valid": is_valid,
                "validation_reason": reason,
                "is_continuous": is_continuous,
                "gaps": gaps,
                "is_retry": is_retry,
                "raw_result": result
            })
            
            return result
            
        except Exception as e:
            import traceback
            error_details = {
                "stage": "extraction",
                "error": str(e),
                "traceback": traceback.format_exc()
            }
            logger.error(f"Error in extract_toc_with_ai: {e}")
            self._save_toc_error(gcs_service, job_id, error_details)
            return None
    
    def _save_toc_error(self, gcs_service: Any, job_id: str, error_details: Dict):
        """Saves TOC extraction errors to GCS for debugging."""
        if not gcs_service or not job_id or not error_details:
            return
        try:
            blob = gcs_service.bucket.blob(f"jobs/{job_id}/errors.json")
            
            # Load existing errors if any
            existing = {}
            if blob.exists():
                existing = json.loads(blob.download_as_text())
            
            existing["toc_extraction"] = error_details
            
            blob.upload_from_string(
                json.dumps(existing, ensure_ascii=False, indent=2),
                content_type="application/json"
            )
            get_logger().debug(f"Saved TOC error details to jobs/{job_id}/errors.json")
        except Exception as e:
            get_logger().warning(f"Failed to save error details: {e}")

    def _validate_toc_quality(self, chapters: List[Dict]) -> Tuple[bool, str]:
        """
        TOC抽出結果の品質を検証。
        Returns: (is_valid, reason)
        """
        import re
        if len(chapters) < 2:
            return False, f"章数不足: {len(chapters)}"
        
        # 長すぎるタイトルをチェック（OCRエラーの指標）
        # 部・章などのプレフィックスも含めた合計長で判定
        long_titles = sum(1 for ch in chapters 
                          if len(str(ch.get("title", "")) + str(ch.get("number", ""))) > 80)
        if long_titles / len(chapters) > 0.2:
            return False, f"長すぎるタイトルが多い: {long_titles}/{len(chapters)}"
        
        # ページ番号の妥当性チェック
        pages = [ch.get("content_start_page") for ch in chapters 
                 if isinstance(ch.get("content_start_page"), int)]
        if not pages:
            return False, "ページ番号が抽出されていない"
        
        if pages != sorted(pages):
            return False, "ページ順序が連続していない"
        
        # ゴミ文字チェック（Contents, 目次, 3桁以上の数字+第, OCRノイズ）
        garbage_patterns = [r'Contents', r'目次', r'\d{3,}第', r'[■□◆◇●○]{3,}']
        garbage_count = 0
        for ch in chapters:
            title = str(ch.get("title", ""))
            if any(re.search(p, title) for p in garbage_patterns):
                garbage_count += 1
        
        if garbage_count / len(chapters) > 0.2:
            return False, f"ゴミ文字の混入率が高い: {garbage_count}/{len(chapters)}"
        
        return True, "OK"

    def _check_chapter_continuity(self, chapters: List[Dict]) -> Tuple[bool, List[Tuple[int, int]]]:
        """
        章番号の連続性をチェック。
        Returns: (is_continuous, gaps)
          - gaps: [(start, end), ...] 例: [(1, 5)] = 第1章と第5章の間にギャップ
        """
        import re
        logger = get_logger()
        
        chapter_nums = []
        for ch in chapters:
            number = ch.get("number", "")
            m = re.search(r'第(\d+)章', number)
            if m:
                chapter_nums.append(int(m.group(1)))
        
        if not chapter_nums:
            logger.debug("No chapter numbers found, skipping continuity check")
            return True, []  # 章番号がない場合はスキップ
        
        sorted_nums = sorted(set(chapter_nums))
        gaps = []
        for i in range(len(sorted_nums) - 1):
            if sorted_nums[i+1] - sorted_nums[i] > 1:
                gaps.append((sorted_nums[i], sorted_nums[i+1]))
        
        if gaps:
            logger.warning(f"Chapter gaps detected: {gaps} (extracted: {sorted_nums})")
        else:
            logger.debug(f"Chapter continuity OK: {sorted_nums}")
        
        return len(gaps) == 0, gaps

    def extract_chapters_from_toc(self, pdf_path: str, toc_data: Dict) -> List[Dict[str, str]]:
        """Extracts text for chapters based on TOC page ranges."""
        logger = get_logger()
        logger.info("Extracting chapters based on Vision TOC data...")
        reader = pypdf.PdfReader(pdf_path)
        total_pages = len(reader.pages)
        
        extracted_chapters = []
        chapters_list = toc_data.get("chapters_in_this_volume", [])
        
        for ch in chapters_list:
            if ch.get("section_type") in (SECTION_FRONT, SECTION_BACK):
                # Safety net: front/back matter is never summarized as a chapter.
                continue
            title = ch.get("title", "Untitled")
            number = ch.get("number", "")
            full_title = f"{number} {title}".strip()
            
            start_page = ch.get("content_start_page")
            end_page = ch.get("content_end_page")
            
            if not isinstance(start_page, int) or not isinstance(end_page, int):
                logger.warning(f"Skipping {full_title}: Invalid page range {start_page}-{end_page}")
                continue
                
            # Convert 1-based page numbers to 0-based indices
            # pypdf is 0-indexed
            p_start = max(0, start_page - 1)
            p_end = min(total_pages, end_page) # end is exclusive in slicing logic usually, but here we iterate
            
            if p_start >= total_pages:
                continue
                
            chapter_text_parts = []
            for i in range(p_start, p_end):
                try:
                    text = reader.pages[i].extract_text()
                    if text:
                        chapter_text_parts.append(text)
                except Exception as e:
                    logger.warning(f"Error extracting page {i+1}: {e}")
            
            full_text = "".join(chapter_text_parts)
            full_text = self.clean_extracted_text(full_text)
            
            if full_text:
                extracted_chapters.append({
                    "title": full_title,
                    "content": full_text
                })
                logger.debug(f"  Extracted '{full_title}' ({start_page}-{end_page}): {len(full_text)} chars")
                
        return extracted_chapters
