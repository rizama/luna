# SPDX-License-Identifier: AGPL-3.0-or-later
# This file is part of Luna. See LICENSE and NOTICE at the repository root.

"""Isolated routes for the Analyze-Only, pre-render curation and export mode."""

import html
import importlib
import os
import re
from typing import Any, List, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from .clipper import analyze_service
from .clipper.caption_parser import MAX_TRANSCRIPT_BYTES

router = APIRouter()


def _app_module():
    return importlib.import_module("luna.app")


class AnalyzeStartRequest(BaseModel):
    url: str = ""
    local_video_id: Optional[str] = None
    num_clips: int = Field(5, ge=1, le=15)
    clip_language: str = "id"
    zero_api: Optional[bool] = None
    range_start: Any = None
    range_end: Any = None
    custom_transcript_id: Optional[str] = None


class ClipPatchRequest(BaseModel):
    start: Optional[float] = None
    end: Optional[float] = None
    marked: Optional[bool] = None
    title: Optional[str] = None


class DownloadRawRequest(BaseModel):
    clip_id: str
    start: float
    end: float


class RenderSelectedRequest(BaseModel):
    clip_ids: List[str]
    aspect_ratio: str = "9:16"
    workspace_name: str = "Analyze Picks"
    render_mode: str = "individual"
    compilation_title: Optional[str] = None
    branding: Any = None
    use_face_detect: bool = False
    framing_mode: str = "auto"


class SfxStorageRequest(BaseModel):
    path: str = ""


class SfxImportUrlRequest(BaseModel):
    url: str


def _raise_http(exc: Exception) -> None:
    if isinstance(exc, (analyze_service.AnalysisNotFoundError, analyze_service.ClipNotFoundError)):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if isinstance(exc, (analyze_service.AnalysisValidationError, ValueError)):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    raise HTTPException(status_code=500, detail=str(exc)) from exc


def _file_range_response(path: str, request: Request, media_type: str = "video/mp4") -> Response:
    try:
        file_size = os.path.getsize(path)
    except OSError as exc:
        raise HTTPException(status_code=404, detail="File not found") from exc
    range_header = (request.headers.get("range") or "").strip()
    if not range_header:
        return FileResponse(
            path,
            media_type=media_type,
            headers={
                "Accept-Ranges": "bytes",
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header)
    if not match or file_size <= 0:
        raise HTTPException(status_code=416, detail="Requested range not satisfiable")
    start_s, end_s = match.groups()
    if not start_s and not end_s:
        raise HTTPException(status_code=416, detail="Requested range not satisfiable")
    if not start_s:
        suffix = int(end_s)
        if suffix <= 0:
            raise HTTPException(status_code=416, detail="Requested range not satisfiable")
        start = max(0, file_size - suffix)
        end = file_size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else file_size - 1
        if end >= file_size:
            end = file_size - 1
    if start >= file_size or start > end:
        raise HTTPException(status_code=416, detail="Requested range not satisfiable")
    length = end - start + 1

    def _iter_range():
        with open(path, "rb") as fh:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    return StreamingResponse(
        _iter_range(),
        status_code=206,
        media_type=media_type,
        headers={
            "Accept-Ranges": "bytes",
            "Content-Range": f"bytes {start}-{end}/{file_size}",
            "Content-Length": str(length),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/analyze", response_class=HTMLResponse)
async def analyze_page():
    app_mod = _app_module()
    template_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates", "analyze.html")
    if os.path.isfile(template_path):
        try:
            with open(template_path, "r", encoding="utf-8") as fh:
                content = fh.read().replace("{{ASSET_VERSION}}", str(app_mod._asset_version()))
        except OSError as exc:
            return HTMLResponse(f"<h1>Analyze template could not be read: {html.escape(str(exc))}</h1>", status_code=500)
        try:
            headers = app_mod._html_headers()
        except Exception:
            headers = {"Cache-Control": "no-cache, no-store, must-revalidate"}
        return HTMLResponse(content=content, headers=headers)
    fallback = (
        "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        "<title>Analyze &amp; Curate</title></head><body style='font-family:system-ui;padding:2rem;background:#0b0b0f;color:#eee'>"
        "<h1>Analyze &amp; Curate</h1>"
        "<p>The Analyze page template is not installed yet. Backend API is available under "
        "<code>/api/analyze/*</code>.</p>"
        "<p><a style='color:#9cf' href='/'>Back to Luna</a></p></body></html>"
    )
    return HTMLResponse(content=fallback, status_code=404)


@router.post("/api/analyze/start")
async def api_analyze_start(req: AnalyzeStartRequest):
    try:
        return analyze_service.create_analysis_job(
            url=req.url,
            local_video_id=req.local_video_id,
            num_clips=req.num_clips,
            clip_language_value=req.clip_language,
            zero_api=req.zero_api,
            range_start=req.range_start,
            range_end=req.range_end,
            custom_transcript_id=req.custom_transcript_id,
        )
    except Exception as exc:
        _raise_http(exc)


@router.post("/api/analyze/upload-transcript")
async def api_analyze_upload_transcript(request: Request, filename: str = ""):
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_TRANSCRIPT_BYTES:
                raise HTTPException(status_code=400, detail="Transcript file exceeds the 5 MB limit.")
        except ValueError:
            pass
    data = await request.body()
    try:
        return analyze_service.upload_transcript(filename, data)
    except Exception as exc:
        _raise_http(exc)


@router.delete("/api/analyze/transcripts/{transcript_id}")
async def api_analyze_delete_transcript(transcript_id: str):
    try:
        analyze_service.delete_staged_transcript(transcript_id)
    except Exception as exc:
        _raise_http(exc)
    return {"ok": True}


async def _read_asset_upload(request: Request, filename: str, max_bytes: int, uploader):
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > max_bytes:
                raise HTTPException(status_code=400, detail="Uploaded file exceeds the size limit.")
        except ValueError:
            pass
    data = await request.body()
    if len(data) > max_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file exceeds the size limit.")
    try:
        return uploader(filename, data)
    except Exception as exc:
        _raise_http(exc)


@router.get("/api/analyze/assets")
async def api_analyze_assets():
    try:
        return analyze_service.list_branding_assets()
    except Exception as exc:
        _raise_http(exc)


@router.post("/api/analyze/assets/watermark")
async def api_analyze_upload_watermark(request: Request, filename: str = ""):
    return await _read_asset_upload(
        request, filename, 5 * 1024 * 1024, analyze_service.upload_branding_watermark
    )


@router.post("/api/analyze/assets/sfx")
async def api_analyze_upload_sfx(request: Request, filename: str = ""):
    return await _read_asset_upload(
        request, filename, 5 * 1024 * 1024, analyze_service.upload_branding_sfx
    )


@router.get("/api/analyze/assets/sfx/storage")
async def api_analyze_get_sfx_storage():
    try:
        return analyze_service.get_sfx_storage()
    except Exception as exc:
        _raise_http(exc)


@router.put("/api/analyze/assets/sfx/storage")
async def api_analyze_set_sfx_storage(req: SfxStorageRequest):
    try:
        return analyze_service.set_sfx_storage(req.path)
    except Exception as exc:
        _raise_http(exc)


@router.post("/api/analyze/assets/sfx/import-url")
async def api_analyze_import_sfx_url(req: SfxImportUrlRequest):
    try:
        return analyze_service.import_branding_sfx_url(req.url)
    except Exception as exc:
        _raise_http(exc)


@router.post("/api/analyze/assets/fonts")
async def api_analyze_upload_font(request: Request, filename: str = ""):
    return await _read_asset_upload(
        request, filename, 10 * 1024 * 1024, analyze_service.upload_branding_font
    )


@router.get("/api/analyze/assets/{kind}/{asset_id}/file")
async def api_analyze_asset_file(kind: str, asset_id: str, request: Request):
    try:
        path, media_type = analyze_service.resolve_branding_asset_file(kind, asset_id)
    except Exception as exc:
        _raise_http(exc)
    return _file_range_response(path, request, media_type=media_type)


@router.delete("/api/analyze/assets/{kind}/{asset_id}")
async def api_analyze_delete_asset(kind: str, asset_id: str):
    try:
        analyze_service.delete_branding_asset(kind, asset_id)
    except Exception as exc:
        _raise_http(exc)
    return {"ok": True}

@router.get("/api/analyze/jobs/{job_id}")
async def api_analyze_job(job_id: str):
    job = analyze_service.get_analysis_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@router.post("/api/analyze/jobs/{job_id}/cancel")
async def api_analyze_cancel(job_id: str):
    if not analyze_service.cancel_analysis_job(job_id):
        raise HTTPException(status_code=404, detail="Job not found")
    return {"ok": True, "job_id": job_id}


@router.get("/api/analyze/history")
async def api_analyze_history(q: str = ""):
    try:
        items = analyze_service.list_analysis_history(q)
    except Exception as exc:
        _raise_http(exc)
    return {"items": items}


@router.get("/api/analyze/render-jobs/{job_id}")
async def api_analyze_render_job(job_id: str):
    job = analyze_service.get_render_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Render job not found")
    return job


@router.get("/api/analyze/{analysis_id}")
async def api_analyze_get(analysis_id: str):
    try:
        return analyze_service.load_analysis(analysis_id)
    except Exception as exc:
        _raise_http(exc)


@router.delete("/api/analyze/{analysis_id}")
async def api_analyze_delete(analysis_id: str):
    try:
        analyze_service.delete_analysis(analysis_id)
    except Exception as exc:
        _raise_http(exc)
    return {"ok": True}


@router.get("/api/analyze/{analysis_id}/source")
async def api_analyze_source(analysis_id: str, request: Request):
    try:
        path = analyze_service.resolve_local_source(analysis_id)
    except Exception as exc:
        _raise_http(exc)
    return _file_range_response(path, request, media_type="video/mp4")


@router.patch("/api/analyze/{analysis_id}/clips/{clip_id}")
async def api_analyze_patch_clip(analysis_id: str, clip_id: str, req: ClipPatchRequest):
    updates = req.model_dump(exclude_none=True)
    try:
        return analyze_service.patch_analysis_clip(analysis_id, clip_id, updates)
    except Exception as exc:
        _raise_http(exc)


@router.get("/api/analyze/{analysis_id}/export")
async def api_analyze_export(
    analysis_id: str,
    format: str = "timestamps",
    scope: str = "all",
    ts_style: str = "only",
):
    try:
        content, media_type, filename = analyze_service.export_analysis(
            analysis_id,
            fmt=format,
            scope=scope,
            ts_style=ts_style,
        )
    except Exception as exc:
        _raise_http(exc)
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/api/analyze/{analysis_id}/download-raw")
async def api_analyze_download_raw(analysis_id: str, req: DownloadRawRequest):
    try:
        return analyze_service.download_raw_clip(analysis_id, req.clip_id, req.start, req.end)
    except Exception as exc:
        _raise_http(exc)


@router.get("/api/analyze/{analysis_id}/raw/{filename}")
async def api_analyze_raw(analysis_id: str, filename: str, request: Request):
    try:
        path = analyze_service.resolve_raw_file(analysis_id, filename)
    except Exception as exc:
        _raise_http(exc)
    return _file_range_response(path, request, media_type="video/mp4")


@router.post("/api/analyze/{analysis_id}/render-selected")
async def api_analyze_render_selected(analysis_id: str, req: RenderSelectedRequest):
    try:
        return analyze_service.create_render_job(
            analysis_id,
            req.clip_ids,
            aspect_ratio=req.aspect_ratio,
            workspace_name=req.workspace_name,
            render_mode=req.render_mode,
            compilation_title=req.compilation_title,
            branding=req.branding,
            use_face_detect=req.use_face_detect,
            framing_mode=req.framing_mode,
        )
    except Exception as exc:
        _raise_http(exc)
