"""FastAPI backend for the KG Feedback Loop application.

Run:
    cd feedback-app
    uvicorn backend.main:app --reload --port 8501
"""

import asyncio
import os
import shutil
import zipfile
from datetime import datetime

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .claude_runner import (
    approve_changes,
    check_git_clean,
    get_diff,
    reject_changes,
    run_claude_audit,
    run_claude_fix,
)
from .models import FeedbackSubmission, FixJob

APP_DIR = os.path.dirname(os.path.abspath(__file__))
FEEDBACK_APP_DIR = os.path.dirname(APP_DIR)
UPLOAD_DIR = os.path.join(FEEDBACK_APP_DIR, "uploads")
FRONTEND_DIR = os.path.join(FEEDBACK_APP_DIR, "frontend")

os.makedirs(UPLOAD_DIR, exist_ok=True)

app = FastAPI(title="KG Report Feedback Loop")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# In-memory job store — sufficient for single-user local app
jobs = {}  # type: dict

# Lock to prevent concurrent Claude runs editing the same files
_claude_lock = asyncio.Lock()


# ── Upload ──────────────────────────────────────────────────────────

@app.post("/api/upload")
async def upload_reports(file: UploadFile = File(...)):
    """Upload a ZIP of DOCX reports. Extracts to uploads/<filename>/."""
    if not file.filename or not file.filename.endswith(".zip"):
        raise HTTPException(400, "Only .zip files are accepted")

    # Save the ZIP
    zip_path = os.path.join(UPLOAD_DIR, file.filename)
    with open(zip_path, "wb") as f:
        shutil.copyfileobj(file.file, f)

    # Extract
    extract_dir = os.path.join(UPLOAD_DIR, file.filename.replace(".zip", ""))
    if os.path.exists(extract_dir):
        shutil.rmtree(extract_dir)
    with zipfile.ZipFile(zip_path, "r") as zf:
        zf.extractall(extract_dir)

    # Find DOCX files
    docx_files = []
    for root, _, files in os.walk(extract_dir):
        for f in files:
            if f.endswith(".docx") and not f.startswith("~"):
                docx_files.append(f)

    return {
        "filename": file.filename,
        "extract_dir": extract_dir,
        "reports": sorted(docx_files),
        "count": len(docx_files),
    }


# ── Auto-Audit ──────────────────────────────────────────────────────

@app.post("/api/audit")
async def audit_reports(extract_dir: str):
    """Auto-audit extracted reports against the codebase using Claude."""
    if not os.path.isdir(extract_dir):
        raise HTTPException(400, f"Directory not found: {extract_dir}")

    # Convert DOCX to text for Claude to read
    txt_dir = extract_dir + "_txt"
    os.makedirs(txt_dir, exist_ok=True)

    try:
        from docx import Document as DocxDocument
    except ImportError:
        raise HTTPException(500, "python-docx not installed")

    for root, _, files in os.walk(extract_dir):
        for fname in files:
            if fname.endswith(".docx") and not fname.startswith("~"):
                doc = DocxDocument(os.path.join(root, fname))
                txt_path = os.path.join(txt_dir, fname.replace(".docx", ".txt"))
                with open(txt_path, "w") as f:
                    for p in doc.paragraphs:
                        f.write(p.text + "\n")
                    for table in doc.tables:
                        for row in table.rows:
                            f.write(
                                "| "
                                + " | ".join(c.text for c in row.cells)
                                + " |\n"
                            )

    async with _claude_lock:
        issues = await asyncio.to_thread(run_claude_audit, txt_dir)

    return {"issues": issues, "count": len(issues)}


# ── Feedback / Fix ──────────────────────────────────────────────────

@app.post("/api/feedback")
async def submit_feedback(feedback: FeedbackSubmission):
    """Submit feedback and trigger Claude to fix the code."""
    # Check git is clean for target files
    clean, msg = check_git_clean()
    if not clean:
        raise HTTPException(
            409,
            f"Cannot start fix — target files have uncommitted changes. {msg}",
        )

    # Create job
    job = FixJob(
        id="",
        status="running",
        feedback=feedback,
        created_at=datetime.now(),
    )

    # Run Claude in background
    async with _claude_lock:
        result = await asyncio.to_thread(run_claude_fix, feedback)

    job.id = result["job_id"]
    job.status = result["status"]
    job.diff = result["diff"]
    job.claude_output = result["claude_output"]
    job.error = result.get("error")
    job.completed_at = datetime.now()

    jobs[job.id] = job

    return job.model_dump()


# ── Job Management ──────────────────────────────────────────────────

@app.get("/api/jobs")
async def list_jobs():
    """List all fix jobs, most recent first."""
    sorted_jobs = sorted(
        jobs.values(), key=lambda j: j.created_at, reverse=True
    )
    return [j.model_dump() for j in sorted_jobs]


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str):
    """Get a specific job's status and details."""
    if job_id not in jobs:
        raise HTTPException(404, f"Job {job_id} not found")
    return jobs[job_id].model_dump()


@app.post("/api/jobs/{job_id}/approve")
async def approve_job(job_id: str):
    """Approve and commit the changes from a completed fix job."""
    if job_id not in jobs:
        raise HTTPException(404, f"Job {job_id} not found")

    job = jobs[job_id]
    if job.status != "completed":
        raise HTTPException(400, f"Job is {job.status}, not completable")

    ok, msg = approve_changes(job_id)
    if not ok:
        raise HTTPException(500, msg)

    job.status = "approved"
    return {"status": "approved", "message": msg}


@app.post("/api/jobs/{job_id}/reject")
async def reject_job(job_id: str):
    """Reject and discard the changes from a completed fix job."""
    if job_id not in jobs:
        raise HTTPException(404, f"Job {job_id} not found")

    job = jobs[job_id]
    if job.status != "completed":
        raise HTTPException(400, f"Job is {job.status}, not rejectable")

    ok, msg = reject_changes()
    if not ok:
        raise HTTPException(500, msg)

    job.status = "rejected"
    return {"status": "rejected", "message": msg}


@app.get("/api/diff")
async def current_diff():
    """Get the current uncommitted diff for target files."""
    return {"diff": get_diff()}


# ── Serve Frontend ──────────────────────────────────────────────────

@app.get("/")
async def serve_frontend():
    return FileResponse(os.path.join(FRONTEND_DIR, "index.html"))
