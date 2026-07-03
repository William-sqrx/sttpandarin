"""Screenshot -> clean pinyin/hanzi/English "paper" card generator.

Upload a screenshot of a Chinese poem/lyric card (pinyin above hanzi,
English translation below each line -- the common language-learning
social post format). For each upload the server:

  1. Sends the screenshot to an OpenAI vision model to transcribe the
     title + every line (hanzi, pinyin, English), filtering out
     surrounding social-media UI chrome (usernames, buttons, etc).
  2. Builds a detailed layout prompt from that structured text and
     renders it into a clean, minimal study card via OpenAI's
     image-generation model (gpt-image-1.5 by default).

Generation is asynchronous -- one background-thread job per uploaded
image, polled via /api/papergen/jobs/{id} -- so many screenshots can be
processed concurrently. UI lives at /papergen.
"""

from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

import requests
from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

# ----- Config (env-driven) ---------------------------------------------------

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_IMAGE_MODEL = os.getenv("OPENAI_IMAGE_MODEL", "gpt-image-1.5")
OPENAI_VISION_MODEL = os.getenv("OPENAI_VISION_MODEL", "gpt-4o")
OPENAI_BASE = os.getenv("OPENAI_BASE", "https://api.openai.com/v1")

APP_DIR = Path(__file__).resolve().parent
PG_DIR = APP_DIR / "papergen"
PG_DIR.mkdir(exist_ok=True)
STATIC_DIR = APP_DIR / "static"


# ----- Job tracking ------------------------------------------------------------

@dataclass
class PaperJob:
    id: str
    status: str = "pending"          # pending | reading | rendering | done | error
    error: str | None = None
    source_name: str = ""
    extracted: dict | None = None
    image_path: Path | None = None
    started_at: float = field(default_factory=time.time)


JOBS: dict[str, PaperJob] = {}
JOBS_LOCK = threading.Lock()


def _get_job(job_id: str) -> PaperJob:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    return job


def _prune_old_jobs(max_age_seconds: int = 3600) -> None:
    cutoff = time.time() - max_age_seconds
    with JOBS_LOCK:
        for jid in [j.id for j in JOBS.values() if j.started_at < cutoff]:
            job = JOBS.pop(jid, None)
            if job and job.image_path:
                job.image_path.unlink(missing_ok=True)


# ----- Step 1: vision extraction ------------------------------------------------

EXTRACT_SCHEMA = {
    "name": "lyric_card",
    "schema": {
        "type": "object",
        "properties": {
            "title_hanzi": {"type": "string"},
            "title_pinyin": {"type": "string"},
            "lines": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "hanzi": {"type": "string"},
                        "pinyin": {"type": "string"},
                        "english": {"type": "string"},
                    },
                    "required": ["hanzi", "pinyin", "english"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["title_hanzi", "title_pinyin", "lines"],
        "additionalProperties": False,
    },
    "strict": True,
}

EXTRACT_SYSTEM = """\
You transcribe Chinese-learning lyric/poem cards from screenshots (usually a \
TikTok or Instagram post showing pinyin above each hanzi character, and an \
English translation below each line).

Read the image carefully and transcribe ONLY the literary text -- the title \
and every line of the poem/lyric, in the order they appear top to bottom. \
Include a repeated line again if the image shows it twice (e.g. a chorus \
repeated verbatim). For each line give:
- hanzi: the exact Chinese characters
- pinyin: one romanized syllable per character, space-separated, WITH tone marks, in the same order as the hanzi
- english: the English translation shown for that line

Ignore everything that is not part of the poem/lyric card itself: usernames, \
captions, hashtags, like/comment/share/bookmark counts, app UI, buttons, \
timestamps, watermarks. Output nothing but the structured transcription.
"""


def _openai_extract(image_bytes: bytes, mime: str) -> dict:
    if not OPENAI_API_KEY:
        raise HTTPException(400, "OPENAI_API_KEY not configured on server")
    b64 = base64.b64encode(image_bytes).decode()
    headers = {
        "Authorization": f"Bearer {OPENAI_API_KEY}",
        "Content-Type": "application/json",
    }
    body = {
        "model": OPENAI_VISION_MODEL,
        "messages": [
            {"role": "system", "content": EXTRACT_SYSTEM},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Transcribe this lyric/poem card."},
                    {"type": "image_url",
                     "image_url": {"url": f"data:{mime};base64,{b64}"}},
                ],
            },
        ],
        "response_format": {"type": "json_schema", "json_schema": EXTRACT_SCHEMA},
    }
    try:
        r = requests.post(
            f"{OPENAI_BASE}/chat/completions",
            headers=headers, json=body, timeout=120,
        )
    except requests.RequestException as e:
        raise HTTPException(502, f"OpenAI request failed: {e}")
    if r.status_code != 200:
        raise HTTPException(502, f"OpenAI {r.status_code}: {r.text[:400]}")
    choices = r.json().get("choices") or []
    if not choices:
        raise HTTPException(502, f"OpenAI returned no choices: {r.text[:300]}")
    text = choices[0]["message"]["content"]
    try:
        data = json.loads(text)
    except (TypeError, json.JSONDecodeError) as e:
        raise HTTPException(502, f"OpenAI returned unparseable JSON: {e}")
    if not data.get("lines"):
        raise HTTPException(422, "no lyric/poem text found in this screenshot")
    return data


# ----- Step 2: render the paper --------------------------------------------------

def _build_render_prompt(data: dict) -> str:
    lines_block = "\n".join(
        f"Line {i + 1} -- pinyin: {ln['pinyin']} | hanzi: {ln['hanzi']} | "
        f"english: {ln['english']}"
        for i, ln in enumerate(data["lines"])
    )
    return f"""\
Design a clean, minimal Chinese-learning study card as a portrait poster: \
soft warm cream/off-white paper background, generous padding, everything \
centered.

The ONLY separation between text blocks is empty vertical whitespace. Do \
NOT draw any lines anywhere in the image -- no underlines, no horizontal \
rules, no dividers, no borders, no table grid, no boxes, no ruled/lined \
paper texture. The background is a single flat plain color with nothing \
on it but the text itself.

TITLE block at the top:
- Small grey pinyin syllable centered directly above each title hanzi character.
- Below that, the title hanzi in large bold black characters, evenly spaced.

Then, for EACH line of the poem below, repeat this exact 3-row layout as \
its own block, separated from neighboring blocks by blank space only \
(never a line):
- Row A: small grey pinyin syllables (with tone marks) in a clean sans-serif \
font, each syllable centered directly above its matching hanzi character.
- Row B: the hanzi characters directly below, large, bold, black, evenly \
spaced so each character lines up under its pinyin syllable.
- Row C: the English translation of that line, smaller grey/black italic \
text, centered below the hanzi row.

Render EXACTLY this text and nothing else -- no logos, no icons, no \
usernames, no watermark, no decorative borders, no extra commentary:

TITLE pinyin: {data['title_pinyin']}
TITLE hanzi: {data['title_hanzi']}

{lines_block}

Typography must be crisp and highly legible, like a well-typeset print \
piece -- not decorative, not painterly, no photo background, no texture \
besides a very subtle paper grain. Rows are distinguished only by font \
size, weight, and color -- never by a line, rule, underline, or border. \
Final check before rendering: the image must contain ZERO straight lines \
of any kind other than the strokes of the characters themselves."""


def _openai_generate_image(prompt: str) -> bytes:
    if not OPENAI_API_KEY:
        raise HTTPException(400, "OPENAI_API_KEY not configured on server")
    headers = {
        "Authorization": f"Bearer {OPENAI_API_KEY}",
        "Content-Type": "application/json",
    }
    body = {
        "model": OPENAI_IMAGE_MODEL,
        "prompt": prompt,
        "n": 1,
        "size": "1024x1536",
        "quality": "high",
        "output_format": "png",
    }
    try:
        r = requests.post(
            f"{OPENAI_BASE}/images/generations",
            headers=headers, json=body, timeout=300,
        )
    except requests.RequestException as e:
        raise HTTPException(502, f"OpenAI request failed: {e}")
    if r.status_code != 200:
        raise HTTPException(502, f"OpenAI {r.status_code}: {r.text[:400]}")
    payload = r.json().get("data") or []
    if not payload or not payload[0].get("b64_json"):
        raise HTTPException(502, f"OpenAI returned no image: {r.text[:300]}")
    return base64.b64decode(payload[0]["b64_json"])


# ----- Worker ------------------------------------------------------------------

def _run_job(job: PaperJob, image_bytes: bytes, mime: str) -> None:
    try:
        job.status = "reading"
        data = _openai_extract(image_bytes, mime)
        job.extracted = data

        job.status = "rendering"
        prompt = _build_render_prompt(data)
        png = _openai_generate_image(prompt)

        path = PG_DIR / f"{job.id}.png"
        path.write_bytes(png)
        job.image_path = path
        job.status = "done"
    except HTTPException as e:
        job.status = "error"
        job.error = str(e.detail)
    except Exception as e:  # noqa: BLE001
        job.status = "error"
        job.error = str(e)


# ----- Auth bridge ---------------------------------------------------------------

def _auth(request: Request) -> None:
    from app import _require_auth  # noqa: WPS433
    _require_auth(request)


# ----- Router + routes ------------------------------------------------------------

router = APIRouter()


@router.get("/papergen", response_class=HTMLResponse)
async def papergen_page(request: Request) -> Response:
    from app import _is_authed  # noqa: WPS433
    if not _is_authed(request):
        from fastapi.responses import RedirectResponse  # noqa: WPS433
        return RedirectResponse("/")
    return FileResponse(STATIC_DIR / "papergen.html")


@router.get("/api/papergen/config")
async def papergen_config(request: Request) -> JSONResponse:
    _auth(request)
    return JSONResponse({
        "openai_configured": bool(OPENAI_API_KEY),
        "image_model": OPENAI_IMAGE_MODEL,
        "vision_model": OPENAI_VISION_MODEL,
    })


@router.post("/api/papergen/jobs")
async def papergen_create_job(request: Request,
                              file: UploadFile = File(...)) -> JSONResponse:
    _auth(request)
    _prune_old_jobs()
    data = await file.read()
    if not data:
        raise HTTPException(400, "empty file")
    mime = file.content_type or "image/png"

    job = PaperJob(id=uuid.uuid4().hex, source_name=file.filename or "screenshot")
    with JOBS_LOCK:
        JOBS[job.id] = job

    threading.Thread(target=_run_job, args=(job, data, mime), daemon=True).start()
    return JSONResponse({"job_id": job.id})


@router.get("/api/papergen/jobs/{job_id}")
async def papergen_job_status(job_id: str, request: Request) -> JSONResponse:
    _auth(request)
    job = _get_job(job_id)
    return JSONResponse({
        "id": job.id,
        "status": job.status,
        "error": job.error,
        "source_name": job.source_name,
        "extracted": job.extracted,
        "has_image": bool(job.image_path and job.image_path.exists()),
    })


@router.get("/api/papergen/jobs/{job_id}/image")
async def papergen_job_image(job_id: str, request: Request) -> Response:
    _auth(request)
    job = _get_job(job_id)
    if not job.image_path or not job.image_path.exists():
        raise HTTPException(409, "image not ready")
    title = (job.extracted or {}).get("title_hanzi") or job.id
    safe = "".join(c for c in title if c not in '\\/:*?"<>|').strip() or job.id
    # Content-Disposition is a latin-1 header -- hanzi/pinyin titles don't fit,
    # so ship an ASCII-safe fallback name plus an RFC 5987 UTF-8 filename*.
    ascii_name = re.sub(r"[^A-Za-z0-9 _.-]", "_", safe).strip("_ ") or job.id
    encoded = quote(f"{safe}.png")
    return Response(
        content=job.image_path.read_bytes(),
        media_type="image/png",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": (
                f'inline; filename="{ascii_name}.png"; '
                f"filename*=UTF-8''{encoded}"
            ),
        },
    )
