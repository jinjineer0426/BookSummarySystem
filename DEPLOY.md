# Book Summary System Deployment Guide

This guide explains how to deploy the Book Summary System to Google Cloud Platform (GCP) using the automated GitHub Actions CI/CD pipeline.

## Overview

| Component | Technology |
|---|---|
| AI Model | Gemini 3 Flash Preview (`gemini-3-flash-preview`) |
| Compute | Cloud Run (asia-northeast1) |
| CI/CD | GitHub Actions + Workload Identity Federation (WIF) |
| Config Source of Truth | GCS (`config/system_config.json`) |
| Async Processing | Cloud Tasks |

---

## Prerequisites

- **Google Cloud Project** with billing enabled
- **gcloud CLI** authenticated (`gcloud auth login`)
- **GitHub repository** (this repo is `jinjineer0426/BookSummarySystem`)
- **Python 3.11+** (via `brew install python@3.11`)

---

## Step 1: GCP APIs Enablement

```bash
export CLOUDSDK_PYTHON=$(which python3.11)
PROJECT_ID=gen-lang-client-0341760389

gcloud services enable \
  iam.googleapis.com \
  sts.googleapis.com \
  iamcredentials.googleapis.com \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  compute.googleapis.com \
  --project=$PROJECT_ID
```

---

## Step 2: Workload Identity Federation (WIF) Setup

GitHub Actions uses WIF for **keyless authentication** — no service account JSON keys are stored anywhere.

### 2-1. Service Account

```bash
# Service account already created:
SA_EMAIL=github-actions-deployer@${PROJECT_ID}.iam.gserviceaccount.com

# Grant IAM roles (condition required if project has conditional bindings)
CONDITION="expression=request.time < timestamp('2100-01-01T00:00:00Z'),title='unlimited',description='no expiration'"

gcloud projects add-iam-policy-binding $PROJECT_ID \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/run.admin" \
  --condition="${CONDITION}"

gcloud projects add-iam-policy-binding $PROJECT_ID \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/iam.serviceAccountUser" \
  --condition="${CONDITION}"

gcloud projects add-iam-policy-binding $PROJECT_ID \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/storage.admin" \
  --condition="${CONDITION}"

gcloud projects add-iam-policy-binding $PROJECT_ID \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/cloudbuild.builds.editor" \
  --condition="${CONDITION}"
```

### 2-2. Workload Identity Pool & Provider

```bash
# Create Pool
gcloud iam workload-identity-pools create "github-actions-pool" \
  --location="global" \
  --display-name="GitHub Actions Pool" \
  --project=$PROJECT_ID

# Create OIDC Provider (repository-scoped for security)
gcloud iam workload-identity-pools providers create-oidc "github-provider" \
  --location="global" \
  --workload-identity-pool="github-actions-pool" \
  --display-name="GitHub Provider" \
  --attribute-mapping="google.subject=assertion.sub,attribute.repository=assertion.repository,attribute.ref=assertion.ref" \
  --attribute-condition="assertion.repository=='jinjineer0426/BookSummarySystem'" \
  --issuer-uri="https://token.actions.githubusercontent.com" \
  --project=$PROJECT_ID

# Bind WIF to Service Account
PROJECT_NUMBER=$(gcloud projects describe $PROJECT_ID --format="value(projectNumber)")
gcloud iam service-accounts add-iam-policy-binding ${SA_EMAIL} \
  --role="roles/iam.workloadIdentityUser" \
  --member="principalSet://iam.googleapis.com/projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/github-actions-pool/attribute.repository/jinjineer0426/BookSummarySystem" \
  --condition="${CONDITION}" \
  --project=$PROJECT_ID
```

### 2-3. Verify Values for GitHub Secrets

```bash
echo "GCP_PROJECT_ID: ${PROJECT_ID}"
echo "WIF_SERVICE_ACCOUNT: ${SA_EMAIL}"
echo "WIF_PROVIDER: projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/github-actions-pool/providers/github-provider"
```

---

## Step 3: GitHub Secrets Configuration

Go to **Repository → Settings → Secrets and variables → Actions → New repository secret** and add:

| Secret Name | Value |
|---|---|
| `GCP_PROJECT_ID` | `gen-lang-client-0341760389` |
| `WIF_SERVICE_ACCOUNT` | `github-actions-deployer@gen-lang-client-0341760389.iam.gserviceaccount.com` |
| `WIF_PROVIDER` | `projects/<PROJECT_NUMBER>/locations/global/workloadIdentityPools/github-actions-pool/providers/github-provider` |
| `GCS_BUCKET_NAME` | Your GCS bucket name (e.g. `book-summary-xxxxx`) |

> **Security Note**: This repository is public. WIF is safe because:
> - GitHub Secrets are never exposed in logs
> - The WIF Provider is scoped to `jinjineer0426/BookSummarySystem` only via `attribute.condition`
> - No service account JSON keys exist anywhere

---

## Step 4: GCS Setup

```bash
# Create config folder and upload initial config
gsutil cp config/system_config.json gs://$GCS_BUCKET_NAME/config/system_config.json
gsutil cp config/master_concepts.json gs://$GCS_BUCKET_NAME/config/master_concepts.json
gsutil cp config/master_categories.json gs://$GCS_BUCKET_NAME/config/master_categories.json
```

---

## Step 5: Cloud Run Environment Variables

After the first deployment, set Cloud Run environment variables via the Console or:

```bash
gcloud run services update book-summary-system \
  --region asia-northeast1 \
  --update-env-vars "\
GCP_PROJECT_ID=gen-lang-client-0341760389,\
GCS_BUCKET_NAME=<YOUR_BUCKET>,\
GEMINI_API_KEY=<YOUR_KEY>,\
GCP_REGION=asia-northeast1,\
CLOUD_TASKS_QUEUE=book-summary-queue,\
FUNCTION_URL=https://<YOUR_CLOUD_RUN_URL>"
```

> **Note on Model**: `GEMINI_MODEL_ID` is managed via `config/system_config.json` (currently `gemini-3-flash-preview`). You do not need to set it manually.

---

## Step 6: Cloud Tasks Queue

```bash
gcloud tasks queues create book-summary-queue --location=asia-northeast1
```

---

## Step 7: Cloud Run Service Account Permissions

The Cloud Run runtime service account needs access to GCS and Drive:

1. Find the runtime service account: `<PROJECT_NUMBER>-compute@developer.gserviceaccount.com`
2. Grant roles:
   - `roles/storage.objectAdmin` (read/write GCS)
   - `roles/aiplatform.user` or Gemini API via API Key
3. Share Google Drive source and destination folders with the service account email.

---

## Step 8: Google Apps Script (GAS) Setup

1. Open GAS editor and create/update `Trigger.gs`, `PDFTool.gs`, `GcsStorage.gs` from the `gas/` directory.
2. Update `appsscript.json` from `gas/appsscript.json`.
3. Go to **Project Settings → Script Properties** and add:

| Property | Value Example | Description |
|---|---|---|
| `GCS_BUCKET` | `book-summary-xxxxx` | GCS bucket name |
| `CLOUD_FUNCTION_URL` | `https://...run.app/process_book` | Cloud Run service URL |
| `PROCESSED_SHEET_ID` | `18Atya...` | Google Sheet ID for logs |
| `LOG_SHEET_NAME` | `log` | Sheet tab name |
| `GEMINI_API_KEY` | `AIzaSy...` | Gemini API Key |
| `PDF_SCAN_RAW_FOLDER_ID` | `1wJuMC...` | Raw scan upload folder |
| `PDF_FALLBACK_FOLDER_ID` | `1YsZJA...` | Fallback folder for failed files |
| `SOURCE_FOLDERS` | `{"Business": "ID1", "Tech": "ID2"}` | Source folder map (JSON) |
| `PDF_DESTINATION_FOLDERS` | `{"Manga": "IDA", "Tech": "IDB"}` | Destination folder map (JSON) |

4. Run `setupTrigger` to activate the daily trigger.

---

## CI/CD Workflow Reference

**File**: `.github/workflows/deploy-cloudrun.yaml`

| Trigger | Action |
|---|---|
| Push to `master` | Auto-deploy to Cloud Run + sync config to GCS |
| Manual (`workflow_dispatch`) | Same as above |

**Steps**:
1. Checkout → Python 3.11 setup → Install dependencies
2. WIF authentication (keyless)
3. `gcloud builds submit` → Container image built via Cloud Build
4. `gcloud run deploy` → Deploy to Cloud Run (asia-northeast1)
5. `gsutil cp` → Sync `config/system_config.json` to GCS
6. Health check via `curl`

---

## Automated Job Cleanup (Cloud Scheduler)

```bash
gcloud scheduler jobs create http cleanup-old-jobs \
  --location=asia-northeast1 \
  --schedule="0 5 * * 0" \
  --uri="<YOUR_SERVICE_URL>/cleanup_jobs" \
  --http-method=POST \
  --oidc-service-account-email="<YOUR_SERVICE_ACCOUNT_EMAIL>" \
  --time-zone="Asia/Tokyo"
```

Runs every Sunday at 5 AM JST — deletes completed jobs older than 7 days, failed jobs older than 3 days.

---

## Verification

1. Push to `master` → Watch GitHub Actions tab for deployment logs.
2. After deploy, check Cloud Run service URL is accessible.
3. Upload a test PDF to the monitored Google Drive folder.
4. Run `checkNewFiles` in GAS or wait for the daily trigger.
5. Check the Google Sheet and Obsidian Vault for the generated summary.
