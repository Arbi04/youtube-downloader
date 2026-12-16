"""HTMX endpoints: Preview, Job and Batch lifecycle, and file delivery."""

from __future__ import annotations

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, Response
from starlette.background import BackgroundTask
from starlette.responses import FileResponse

from youtube_downloader.services.downloader import DownloadError
from youtube_downloader.services.jobs import (
    Batch,
    FileCheckout,
    Job,
    QueueFull,
    RetryUnavailable,
)
from youtube_downloader.services.youtube import (
    InvalidBatchItems,
    InvalidUrl,
    InvalidVideoId,
    PlaylistPreview,
    PresetUnavailable,
    UnknownPreset,
    fetch_preview,
    validate_batch,
    validate_job,
)

router = APIRouter()


def _error(request: Request, message: str, status_code: int = 200) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(
        request,
        "partials/error.html",
        {"message": message},
        status_code=status_code,
    )


def _render_job(request: Request, job: Job) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(
        request, "partials/progress.html", {"job": job}
    )


def _render_batch(
    request: Request,
    batch: Batch,
    error: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(
        request,
        "partials/batch.html",
        {"batch": batch, "error": error},
        status_code=status_code,
    )


def _file_response(
    checkout: FileCheckout | None, missing_message: str
) -> Response:
    if checkout is None:
        return HTMLResponse(missing_message, status_code=404)
    return FileResponse(
        checkout.path,
        media_type=checkout.media_type,
        filename=checkout.filename,
        background=BackgroundTask(checkout.release),
    )


@router.post("/preview", response_class=HTMLResponse)
def preview(request: Request, url: str = Form("")) -> HTMLResponse:
    try:
        shaped = fetch_preview(url, request.app.state.downloader)
    except InvalidUrl as exc:
        return _error(request, str(exc))
    except DownloadError as exc:
        return _error(request, exc.message)

    template = (
        "partials/playlist_preview.html"
        if isinstance(shaped, PlaylistPreview)
        else "partials/preview.html"
    )
    return request.app.state.templates.TemplateResponse(
        request, template, {"preview": shaped}
    )


@router.post("/jobs", response_class=HTMLResponse)
def start_job(
    request: Request,
    video_id: str = Form(...),
    preset: str = Form(...),
    max_height: str = Form(""),
) -> HTMLResponse:
    try:
        intake = validate_job(video_id, preset, max_height)
    except UnknownPreset:
        return _error(request, "That format is not available.", status_code=400)
    except InvalidVideoId as exc:
        return _error(request, str(exc), status_code=400)
    except PresetUnavailable as exc:
        return _error(request, str(exc), status_code=409)

    try:
        job = request.app.state.registry.submit(intake.video_id, intake.preset)
    except QueueFull as exc:
        return _error(request, str(exc), status_code=429)

    return _render_job(request, job)


@router.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_status(request: Request, job_id: str) -> HTMLResponse:
    job = request.app.state.registry.get(job_id)
    if job is None:
        return _error(request, "That download is gone.", status_code=404)
    return _render_job(request, job)


@router.post("/jobs/{job_id}/cancel", response_class=HTMLResponse)
def cancel_job(request: Request, job_id: str) -> HTMLResponse:
    job = request.app.state.registry.cancel(job_id)
    if job is None:
        return _error(request, "That download is gone.", status_code=404)
    return _render_job(request, job)


@router.get("/jobs/{job_id}/file")
def job_file(request: Request, job_id: str) -> Response:
    return _file_response(
        request.app.state.registry.checkout_file(job_id),
        "That file is no longer available.",
    )


@router.post("/batches", response_class=HTMLResponse)
def start_batch(
    request: Request,
    playlist_title: str = Form("Playlist"),
    preset: str = Form(...),
    items: str = Form("[]"),
) -> HTMLResponse:
    try:
        intake = validate_batch(playlist_title, preset, items)
    except UnknownPreset:
        return _error(request, "That format is not available.", status_code=400)
    except InvalidBatchItems as exc:
        return _error(request, str(exc))

    try:
        batch = request.app.state.registry.submit_batch(
            intake.playlist_title, intake.items, intake.preset
        )
    except QueueFull as exc:
        return _error(request, str(exc), status_code=429)

    return _render_batch(request, batch)


@router.get("/batches/{batch_id}", response_class=HTMLResponse)
def batch_status(request: Request, batch_id: str) -> HTMLResponse:
    batch = request.app.state.registry.get_batch(batch_id)
    if batch is None:
        return _error(request, "That batch is gone.", status_code=404)
    return _render_batch(request, batch)


@router.post("/batches/{batch_id}/retry", response_class=HTMLResponse)
def retry_batch(request: Request, batch_id: str) -> HTMLResponse:
    """Re-run the failed items inside the same Batch."""
    try:
        batch = request.app.state.registry.retry_batch(batch_id)
    except RetryUnavailable as exc:
        return _render_batch(request, exc.batch, error=str(exc), status_code=409)
    except QueueFull as exc:
        if exc.batch is None:
            return _error(request, str(exc), status_code=429)
        return _render_batch(request, exc.batch, error=str(exc), status_code=429)

    if batch is None:
        return _error(request, "That batch is gone.", status_code=404)
    return _render_batch(request, batch)


@router.post("/batches/{batch_id}/cancel", response_class=HTMLResponse)
def cancel_batch(request: Request, batch_id: str) -> HTMLResponse:
    batch = request.app.state.registry.cancel_batch(batch_id)
    if batch is None:
        return _error(request, "That batch is gone.", status_code=404)
    return _render_batch(request, batch)


@router.get("/batches/{batch_id}/zip")
def batch_zip(request: Request, batch_id: str) -> Response:
    return _file_response(
        request.app.state.registry.checkout_archive(batch_id),
        "That archive is no longer available.",
    )
