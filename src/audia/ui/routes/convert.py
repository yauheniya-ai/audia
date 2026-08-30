"""
/api/convert – Upload PDF → run pipeline → return audio file path.
Includes background-job endpoints for granular progress tracking.
All endpoints accept an optional ?project= query parameter (defaults to "default").
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse

from audia.agents.graph import run_pipeline
from audia.agents.pdf_processor import extract_text
from audia.agents.text_cleaner import heuristic_clean, llm_curate
from audia.agents.tts import synthesize
from audia.config import DEFAULT_PROJECT, get_settings
from audia.storage import AudioFile, ConversionJob, Paper, get_session
from audia.ui.jobs import JOBS

_logger = logging.getLogger(__name__)

router = APIRouter()


def _proj(project: str | None) -> str:
    return (project or DEFAULT_PROJECT).strip() or DEFAULT_PROJECT


def _new_run_id(pdf_path: str | Path) -> str:
    pdf_stem = Path(pdf_path).stem[:50]
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    return f"{pdf_stem}_{ts}"


def _save_job_checkpoint(run_id: str, project: str, **fields) -> None:
    """Create or update a ConversionJob row by run_id. Never raises."""
    try:
        with get_session(project) as session:
            job = session.query(ConversionJob).filter_by(run_id=run_id).one_or_none()
            if job is None:
                job = ConversionJob(run_id=run_id)
                session.add(job)
            for key, value in fields.items():
                setattr(job, key, value)
            session.commit()
    except Exception:
        _logger.warning("Failed to checkpoint conversion job %s", run_id, exc_info=True)


def _make_job(pdf_path: str | None = None, pdf_title: str | None = None) -> dict:
    return {
        "status": "running",
        "stage": "queued",
        "stage_label": "Queued",
        "progress": 2,
        "log": [],
        "stats": {},
        "result": None,
        "error": None,
        "cancelled": False,
        "pdf_path": pdf_path,
        "pdf_title": pdf_title,
        "paper_id": None,
    }


def _log(job: dict, line: str) -> None:
    job["log"].append(line)


def _dl_url(audio_id: int, project: str) -> str:
    if project == DEFAULT_PROJECT:
        return f"/api/convert/download/{audio_id}"
    return f"/api/convert/download/{audio_id}?project={project}"


# ─────────────────────────────────────────────────── PDF preview (pre-flight stats)

# In-memory cache of extraction + pre-clean results, keyed by preview_id.
# Lets the UI show pages/chars/token estimates before the user commits to a
# full (LLM + TTS) conversion, and lets /enqueue reuse the result instead of
# re-parsing the PDF and re-running the heuristic pre-pass.
PREVIEWS: dict[str, dict] = {}
_PREVIEW_TTL_SECONDS = 60 * 60  # stale previews are dropped on the next /preview call


def _prune_previews() -> None:
    cutoff = datetime.now(timezone.utc).timestamp() - _PREVIEW_TTL_SECONDS
    for pid in [p for p, v in PREVIEWS.items() if v["created_at"] < cutoff]:
        PREVIEWS.pop(pid, None)


def _estimate_tokens(text: str) -> int:
    """
    Rough token estimate for the curated-text LLM call. Uses tiktoken's
    cl100k_base encoding when available (a reasonable proxy across
    OpenAI/Anthropic/Google models); falls back to a chars/4 heuristic
    (a common rule of thumb for English text) if tiktoken isn't installed.
    """
    try:
        import tiktoken

        return len(tiktoken.get_encoding("cl100k_base").encode(text))
    except Exception:
        return max(1, len(text) // 4)


@router.post("/preview", summary="Extract + pre-clean a PDF and return size stats")
async def preview_pdf(
    file: UploadFile = File(..., description="PDF file to analyze"),
    project: str | None = Form(None),
) -> JSONResponse:
    """
    Runs PDF extraction + heuristic pre-cleaning only — no LLM call, no TTS —
    so the UI can show pages/chars/estimated tokens before the user commits
    to a full conversion. The extracted text is cached under a preview_id;
    passing that preview_id to /enqueue skips redoing this work.
    """
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are accepted.")

    _prune_previews()
    proj = _proj(project)
    cfg = get_settings()
    dirs = cfg.get_project_dirs(proj)
    dirs.ensure_dirs()

    upload_id = uuid.uuid4().hex[:8]
    upload_path = dirs.upload_dir / f"{upload_id}_{file.filename}"
    contents = await file.read()
    upload_path.write_bytes(contents)

    try:
        pdf_result = await asyncio.to_thread(extract_text, str(upload_path))
        precleaned = await asyncio.to_thread(heuristic_clean, pdf_result.text)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Could not read PDF: {exc}") from exc

    title = pdf_result.title or upload_path.stem
    preview_id = uuid.uuid4().hex
    PREVIEWS[preview_id] = {
        "created_at": datetime.now(timezone.utc).timestamp(),
        "project": proj,
        "upload_path": str(upload_path),
        "title": title,
        "num_pages": pdf_result.num_pages,
        "raw_text": pdf_result.text,
        "preprocessed_text": precleaned,
    }

    return JSONResponse(
        {
            "preview_id": preview_id,
            "title": title,
            "num_pages": pdf_result.num_pages,
            "raw_chars": len(pdf_result.text),
            "precleaned_chars": len(precleaned),
            "estimated_tokens": _estimate_tokens(precleaned),
        }
    )


# ─────────────────────────────────────────────────── upload (synchronous)


@router.post("/upload", summary="Upload a PDF and convert synchronously")
async def upload_and_convert(
    file: UploadFile = File(..., description="PDF file to convert"),
    voice: str | None = Form(None),
    llm_provider: str | None = Form(None),
    llm_model: str | None = Form(None),
    tts_backend: str | None = Form(None),
    project: str | None = Form(None),
) -> JSONResponse:
    """Synchronous upload + convert. Returns the download URL when done."""
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are accepted.")

    proj = _proj(project)
    cfg = get_settings()
    dirs = cfg.get_project_dirs(proj)
    dirs.ensure_dirs()

    upload_id = uuid.uuid4().hex[:8]
    upload_path = dirs.upload_dir / f"{upload_id}_{file.filename}"
    contents = await file.read()
    upload_path.write_bytes(contents)

    state = await asyncio.to_thread(run_pipeline, str(upload_path), None, proj)

    if state.get("error") or not state.get("audio_path"):
        raise HTTPException(status_code=500, detail=state.get("error", "Pipeline failed"))

    audio_path = Path(state["audio_path"])
    with get_session(proj) as session:
        paper = Paper(
            title=state.get("title", upload_path.stem),
            authors=json.dumps([]),
            pdf_path=str(upload_path),
        )
        session.add(paper)
        session.flush()
        af = AudioFile(
            paper_id=paper.id,
            filename=audio_path.name,
            file_path=str(audio_path),
            tts_backend=state.get("tts_backend", cfg.tts_backend),
            tts_voice=state.get("tts_voice", cfg.tts_voice),
        )
        session.add(af)
        session.flush()
        audio_id = af.id

    return JSONResponse(
        {
            "status": "ok",
            "download_url": _dl_url(audio_id, proj),
            "title": state.get("title"),
            "num_pages": state.get("num_pages"),
        }
    )


# ─────────────────────────────────────────────────── enqueue (upload)


@router.post("/enqueue", summary="Enqueue a PDF conversion job (with progress tracking)")
async def enqueue_conversion(
    file: UploadFile | None = File(None, description="PDF file to convert"),
    preview_id: str | None = Form(
        None, description="Reuse extraction/pre-clean results from a prior /preview call"
    ),
    voice: str | None = Form(None, description="TTS voice override"),
    llm_provider: str | None = Form(None, description="LLM provider override"),
    llm_model: str | None = Form(None, description="LLM model override"),
    tts_backend: str | None = Form(None, description="TTS backend override"),
    project: str | None = Form(None, description="Project name"),
) -> JSONResponse:
    """Upload a PDF (or reuse a /preview) and return a job_id immediately; poll /status/{job_id}."""
    proj = _proj(project)
    cfg = get_settings()

    cached: dict | None = None
    if preview_id:
        cached = PREVIEWS.pop(preview_id, None)
        if cached is None:
            raise HTTPException(
                status_code=404, detail="Preview expired or not found — please re-upload the PDF."
            )
        upload_path = Path(cached["upload_path"])
        if not upload_path.exists():
            raise HTTPException(
                status_code=404, detail="Previewed file no longer available — please re-upload."
            )
        pdf_title_hint = cached["title"]
    elif file is not None:
        if not file.filename or not file.filename.lower().endswith(".pdf"):
            raise HTTPException(status_code=400, detail="Only PDF files are accepted.")
        dirs0 = cfg.get_project_dirs(proj)
        dirs0.ensure_dirs()
        upload_id = uuid.uuid4().hex[:8]
        upload_path = dirs0.upload_dir / f"{upload_id}_{file.filename}"
        contents = await file.read()
        upload_path.write_bytes(contents)
        pdf_title_hint = file.filename
    else:
        raise HTTPException(status_code=400, detail="Provide either a file or a preview_id.")

    dirs = cfg.get_project_dirs(proj)
    dirs.ensure_dirs()

    job_id = uuid.uuid4().hex
    job = _make_job(pdf_path=str(upload_path), pdf_title=pdf_title_hint)
    JOBS[job_id] = job
    run_id = _new_run_id(upload_path)
    job["run_id"] = run_id

    async def _run() -> None:
        effective_voice = voice
        try:
            if cached is not None:
                # Stage 1 – PDF extraction (from cache, already done during /preview)
                job.update(
                    stage="extracting", stage_label="Step 1/4 \u2500 PDF extraction", progress=10
                )
                _log(job, "Step 1/4 \u2500 PDF extraction (reused from preview)")
                raw_text = cached["raw_text"]
                num_pages = cached["num_pages"]
                title = cached["title"]
                raw_chars = len(raw_text)
                job["stats"].update(raw_chars=raw_chars, num_pages=num_pages, title=title)
                job["pdf_title"] = title
                _log(job, f"  \u2713 {num_pages} pages extracted, {raw_chars:,} chars (cached)")

                # Stage 2 – Heuristic pre-pass (from cache)
                job.update(
                    stage="preprocessing",
                    stage_label="Step 2/4 \u2500 Heuristic pre-cleaning",
                    progress=28,
                )
                _log(job, "Step 2/4 \u2500 Heuristic pre-cleaning (reused from preview)")
                precleaned = cached["preprocessed_text"]
                job["stats"]["precleaned_chars"] = len(precleaned)
                _log(
                    job,
                    f"  \u2713 {raw_chars:,} \u2192 {len(precleaned):,} chars after pre-pass",
                )
            else:
                # Stage 1 – PDF extraction
                job.update(
                    stage="extracting", stage_label="Step 1/4 \u2500 PDF extraction", progress=10
                )
                _log(job, "Step 1/4 \u2500 PDF extraction")
                pdf_result = await asyncio.to_thread(extract_text, str(upload_path))
                if job["cancelled"]:
                    job.update(status="cancelled", stage="cancelled", stage_label="Cancelled")
                    return
                raw_text = pdf_result.text
                num_pages = pdf_result.num_pages
                title = pdf_result.title or upload_path.stem
                raw_chars = len(raw_text)
                job["stats"].update(raw_chars=raw_chars, num_pages=num_pages, title=title)
                job["pdf_title"] = title
                _log(job, f"  \u2713 {num_pages} pages extracted, {raw_chars:,} chars")

                # Stage 2 – Heuristic pre-pass
                job.update(
                    stage="preprocessing",
                    stage_label="Step 2/4 \u2500 Heuristic pre-cleaning",
                    progress=28,
                )
                _log(job, "Step 2/4 \u2500 Heuristic pre-cleaning")
                precleaned = await asyncio.to_thread(heuristic_clean, raw_text)
                if job["cancelled"]:
                    job.update(status="cancelled", stage="cancelled", stage_label="Cancelled")
                    return
                job["stats"]["precleaned_chars"] = len(precleaned)
                _log(job, f"  \u2713 {raw_chars:,} \u2192 {len(precleaned):,} chars after pre-pass")

            # Stage 3 – LLM curation
            job.update(stage="curating", stage_label="Step 3/4 \u2500 LLM curation", progress=48)
            _log(job, "Step 3/4 \u2500 LLM curation")
            cfg2 = get_settings().model_copy()
            if llm_provider:
                cfg2.__dict__["llm_provider"] = llm_provider.lower()
            if llm_model:
                cfg2.__dict__["llm_model"] = llm_model
            if tts_backend:
                cfg2.__dict__["tts_backend"] = tts_backend
            if effective_voice:
                cfg2.__dict__["tts_voice"] = effective_voice

            def _cb_llm(msg: str):
                _log(job, f"  {msg}")

            curated = await asyncio.to_thread(llm_curate, precleaned, cfg2, _cb_llm)
            if job["cancelled"]:
                job.update(status="cancelled", stage="cancelled", stage_label="Cancelled")
                return
            job["stats"]["curated_chars"] = len(curated)
            _log(job, f"  \u2713 Curation complete \u2013 {len(curated):,} chars")

            # Checkpoint the curated text now, before TTS runs. If TTS fails
            # below (network issue, backend crash, etc.) this lets the job
            # be resumed via /resume/{run_id} without re-running the LLM.
            _save_job_checkpoint(
                run_id,
                proj,
                pdf_path=str(upload_path),
                title=title,
                status="curated",
                curated_text=curated,
                tts_backend=cfg2.tts_backend,
                tts_voice=cfg2.tts_voice,
                error=None,
            )

            # Stage 4 – TTS synthesis
            job.update(
                stage="synthesizing", stage_label="Step 4/4 \u2500 TTS synthesis", progress=72
            )
            _log(job, "Step 4/4 \u2500 TTS synthesis")
            _log(
                job,
                f"  Backend: {cfg2.tts_backend} \u00b7 Voice: {cfg2.tts_voice}"
                f" \u00b7 {len(curated):,} chars",
            )
            _save_job_checkpoint(run_id, proj, status="synthesizing", error=None)

            def _cb_tts(msg: str):
                _log(job, f"  {msg}")
                job["progress"] = min(92, job["progress"] + 1)

            audio_path = await asyncio.to_thread(
                synthesize,
                text=curated,
                output_dir=str(dirs.audio_dir),
                filename=run_id,
                settings=cfg2,
                progress_cb=_cb_tts,
            )
            if job["cancelled"]:
                job.update(status="cancelled", stage="cancelled", stage_label="Cancelled")
                return
            job["stats"]["audio_filename"] = audio_path.name
            _log(job, f"  \u2713 Audio saved: {audio_path}")

            # Save to DB
            job.update(stage="saving", stage_label="Saving to library", progress=95)
            _log(job, "Saving to library\u2026")
            with get_session(proj) as session:
                paper = Paper(
                    title=title,
                    authors=json.dumps([]),
                    pdf_path=str(upload_path),
                )
                session.add(paper)
                session.flush()
                af = AudioFile(
                    paper_id=paper.id,
                    filename=audio_path.name,
                    file_path=str(audio_path),
                    tts_backend=cfg2.tts_backend,
                    tts_voice=cfg2.tts_voice,
                )
                session.add(af)
                session.flush()
                audio_id = af.id
                paper_id = paper.id

            job["paper_id"] = paper_id
            _log(job, f"  \u2713 Saved (paper_id={paper_id}, audio_id={audio_id})")

            _save_job_checkpoint(
                run_id,
                proj,
                status="done",
                audio_file_id=audio_id,
                paper_id=paper_id,
                error=None,
            )

            # Save debug texts
            try:
                debug_dir = dirs.debug_dir
                debug_dir.mkdir(parents=True, exist_ok=True)
                run_dir = debug_dir / run_id
                run_dir.mkdir(parents=True, exist_ok=True)
                (run_dir / "1_raw.txt").write_text(raw_text or "", encoding="utf-8")
                (run_dir / "2_preprocessed.txt").write_text(precleaned or "", encoding="utf-8")
                (run_dir / "3_curated.txt").write_text(curated or "", encoding="utf-8")
                _log(job, f"  Debug texts saved \u2192 {run_dir}")
                _logger.info("Debug texts saved \u2192 %s", run_dir)
            except Exception as _dbg_exc:
                _log(job, f"  [warn] Could not save debug texts: {_dbg_exc}")
                _logger.warning("Could not save debug texts: %s", _dbg_exc, exc_info=True)

            job.update(
                status="done",
                stage="done",
                stage_label="Complete",
                progress=100,
                result={
                    "audio_id": audio_id,
                    "paper_id": paper_id,
                    "audio_filename": audio_path.name,
                    "download_url": _dl_url(audio_id, proj),
                    "title": title,
                    "num_pages": num_pages,
                },
            )
        except Exception as exc:
            job.update(status="error", stage="error", stage_label="Failed", error=str(exc))
            _log(job, f"  \u2717 Error: {exc}")
            _save_job_checkpoint(
                run_id,
                proj,
                pdf_path=str(upload_path),
                title=job.get("pdf_title"),
                status="failed",
                error=str(exc),
            )

    asyncio.create_task(_run())
    return JSONResponse({"job_id": job_id})


# ─────────────────────────────────────────────────── resume


@router.get("/resumable", summary="List interrupted jobs that can be resumed")
async def list_resumable_jobs(project: str | None = Query(None)) -> JSONResponse:
    """
    Jobs where curation finished but the overall run never reached "done" -
    i.e. there's saved curated text sitting unused. Surfaces these so the
    UI can offer a "resume" action instead of silently losing the work.
    """
    proj = _proj(project)
    with get_session(proj) as session:
        rows = (
            session.query(ConversionJob)
            .filter(
                ConversionJob.curated_text.isnot(None),
                ConversionJob.status != "done",
            )
            .order_by(ConversionJob.updated_at.desc())
            .all()
        )
        jobs = [
            {
                "run_id": r.run_id,
                "title": r.title,
                "status": r.status,
                "tts_backend": r.tts_backend,
                "tts_voice": r.tts_voice,
                "error": r.error,
                "updated_at": r.updated_at.isoformat() if r.updated_at else None,
            }
            for r in rows
        ]
    return JSONResponse({"jobs": jobs})


@router.post("/resume/{run_id}", summary="Resume a conversion from saved curated text")
async def resume_conversion(
    run_id: str,
    voice: str | None = Form(None),
    tts_backend: str | None = Form(None),
    project: str | None = Form(None),
) -> JSONResponse:
    """
    Skip straight to TTS synthesis using previously-saved curated text,
    instead of re-running PDF extraction + preprocessing + LLM curation.
    Returns a job_id pollable via the existing /status/{job_id} endpoint.
    """
    proj = _proj(project)
    with get_session(proj) as session:
        saved = session.query(ConversionJob).filter_by(run_id=run_id).one_or_none()
        if saved is None:
            raise HTTPException(status_code=404, detail="No job found for that run_id.")
        if not saved.curated_text:
            raise HTTPException(
                status_code=400,
                detail=f"Job {run_id!r} has no saved curated text (status={saved.status!r}).",
            )
        curated_text = saved.curated_text
        pdf_path = saved.pdf_path
        title = saved.title or Path(pdf_path).stem
        saved_backend = saved.tts_backend
        saved_voice = saved.tts_voice

    cfg = get_settings()
    dirs = cfg.get_project_dirs(proj)
    dirs.ensure_dirs()

    cfg2 = cfg.model_copy()
    cfg2.__dict__["tts_backend"] = tts_backend or saved_backend or cfg.tts_backend
    cfg2.__dict__["tts_voice"] = voice or saved_voice or cfg.tts_voice

    job_id = uuid.uuid4().hex
    job = _make_job(pdf_path=pdf_path, pdf_title=title)
    job["run_id"] = run_id
    job.update(
        stage="synthesizing",
        stage_label="Step 4/4 \u2500 TTS synthesis (resumed)",
        progress=72,
    )
    JOBS[job_id] = job

    async def _run_resume() -> None:
        try:
            _log(job, f"Resuming from saved curated text (run_id={run_id})")
            _log(
                job,
                f"  Backend: {cfg2.tts_backend} \u00b7 Voice: {cfg2.tts_voice}"
                f" \u00b7 {len(curated_text):,} chars",
            )
            _save_job_checkpoint(run_id, proj, status="synthesizing", error=None)

            def _cb_tts(msg: str):
                _log(job, f"  {msg}")
                job["progress"] = min(92, job["progress"] + 1)

            output_stem = uuid.uuid4().hex[:8]
            audio_path = await asyncio.to_thread(
                synthesize,
                text=curated_text,
                output_dir=str(dirs.audio_dir),
                filename=output_stem,
                settings=cfg2,
                progress_cb=_cb_tts,
            )
            if job["cancelled"]:
                job.update(status="cancelled", stage="cancelled", stage_label="Cancelled")
                return
            job["stats"]["audio_filename"] = audio_path.name
            _log(job, f"  \u2713 Audio saved: {audio_path}")

            job.update(stage="saving", stage_label="Saving to library", progress=95)
            with get_session(proj) as session:
                paper = Paper(
                    title=title,
                    authors=json.dumps([]),
                    pdf_path=pdf_path,
                )
                session.add(paper)
                session.flush()
                af = AudioFile(
                    paper_id=paper.id,
                    filename=audio_path.name,
                    file_path=str(audio_path),
                    tts_backend=cfg2.tts_backend,
                    tts_voice=cfg2.tts_voice,
                )
                session.add(af)
                session.flush()
                audio_id = af.id
                paper_id = paper.id

            job["paper_id"] = paper_id
            _save_job_checkpoint(
                run_id, proj, status="done", audio_file_id=audio_id, paper_id=paper_id, error=None
            )

            # Save debug text — only the curated stage is available on a
            # resumed run (extraction/pre-clean weren't re-run).
            try:
                dirs.debug_dir.mkdir(parents=True, exist_ok=True)
                run_dir = dirs.debug_dir / run_id
                run_dir.mkdir(parents=True, exist_ok=True)
                (run_dir / "3_curated.txt").write_text(curated_text or "", encoding="utf-8")
                _log(job, f"  Debug text saved \u2192 {run_dir}")
                _logger.info("Debug text saved \u2192 %s", run_dir)
            except Exception as _dbg_exc:
                _log(job, f"  [warn] Could not save debug text: {_dbg_exc}")
                _logger.warning("Could not save debug text: %s", _dbg_exc, exc_info=True)

            job.update(
                status="done",
                stage="done",
                stage_label="Complete",
                progress=100,
                result={
                    "audio_id": audio_id,
                    "paper_id": paper_id,
                    "audio_filename": audio_path.name,
                    "download_url": _dl_url(audio_id, proj),
                    "title": title,
                    "num_pages": None,
                },
            )
        except Exception as exc:
            job.update(status="error", stage="error", stage_label="Failed", error=str(exc))
            _log(job, f"  \u2717 Error: {exc}")
            _save_job_checkpoint(run_id, proj, status="failed", error=str(exc))

    asyncio.create_task(_run_resume())
    return JSONResponse({"job_id": job_id})


# ─────────────────────────────────────────────────── status / cancel / pdf


@router.get("/status/{job_id}", summary="Poll conversion job status")
async def get_job_status(job_id: str) -> JSONResponse:
    """Return current status, stage, progress, log, result when done."""
    job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found.")
    return JSONResponse(job)


@router.delete("/jobs/{job_id}", summary="Cancel a running conversion job")
async def cancel_job(job_id: str) -> JSONResponse:
    """Signal the job runner to stop after the current stage."""
    job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found.")
    if job["status"] == "running":
        job["cancelled"] = True
        job["stage_label"] = "Cancelling\u2026"
        _log(job, "Cancellation requested\u2026")
    return JSONResponse({"status": "cancel_requested", "job_id": job_id})


@router.get("/jobs/{job_id}/pdf", summary="Serve the PDF for an in-progress or completed job")
async def serve_job_pdf(job_id: str) -> FileResponse:
    """Stream the PDF associated with a conversion job (available as soon as
    uploaded/downloaded)."""
    job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found.")
    pdf_path = job.get("pdf_path")
    if not pdf_path or not Path(pdf_path).exists():
        raise HTTPException(status_code=404, detail="PDF not yet available.")
    return FileResponse(
        path=pdf_path,
        media_type="application/pdf",
        headers={"Content-Disposition": "inline"},
    )


# ─────────────────────────────────────────────────── download


@router.get("/download/{audio_id}", summary="Download generated audio file")
async def download_audio(
    audio_id: int,
    project: str | None = Query(None),
) -> FileResponse:
    """Stream the generated audio file."""
    with get_session(_proj(project)) as session:
        af = session.get(AudioFile, audio_id)
        if af is None:
            raise HTTPException(status_code=404, detail="Audio file not found.")
        file_path = Path(af.file_path)
        filename = af.filename

    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Audio file not found on disk.")

    media_type = "audio/mpeg" if filename.endswith(".mp3") else "audio/wav"
    return FileResponse(path=str(file_path), filename=filename, media_type=media_type)