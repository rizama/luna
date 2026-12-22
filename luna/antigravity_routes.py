# SPDX-License-Identifier: MIT
# This file is part of Luna. See LICENSE and NOTICE at the repository root.

"""Antigravity ACP settings routes: status, official login, connection test and manual profiles."""
import asyncio

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .clipper import antigravity_acp as acp

router = APIRouter()


class LoginRequest(BaseModel):
    profile: str = "default"


class LoginCompleteRequest(BaseModel):
    profile: str = "default"
    code: str = ""


class TestRequest(BaseModel):
    profile: str = "default"
    model: str = ""


class ProfileRequest(BaseModel):
    profile: str


def _profile_or_400(value: str) -> str:
    try:
        return acp.normalize_profile(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/api/antigravity/status")
async def api_antigravity_status(profile: str = ""):
    try:
        return await asyncio.to_thread(acp.get_status, profile or None)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/api/antigravity/login")
async def api_antigravity_login(req: LoginRequest):
    profile = _profile_or_400(req.profile)
    try:
        return await asyncio.to_thread(acp.start_login, profile)
    except acp.AntigravityError as exc:
        detail = str(exc)
        status = 409 if "already running" in detail else 500
        raise HTTPException(status_code=status, detail=detail)


@router.post("/api/antigravity/login/complete")
async def api_antigravity_login_complete(req: LoginCompleteRequest):
    profile = _profile_or_400(req.profile)
    try:
        return await asyncio.to_thread(acp.complete_login, profile, req.code)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except acp.AntigravityError as exc:
        detail = str(exc)
        if "No login is in progress" in detail:
            status = 409
        elif "timed out" in detail:
            status = 504
        else:
            status = 500
        raise HTTPException(status_code=status, detail=detail)


@router.get("/api/antigravity/models")
async def api_antigravity_models(profile: str = ""):
    resolved = _profile_or_400(profile or acp.antigravity_profile())
    try:
        return await asyncio.to_thread(acp.list_models, resolved)
    except acp.AntigravityError as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@router.post("/api/antigravity/test")
async def api_antigravity_test(req: TestRequest):
    profile = _profile_or_400(req.profile)
    try:
        return await asyncio.to_thread(acp.handshake, profile, req.model.strip())
    except acp.AntigravityError as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@router.post("/api/antigravity/profiles")
async def api_antigravity_profiles(req: ProfileRequest):
    try:
        profile = acp.ensure_profile(req.profile)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not create profile folder: {exc}")
    return {"ok": True, "profile": profile, "profiles": acp.list_profiles()}


def _install_env_persister():
    from . import app as app_module

    return app_module._update_env_file


@router.post("/api/antigravity/install")
async def api_antigravity_install():
    if not acp.is_install_supported():
        raise HTTPException(
            status_code=400,
            detail="Instalasi otomatis tidak didukung pada platform ini. Silakan install manual atau isi Binary Path.",
        )
    try:
        result = await asyncio.to_thread(acp.start_install, _install_env_persister())
    except acp.AntigravityError as exc:
        detail = str(exc)
        if "sedang berjalan" in detail:
            raise HTTPException(status_code=409, detail=detail)
        if "tidak didukung" in detail:
            raise HTTPException(status_code=400, detail=detail)
        raise HTTPException(status_code=500, detail=detail)
    return result


@router.get("/api/antigravity/install/{job_id}")
async def api_antigravity_install_status(job_id: str):
    try:
        job = acp.get_install_job(job_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if job is None:
        raise HTTPException(status_code=404, detail="Instalasi Antigravity CLI tidak ditemukan.")
    return job
