# Book Summary System: PDF to Isolated Book Library

**自炊本のスキャンから章別要約の生成、隔離ライブラリへの保存までを自動化します。**

このシステムは、スキャンした PDF 書籍を章ごとに構造化要約し、Obsidian Vault 内の隔離フォルダ（`90_Library/books/`）へ出力します。Second Brain 側の肥大化を防ぐため、自動コンセプトインデックス（`00_Concepts_Index.md`）、週次メンテナンスレポート、`00_Inbox/` 自動加工、本文中の `[[wiki-links]]` 生成は `config/system_config.json` の `obsidian_output` 設定でデフォルト無効化しています。

## なぜこのシステムを使うのか？

- **📚 処理の自動化**: GoogleドライブにPDFを置くだけで、リネーム、カテゴリ分け、メタデータ抽出、要約が自動で行われます。
- **🗂️ 隔離ライブラリ出力**: 要約 Markdown は `90_Library/books/<タイトル>.md`、書籍一覧は `90_Library/00_Books_Index.md` へ出力され、日常の Second Brain 探索を汚しません（`obsidian_output` 設定で従来動作へ戻すことも可能）。
- **🤖 AIによる解析**: Gemini 3 Flash Preview を使用し、目次構造の抽出や、コンテキストを考慮した高品質な要約を生成します。
- **⚡ 手間いらず**: Google Apps ScriptとCloud Functionsを利用し、すべてバックグラウンドで動作します。

## システムの仕組み

```mermaid
flowchart LR
    subgraph Input [Automatic Input]
        A[ScanSnap / Scanner] -->|PDF| B[Google Drive Folder]
    end

    subgraph Core [AI Processing]
        B -->|Trigger| C[GAS: PDFTool]
        C -->|Analyze Cover| D[Gemini API]
        C -->|Rename & Move| B
        B -->|New File| E[GAS: Trigger]
        E -->|Request| F[Cloud Run]
        F -->|Async Tasks| I[Cloud Tasks]
        I -->|Extraction & Summary| F
        F -->|Prompt| D
    end

    subgraph Knowledge [Isolated Book Library]
        F -->|Markdown Summary| G[GCS: Obsidian Vault 90_Library]
        G -->|Sync| H[Obsidian App]
    end
```

## ワークフロー

### 1. スキャンから要約まで（全自動）
1. **Scan**: ScanSnapなどのスキャナーで、Googleドライブの「ScanRaw」フォルダに本をスキャンします。
2. **Organize**: システムが起動（毎日）し、表紙を解析して著者名とタイトルを特定、適切なジャンルフォルダ（例：`Business/著者_タイトル.pdf`）に移動・リネームします。
3. **Summarize**: 整理された新しいPDFを検知し、目次を読み取って各章ごとの構造化された要約を生成します。
4. **Sync**: 要約は **`90_Library/books/タイトル.md`** として、書籍カタログは **`90_Library/00_Books_Index.md`**（カテゴリ別・核心と参照場面付き）として保存されます。

### 2. 出力制御（`config/system_config.json`）
- `obsidian_output.books_dir`: 書籍要約の出力先（デフォルト `90_Library/books`）
- `obsidian_output.books_index_path`: 書籍一覧の出力先（デフォルト `90_Library/00_Books_Index.md`）
- `obsidian_output.enable_concept_index`: 自動コンセプト正規化と `00_Concepts_Index.md` 更新（デフォルト `false`）
- `obsidian_output.enable_weekly_report`: 週次コンセプト分析レポート生成（デフォルト `false`）
- `obsidian_output.enable_inbox_processing`: `00_Inbox/` の自動クリップ処理（デフォルト `false`）
- `obsidian_output.emit_wiki_links`: 旧仕様の `[[wiki-links]]` 出力フラグ（新フォーマットの書籍出力では未使用。互換のため設定のみ残置）
- `gemini.temperature`: 生成時の temperature（デフォルト `0.2`。`GEMINI_TEMPERATURE` 環境変数でも上書き可）

### 3. 出力フォーマット（案B：独自概念カード）

旧仕様の 3 重キーワード（フロントマター `concepts:`、`## Metadata` の `Topics`、各章末の `**Key Concepts**`）は廃止した。書籍ファイルは次の構造で出力する。

```markdown
---
title: "..."
author: "..."
category: "Business & Management"
when_to_use: "..."
processed_date: YYYY-MM-DD
source_url: "..."
---

# <タイトル>

## Metadata
- **Author**: ...
- **Category**: ...
- **Source**: [Original PDF](...)

## Summary
- **中心命題**: ...
- **判断軸・原則**:
  - ...
- **成立条件・限界**:
  - ...
- **参照すべき場面**: ...

## Chapter Summaries

### <章タイトル>
<章の中心主張（常体）>

- **論点ラベル**: 内容（具体例・数値・固有名詞を保持）

## Unique Concepts        ← 独自概念が 1 件以上ある場合のみ

### <概念名>
- **1行定義**: ...
- **AIにこう指示すると効く**: ...
```

- **カテゴリ**: `Business & Management` / `Tech & Data` / `Science & Engineering` / `Humanities & Society` / `Career & Self` / `Other` の固定 6 種
   - LLM 返却値や旧分類（`Business`・`Technical`・`Humanities/Business`・日本語表記など）は `normalize_book_category()`（`cloud_function/services/book_format.py`）で必ず 6 種のいずれかへ正規化する
- **Unique Concepts**: 著者固有の造語・独自フレームワーク、または日常語と対比・再定義された専門概念だけを最大 5 個
   - 一般名詞単体（「リーダーシップ」「対話」等）や章見出しの言い換えは抽出しない。該当が少なければ 0〜2 個
   - 形式は `03_Vocabulary/_TEMPLATE.md` と互換
- **章要約**: 常体で「中心主張 1〜2 文＋`- **論点ラベル**: 内容` を 3〜5 点」
   - 45,000 字を超える章（目次抽出失敗時の `Full Text` 等）は切り捨てず、約 38,000 字単位（最大 6 分割）でパート要点を抽出してから統合する
- **目次抽出**: 章レベル（目安 5〜25 章）を抽出する
   - 前付・後付（はじめに・あとがき・参考文献・索引等）も `section_type` 付きで開始ページを取得し、各章の終了ページを確定させてから除外する（最終章に後付が混入しない）
- **失敗時の扱い**: 章要約（長大章の全チャンクを含む）や巻頭 Summary の必須 4 項目が生成できない場合は HTTP 500 を返し、Cloud Tasks に再試行させる（失敗文言を完了扱いで保存しない）
- **Books Index の同時更新**: GCS の世代番号（`if_generation_match`）による条件付き書き込みで、競合時は再読込して最大 5 回 Upsert をやり直す

`00_Books_Index.md` は AI ルーティング用カタログとして、固定カテゴリ見出しの下に次の形式で並ぶ。

```markdown
## Business & Management

- [タイトル](books/タイトル%20サブタイトル.md) — 著者名
  - **核心**: <中心命題>
  - **参照場面**: <どんな場面で開くべきか>
```

- リンクの半角スペース・括弧等は `%20` 等へエスケープする（日本語はそのまま）
- 更新はリンク先ファイルをキーにした Upsert で、同じ本が再処理されても 1 件のまま置換・カテゴリ移動される

### 4. 既存書籍の夜間移行（`scripts/migrate_legacy_books.py`）

旧フォーマットの書籍要約（`99_Archive/2026-05_legacy/01_Reading/` の 90 冊、Read-only）を新フォーマットで `90_Library/` へ書き出す。

- **事実改変ゼロ設計**: 章要約本文は LLM で書き換えず、`**Key Concepts**` 行の除去・`[[wiki-links]]` のプレーンテキスト化・空行整形だけを機械的に行う
   - Gemini 呼び出しは 1 冊 1 回だけで、本体の finalizer と同じプロンプト・正規化で `category` / `coreThesis` / `whenToUse` / `executiveSummary` / `uniqueConcepts` を生成する
- **事前検証**: 章数と各章テキスト（Key Concepts 行除去・wiki リンク解除・空行整形の適用後）が原本と 1:1 で一致することを、パース時と書き出し前の 2 回検証する
   - `## Chapter Summaries` 以降の想定外の `## ` 見出しや、最初の章より前の本文はエラーとして止める
- **再開可能**: ロック取得後に状態ファイルを読み、1 冊ごとに `~/.agents/personal/state/book_migration_state.json`（直前世代は `.bak`）と `00_Books_Index.md` をアトミックに保存する
   - 書き出し前に `in_progress` を記録するため、途中で止まっても次回は自分の出力として上書き・完了させる
   - `done` でも出力ファイルが消えていれば再処理する
   - 失敗した本は次回以降に再試行し、3 回失敗したら対象外として `--status` に表示する（残っていれば完了扱いにせず警告を出す）
- **共通障害で即停止**: 認証・権限エラー（401/403 等）または API 失敗が 3 冊連続したら、残りの本に手を付けず終了コード `3` で止まる（状態ファイル破損時は `2`）
- **依存なし**: 標準ライブラリのみ（Gemini REST API を `urllib` で呼ぶ）。API キーは `.env` の `GEMINI_API_KEY` を読む

```bash
PY=/Users/takagishota/.local/bin/python3
$PY scripts/migrate_legacy_books.py --status            # 進捗（完了・未処理・失敗）
$PY scripts/migrate_legacy_books.py --dry-run           # パース確認のみ（API・書き込みなし）
$PY scripts/migrate_legacy_books.py --book "心理的安全性 最強の教科書.md"   # 1 冊だけ
$PY scripts/migrate_legacy_books.py --batch-size 15     # 未処理から 15 冊
$PY scripts/migrate_legacy_books.py --install-launchd   # 毎日 02:30 の夜間実行を開始
$PY scripts/migrate_legacy_books.py --uninstall-launchd # 夜間実行を解除
```

- 夜間実行の定義は `scripts/local.book-summary.nightly-migration.plist`（ログは `~/.agents/personal/logs/book-migration-nightly.log`）
- 全冊完了後は API を呼ばず `All books already migrated (90/90). Exiting.` を出して終了する

## ディレクトリ構成

```
BookSummarySystem/
├── cloud_function/        # Cloud Run サービス (Python)
│   ├── main.py           # エントリポイント / ルーター
│   ├── services/         # Gemini, GCS, PDF処理等のコアロジック
│   ├── tasks/            # Cloud Tasks 用のワーカー (章要約, 統合処理)
│   └── Procfile          # Cloud Run の起動定義
├── gas/                   # Google Apps Script層 (トリガーとドライブ管理)
│   ├── PDFTool.gs        # PDFの処理と自動整理
│   ├── Trigger.gs        # ワークフロー全体の制御
│   ├── ConfigService.gs  # GCS設定ローダー
│   └── AlertService.gs   # エラー通知サービス
├── config/                # 統一設定
│   └── system_config.json # GCS設定ファイル
└── docs/                  # ドキュメント・アセット
    ├── ARCHITECTURE.md    # システム全体構成
    ├── PDF_PROCESSING_FLOW.md  # PDF処理の分岐ロジック
    ├── TOC_EXTRACTION.md  # 目次抽出ロジック
    ├── CONFIG.md          # 設定管理ガイド
    └── MONITORING.md      # 監視・アラートガイド
```

## 監視とアラート

システムは包括的な監視機能を備えています：

- **📊 Structured Logging**: Cloud Logging へのジョブ追跡ログ
- **📈 Job Status Tracking**: GCS上でリアルタイムにステータス確認
- **📧 Email Alerts**: エラー発生時の自動通知
- **🔍 Log Queries**: ジョブIDやステージ別のログ検索

詳細は **[MONITORING.md](./docs/MONITORING.md)** を参照してください。

## 設定管理

設定は GCS 上の `config/system_config.json` で一元管理されます。これにより:

- Cloud Function と GAS で設定を共有
- 再デプロイなしで設定変更が可能
- 環境変数をフォールバックとして保持

詳細は **[CONFIG.md](./docs/CONFIG.md)** を参照してください。

## 技術ドキュメント

処理ロジックの詳細は以下を参照してください。

| ドキュメント | 内容 |
| :--- | :--- |
| [ARCHITECTURE.md](./docs/ARCHITECTURE.md) | システム全体の構成とコンポーネント一覧 |
| [PDF_PROCESSING_FLOW.md](./docs/PDF_PROCESSING_FLOW.md) | PDFTool.gsの分類・結合・振り分けロジック |
| [TOC_EXTRACTION.md](./docs/TOC_EXTRACTION.md) | Vision AI / 正規表現による目次抽出フロー |
| [CONFIG.md](./docs/CONFIG.md) | 設定管理ガイド (GCS統一設定) |
| [MONITORING.md](./docs/MONITORING.md) | 監視・アラート・ログ管理ガイド |

## セットアップとデプロイ

> [!IMPORTANT]
> 本システムの利用には、課金が有効なGoogle Cloud Platform (GCP) プロジェクトが必要です（Gemini APIおよびCloud Functionsの利用のため）。

詳細なインストール手順は **[DEPLOY.md](./DEPLOY.md)** を参照してください。

### クイックスタート概要
1. **Deploy Cloud Function**: AI処理を担うプロセッサのデプロイ
2. **Setup Google Apps Script**: ドライブからのワークフローを制御するGASの設定
3. **Configure Settings**: **スクリプトプロパティ**を使用して、フォルダIDやAPIキーを安全に設定します（コード内へのハードコードは不要です！）。

## 設定項目

すべての設定は、**Google Apps Script のスクリプトプロパティ**で安全に管理されます。

| プロパティ | 説明 |
| :--- | :--- |
| `GCS_BUCKET` | 設定と一時保存用 GCS バケット |
| `CLOUD_FUNCTION_URL` | デプロイした Cloud Function の URL |
| `GEMINI_API_KEY` | Gemini API キー |
| `SOURCE_FOLDERS` | 監視対象フォルダのマップ (JSON形式) |
| `PDF_DESTINATION_FOLDERS` | 振り分け先フォルダのマップ (JSON形式) |

---
*知的なナレッジ管理を愛するすべての人のために。*
