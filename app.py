"""FastAPI app: password-gated UI for generating HSK TTS.

Endpoints:
- GET  /                    → login or main UI
- POST /login               → set session cookie
- POST /logout
- POST /api/words           → start a "words → MP3 folder" job (txt upload)
- POST /api/exam            → start a "HSK exam → audio pack" job (xlsx upload)
- GET  /api/jobs/{job_id}   → job progress JSON
- GET  /api/jobs/{job_id}/download → download zip when ready
- GET  /api/hsk/pack         → stream the whole HSK audio bank as a zip
"""

import base64
import csv
import http.client
import io
import json
import os
import random
import re
import secrets
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from itsdangerous import BadSignature, URLSafeSerializer
from pydantic import BaseModel

import db
import gemini_tts
from excel_parser import parse_instructions, parse_questions
from pinyin_util import annotate_with_pinyin, pinyin_options
from tts import (
    FEMALE_VOICES,
    MALE_VOICES,
    MODEL_DEFAULT,
    TTSError,
    build_segment,
    synthesize_piece_mp3,
)

VOICE_DEFAULT = FEMALE_VOICES[0]   # Aoede — the app's female voice
VOICE_MALE_DEFAULT = MALE_VOICES[0]  # Charon

APP_PASSWORD = os.getenv("APP_PASSWORD", "chinesely")
FISH_PASSWORD = os.getenv("FISH_PASSWORD", "michelle")
SESSION_SECRET = os.getenv("SESSION_SECRET", secrets.token_hex(32))
SESSION_COOKIE = "chinesely_session"
FISH_SESSION_COOKIE = "fish_session"
serializer = URLSafeSerializer(SESSION_SECRET, salt="auth")

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"

app = FastAPI(title="Chinesely TTS")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# The UI is a handful of static files served straight off disk, and a browser
# that heuristically caches them keeps showing a version of the page that no
# longer matches the API — the "Model: qwen3-tts-flash" box lived on in cached
# HTML for a day after it was deleted. Revalidate every load; ETag still makes
# an unchanged file a 304.
@app.middleware("http")
async def _revalidate_ui(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path == "/" or path.startswith("/static") or path.endswith((".html", ".js", ".css")):
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
    return response


# ----- auth helpers -----

def _is_authed(request: Request) -> bool:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return False
    try:
        data = serializer.loads(token)
    except BadSignature:
        return False
    return isinstance(data, dict) and data.get("ok") is True


def _require_auth(request: Request) -> None:
    if not _is_authed(request):
        raise HTTPException(status_code=401, detail="not authenticated")


def _is_fish_authed(request: Request) -> bool:
    token = request.cookies.get(FISH_SESSION_COOKIE)
    if not token:
        return False
    try:
        data = serializer.loads(token)
    except BadSignature:
        return False
    return isinstance(data, dict) and data.get("fish") is True


def _require_fish_auth(request: Request) -> None:
    if not _is_fish_authed(request):
        raise HTTPException(status_code=401, detail="not authenticated")


# ----- job tracking -----

@dataclass
class Job:
    id: str
    kind: str                                # "words" | "exam"
    total: int = 0
    done: int = 0
    status: str = "pending"                  # pending | running | done | error
    error: str | None = None
    result_bytes: bytes | None = None
    result_filename: str = "output.zip"
    started_at: float = field(default_factory=time.time)
    current: str = ""                        # last thing being processed (for UI)
    reused: int = 0                          # words taken from the HSK audio bank


JOBS: dict[str, Job] = {}
JOBS_LOCK = threading.Lock()


def _get_job(job_id: str) -> Job:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    return job


def _prune_old_jobs(max_age_seconds: int = 3600) -> None:
    """Drop finished jobs an hour after they started. A still-running one is
    kept whatever its age — a few thousand words takes longer than the hour,
    and dropping its record would leave the worker with nowhere to report."""
    cutoff = time.time() - max_age_seconds
    with JOBS_LOCK:
        stale = [
            j.id for j in JOBS.values()
            if j.started_at < cutoff and j.status in ("done", "error")
        ]
        for jid in stale:
            JOBS.pop(jid, None)


# ----- routes -----

@app.get("/", response_class=HTMLResponse)
async def index(request: Request) -> Response:
    if not _is_authed(request):
        return FileResponse(STATIC_DIR / "login.html")
    return FileResponse(STATIC_DIR / "index.html")


@app.post("/login")
async def login(password: str = Form(...)) -> Response:
    if password != APP_PASSWORD:
        return RedirectResponse(url="/?error=1", status_code=303)
    token = serializer.dumps({"ok": True})
    resp = RedirectResponse(url="/", status_code=303)
    resp.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        secure=False,
        samesite="lax",
        max_age=60 * 60 * 24 * 7,
    )
    return resp


@app.post("/logout")
async def logout() -> Response:
    resp = RedirectResponse(url="/", status_code=303)
    resp.delete_cookie(SESSION_COOKIE)
    return resp


@app.post("/fish-login")
async def fish_login(password: str = Form(...)) -> Response:
    if password != FISH_PASSWORD:
        return RedirectResponse(url="/?tab=fish&error=1", status_code=303)
    token = serializer.dumps({"fish": True})
    resp = RedirectResponse(url="/fishgen", status_code=303)
    resp.set_cookie(
        FISH_SESSION_COOKIE,
        token,
        httponly=True,
        secure=False,
        samesite="lax",
        max_age=60 * 60 * 24 * 7,
    )
    return resp


@app.get("/api/defaults")
async def defaults(request: Request) -> JSONResponse:
    _require_auth(request)
    return JSONResponse({
        "female_voices": FEMALE_VOICES,
        "male_voices": MALE_VOICES,
        "model": MODEL_DEFAULT,
        "has_api_key": True,   # Cloud TTS auths with the server's service account
    })


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str, request: Request) -> JSONResponse:
    _require_auth(request)
    job = _get_job(job_id)
    return JSONResponse({
        "id": job.id,
        "kind": job.kind,
        "status": job.status,
        "total": job.total,
        "done": job.done,
        "current": job.current,
        "reused": job.reused,
        "error": job.error,
        "filename": job.result_filename,
    })


@app.get("/api/jobs/{job_id}/download")
async def download_job(job_id: str, request: Request) -> Response:
    _require_auth(request)
    job = _get_job(job_id)
    if job.status != "done" or not job.result_bytes:
        raise HTTPException(status_code=409, detail="job not ready")
    return Response(
        content=job.result_bytes,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{job.result_filename}"'},
    )


# ----- utils -----

SAFE_FN_RE = re.compile(r'[\\/:*?"<>|\0]')


def _safe_filename(s: str, max_len: int = 80) -> str:
    s = SAFE_FN_RE.sub("_", s).strip()
    return s[:max_len] or "untitled"


# ----- word-list job -----

def _parse_words(raw: str) -> list[str]:
    words: list[str] = []
    seen = set()
    for line in raw.replace("\r", "\n").splitlines():
        w = line.strip()
        if not w or w in seen:
            continue
        seen.add(w)
        words.append(w)
    return words


@app.post("/api/words")
async def start_words_job(
    request: Request,
    file: UploadFile | None = File(None),
    text: str = Form(""),
    voice: str = Form(VOICE_DEFAULT),
    model: str = Form(MODEL_DEFAULT),
    speed: float = Form(1.0),
    tail_pad: float = Form(0.3),
    throttle_seconds: float = Form(1.0),
    reuse_bank: bool = Form(False),
) -> JSONResponse:
    _require_auth(request)
    _prune_old_jobs()

    raw = text or ""
    stem = "words"
    if file is not None and file.filename:
        raw = (await file.read()).decode("utf-8-sig", errors="replace")
        stem = Path(file.filename).stem
    words = _parse_words(raw)
    if not words:
        raise HTTPException(status_code=400, detail="no words given")

    job = Job(id=uuid.uuid4().hex, kind="words", total=len(words))
    job.result_filename = f"{stem}_mp3.zip"
    with JOBS_LOCK:
        JOBS[job.id] = job

    def worker() -> None:
        job.status = "running"
        try:
            buf = io.BytesIO()
            manifest = io.StringIO()
            rows = csv.writer(manifest)
            rows.writerow(["word", "file", "source", "pinyin", "english"])
            used: set[str] = set()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for word in words:
                    job.current = word
                    # A word already in the HSK bank is re-used as-is: same
                    # recording as the old pack, no TTS call, no throttle wait.
                    hit = None
                    if reuse_bank:
                        try:
                            hit = db.find_audio_by_chinese(word)
                        except Exception:
                            hit = None
                    if hit:
                        name = db.audio_filename(word, hit["pinyin"], used)
                        zf.writestr(name, hit["audio"])
                        source = f"bank (HSK{hit['level']})"
                        if hit.get("readings", 1) > 1:
                            source += f" — {hit['readings']} readings, check"
                        rows.writerow([word, name, source, hit["pinyin"], hit["english"]])
                        job.reused += 1
                        job.done += 1
                        continue
                    try:
                        mp3 = build_segment(
                            pieces=[(word, voice)],
                            model=model,
                            speed=speed,
                            gap_between_speakers=0,
                            repeat=1,
                            tail_pad=tail_pad,
                        )
                        name = db.audio_filename(word, "", used)
                        zf.writestr(name, mp3)
                        # what actually spoke it, not what a stale form posted
                        rows.writerow([word, name,
                                       f"{gemini_tts.normalize_model(model)} / {gemini_tts.normalize_voice(voice)}",
                                       "", ""])
                    except Exception as e:
                        zf.writestr(
                            f"_errors/{_safe_filename(word)}.txt",
                            f"Failed: {e}\n",
                        )
                        rows.writerow([word, "", f"FAILED: {e}", "", ""])
                    job.done += 1
                    if throttle_seconds > 0:
                        time.sleep(throttle_seconds)
                zf.writestr("manifest.csv", manifest.getvalue())
            job.result_bytes = buf.getvalue()
            job.status = "done"
            job.current = ""
        except Exception as e:
            job.status = "error"
            job.error = str(e)

    threading.Thread(target=worker, daemon=True).start()
    return JSONResponse({"job_id": job.id})


# ----- HSK browser (MongoDB) -----


class WordEditBody(BaseModel):
    pinyin: str | None = None
    english: str | None = None


class RegenBody(BaseModel):
    pinyin: str | None = None   # optional override: saved + used as hint for TTS
    voice: str = VOICE_DEFAULT
    model: str = MODEL_DEFAULT
    speed: float = 1.0
    tail_pad: float = 0.3


class _ZipSink(io.RawIOBase):
    """Write-only sink whose bytes are drained straight to the client, so the
    audio pack streams out of Mongo instead of being built in the dyno's RAM
    (the whole bank is ~100 MB; the free plan has 512 MB). Deliberately not
    seekable — ZipFile then emits data descriptors and never rewinds."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def writable(self) -> bool:
        return True

    def write(self, b) -> int:
        self._buf += b
        return len(b)

    def drain(self) -> bytes:
        chunk = bytes(self._buf)
        del self._buf[:]
        return chunk


def _zip_stream(entries):
    """entries: iterable of (name, bytes) → generator of zip chunks."""
    sink = _ZipSink()
    # mp3 is already compressed: STORED keeps a 100 MB pack CPU-free.
    with zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED) as zf:
        for name, data in entries:
            zf.writestr(name, data)
            chunk = sink.drain()
            if chunk:
                yield chunk
    yield sink.drain()


@app.get("/api/hsk/counts")
async def hsk_counts(request: Request) -> JSONResponse:
    _require_auth(request)
    return JSONResponse({"counts": {lv: db.count_level_words(lv) for lv in db.list_levels()}})


@app.get("/api/hsk/pack")
async def hsk_pack(request: Request, levels: str = "1,2,3,4,5,6") -> Response:
    """The existing HSK 1-6 word audio, zipped: HSK<level>/<hanzi>.mp3 plus a
    manifest.csv. Nothing is generated here — it is the bank as it stands."""
    _require_auth(request)
    valid = db.list_levels()
    wanted = [l.strip() for l in levels.split(",") if l.strip() in valid]
    if not wanted:
        raise HTTPException(status_code=400, detail="no valid levels")

    def entries():
        manifest = io.StringIO()
        rows = csv.writer(manifest)
        rows.writerow(["level", "chinese", "pinyin", "english", "indonesian", "file"])
        for level in wanted:
            used: set[str] = set()
            for r in db.iter_level_audio(level):
                if not r["audio"]:
                    continue
                name = f"HSK{level}/" + db.audio_filename(r["chinese"], r["pinyin"], used)
                rows.writerow([level, r["chinese"], r["pinyin"], r["english"],
                               r["indonesian"], name])
                yield name, r["audio"]
        yield "manifest.csv", manifest.getvalue().encode("utf-8-sig")

    span = f"HSK{wanted[0]}" if len(wanted) == 1 else f"HSK{wanted[0]}-{wanted[-1]}"
    return StreamingResponse(
        _zip_stream(entries()),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{span}-mp3.zip"'},
    )


@app.get("/api/hsk/levels")
async def hsk_levels(request: Request) -> JSONResponse:
    _require_auth(request)
    return JSONResponse({"levels": db.list_levels()})


@app.get("/api/hsk/lessons")
async def hsk_lessons(level: str, request: Request) -> JSONResponse:
    _require_auth(request)
    if level not in db.list_levels():
        raise HTTPException(status_code=400, detail="level must be 1–6")
    try:
        lessons = db.list_lessons(level)
    except db.DBError as e:
        raise HTTPException(status_code=500, detail=str(e))
    return JSONResponse({"lessons": lessons})


@app.get("/api/hsk/lessons/{lesson_id}/words")
async def hsk_lesson_words(lesson_id: str, request: Request) -> JSONResponse:
    _require_auth(request)
    try:
        data = db.get_lesson_words(lesson_id)
    except db.DBError as e:
        raise HTTPException(status_code=404, detail=str(e))
    for w in data["words"]:
        w["pinyinOptions"] = pinyin_options(w["chinese"], w["pinyin"])
    return JSONResponse(data)


@app.get("/api/hsk/words/{word_id}/audio")
async def hsk_word_audio(word_id: str, request: Request) -> Response:
    _require_auth(request)
    try:
        audio = db.get_word_audio(word_id)
    except db.DBError as e:
        raise HTTPException(status_code=500, detail=str(e))
    if not audio:
        raise HTTPException(status_code=404, detail="no audio for this word")
    return Response(
        content=audio,
        media_type="audio/mpeg",
        headers={"Cache-Control": "no-store"},
    )


@app.patch("/api/hsk/words/{word_id}")
async def hsk_word_edit(
    word_id: str,
    body: WordEditBody,
    request: Request,
) -> JSONResponse:
    _require_auth(request)
    try:
        updated = db.update_word_fields(
            word_id,
            pinyin=body.pinyin,
            english=body.english,
        )
    except db.DBError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return JSONResponse(updated)


@app.post("/api/hsk/words/{word_id}/regenerate")
async def hsk_word_regenerate(
    word_id: str,
    body: RegenBody,
    request: Request,
) -> JSONResponse:
    _require_auth(request)
    word = db.get_word(word_id)
    if not word or not word["chinese"]:
        raise HTTPException(status_code=404, detail="word not found")

    # Save pinyin override (if provided) before regenerating so the DB reflects
    # the user's intent even if TTS fails midway.
    pinyin_for_tts = word["pinyin"]
    if body.pinyin is not None and body.pinyin.strip():
        pinyin_for_tts = body.pinyin.strip()
        db.update_word_fields(word_id, pinyin=pinyin_for_tts)

    text = annotate_with_pinyin(word["chinese"], pinyin_for_tts) if pinyin_for_tts else word["chinese"]

    try:
        mp3 = synthesize_piece_mp3(
            text=text,
            voice=body.voice,
            model=body.model,
            speed=body.speed,
            tail_pad_seconds=body.tail_pad,
        )
    except TTSError as e:
        raise HTTPException(status_code=502, detail=f"TTS failed: {e}")

    try:
        db.update_word_audio(word_id, mp3)
    except db.DBError as e:
        raise HTTPException(status_code=500, detail=str(e))

    return JSONResponse({
        "ok": True,
        "bytes": len(mp3),
        "pinyin": pinyin_for_tts,
    })


# ----- exam job -----

@app.post("/api/exam")
async def start_exam_job(
    request: Request,
    file: UploadFile = File(...),
    female_voice: str = Form(VOICE_DEFAULT),
    male_voice: str = Form(VOICE_MALE_DEFAULT),
    model: str = Form(MODEL_DEFAULT),
    speed: float = Form(1.0),
    tail_pad: float = Form(0.3),
    gap_between_speakers: float = Form(0.6),
    gap_between_repeats: float = Form(1.0),
    part12_repeat: int = Form(2),
    part3_repeat: int = Form(2),
    part4_repeat: int = Form(1),
    throttle_seconds: float = Form(1.0),
    include_instructions: bool = Form(True),
) -> JSONResponse:
    _require_auth(request)
    _prune_old_jobs()

    # Save xlsx to a temp file for openpyxl
    raw = await file.read()
    tmp = APP_DIR / f"_upload_{uuid.uuid4().hex}.xlsx"
    tmp.write_bytes(raw)
    try:
        questions = parse_questions(tmp)
        instructions = parse_instructions(tmp) if include_instructions else []
    except Exception as e:
        tmp.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=f"Excel parse error: {e}")
    tmp.unlink(missing_ok=True)

    if not questions:
        raise HTTPException(status_code=400, detail="no questions found in Excel")

    total = len(questions) + len(instructions)
    job = Job(id=uuid.uuid4().hex, kind="exam", total=total)
    job.result_filename = f"{Path(file.filename or 'hsk').stem}_audio.zip"
    with JOBS_LOCK:
        JOBS[job.id] = job

    def worker() -> None:
        job.status = "running"
        try:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for q in questions:
                    label = f"{q.paper} / Q{q.number:02d} (Part {q.part})"
                    job.current = label
                    try:
                        if q.part in (1, 2):
                            # Repeat the same sentence with female then male alternation
                            pieces = [(q.text_a, female_voice), (q.text_a, male_voice)]
                            # Each voice once per "run", repeat = 1 (two pieces already cover the 2x).
                            # Map user's "part12_repeat" setting by chaining pieces.
                            # If user wants 2 reads (default), pieces as-is gives female+male.
                            # If they want e.g. 4 reads, extend.
                            extra_reads = max(1, part12_repeat) - 2
                            for i in range(extra_reads):
                                pieces.append((q.text_a, female_voice if i % 2 == 0 else male_voice))
                            mp3 = build_segment(
                                pieces=pieces,
                                model=model,
                                speed=speed,
                                gap_between_speakers=gap_between_speakers,
                                repeat=1,
                                gap_between_repeats=gap_between_repeats,
                                tail_pad=tail_pad,
                            )
                        elif q.part == 3:
                            pieces = [(q.text_a, female_voice), (q.text_b, male_voice)]
                            mp3 = build_segment(
                                pieces=pieces,
                                model=model,
                                speed=speed,
                                gap_between_speakers=gap_between_speakers,
                                repeat=max(1, part3_repeat),
                                gap_between_repeats=gap_between_repeats,
                                tail_pad=tail_pad,
                            )
                        else:  # part 4
                            pieces = [(q.text_a, male_voice), (q.text_b, female_voice)]
                            mp3 = build_segment(
                                pieces=pieces,
                                model=model,
                                speed=speed,
                                gap_between_speakers=gap_between_speakers,
                                repeat=max(1, part4_repeat),
                                gap_between_repeats=gap_between_repeats,
                                tail_pad=tail_pad,
                            )
                        folder = f"{_safe_filename(q.paper)}/Part{q.part}"
                        filename = f"Q{q.number:02d}.mp3"
                        zf.writestr(f"{folder}/{filename}", mp3)
                    except Exception as e:
                        zf.writestr(
                            f"_errors/{_safe_filename(q.paper)}_Q{q.number:02d}.txt",
                            f"Failed: {e}\n",
                        )
                    job.done += 1
                    if throttle_seconds > 0:
                        time.sleep(throttle_seconds)

                for ins in instructions:
                    job.current = f"Instruction {ins.index}"
                    try:
                        mp3 = build_segment(
                            pieces=[(ins.text, female_voice)],
                            model=model,
                            speed=speed,
                            gap_between_speakers=0,
                            repeat=1,
                            tail_pad=tail_pad,
                        )
                        zf.writestr(f"Instructions/I{ins.index:02d}.mp3", mp3)
                    except Exception as e:
                        zf.writestr(f"_errors/Instruction_{ins.index:02d}.txt", f"Failed: {e}\n")
                    job.done += 1
                    if throttle_seconds > 0:
                        time.sleep(throttle_seconds)

            job.result_bytes = buf.getvalue()
            job.status = "done"
            job.current = ""
        except Exception as e:
            job.status = "error"
            job.error = str(e)

    threading.Thread(target=worker, daemon=True).start()
    return JSONResponse({"job_id": job.id})


# ============================================================
# Fish Studio — sprite generation via PixelLab
# ============================================================

try:
    from PIL import Image as _PILImage
    _PIL_OK = True
except ImportError:
    _PIL_OK = False

PIXELLAB_SECRET = os.getenv("PIXELLAB_SECRET", "")
SPRITES_DIR = APP_DIR / "sprites"
SPRITES_DIR.mkdir(exist_ok=True)

_FS_FRAME  = 256
_FS_FRAMES = 8
_FS_GENS   = 3
_FS_ACTION = (
    "the fish gently swims in place, side view. "
    "keep every body part exactly as in the reference: same fins, same eyes, same tail, same shape. "
    "do not add any new body parts. do not add fins. do not add bubbles. do not add anything. "
    "no new elements. no bubbles. no extra fins. no extra features. "
    "only the body gently undulates as if swimming. "
    "no color change. 0 color change. body color stays exactly the same. "
    "no blink. no shadow."
)


def _pl_headers() -> dict:
    return {"Content-Type": "application/json",
            "Authorization": f"Bearer {PIXELLAB_SECRET}"}


def _pl_poll(job_id: str) -> dict:
    deadline = time.time() + 360
    while time.time() < deadline:
        conn = http.client.HTTPSConnection("api.pixellab.ai", timeout=30)
        conn.request("GET", f"/v2/background-jobs/{job_id}", headers=_pl_headers())
        res = conn.getresponse(); body = res.read(); conn.close()
        if res.status != 200:
            raise RuntimeError(f"poll {res.status}: {body.decode()[:200]}")
        pl = json.loads(body)
        st = pl.get("status")
        if st == "completed":
            return pl.get("last_response") or pl
        if st in ("failed", "error", "cancelled"):
            # Surface PixelLab's failure reason so we can diagnose. The
            # error detail can live in any of these fields depending on
            # the failure mode: "error", "error_message", "message", or
            # nested under "last_response".
            last = pl.get("last_response") or {}
            detail = (
                pl.get("error") or pl.get("error_message")
                or pl.get("message") or last.get("error")
                or last.get("error_message") or last.get("message")
                or json.dumps(pl)[:300]
            )
            raise RuntimeError(f"PixelLab job {job_id} {st}: {detail}")
        time.sleep(3)
    raise RuntimeError("PixelLab job timed out")


def _generate_one(ref_png: bytes, action: str | None = None) -> tuple[bytes, int, int]:
    if not _PIL_OK:
        raise RuntimeError("Pillow not installed — pip install Pillow")

    img = _PILImage.open(io.BytesIO(ref_png)).convert("RGBA")
    if img.size != (_FS_FRAME, _FS_FRAME):
        img = img.resize((_FS_FRAME, _FS_FRAME), _PILImage.NEAREST)

    ref_pal = img.convert("RGB").quantize(colors=256, method=_PILImage.Quantize.MEDIANCUT)

    def _lock(f):
        r, g, b, a = f.split()
        snapped = (_PILImage.merge("RGB", (r, g, b))
                             .quantize(palette=ref_pal, dither=_PILImage.Dither.NONE)
                             .convert("RGB").convert("RGBA"))
        snapped.putalpha(a)
        return snapped

    def _call_pl(start_img):
        buf = io.BytesIO(); start_img.save(buf, format="PNG")
        b64 = {"type": "base64",
               "base64": f"data:image/png;base64,{base64.b64encode(buf.getvalue()).decode()}",
               "format": "png"}
        payload = json.dumps({
            "first_frame": b64, "last_frame": b64,
            "action": action or _FS_ACTION, "frame_count": _FS_FRAMES,
            "no_background": True, "seed": random.randint(1, 2 ** 31 - 1),
        })
        conn = http.client.HTTPSConnection("api.pixellab.ai", timeout=30)
        conn.request("POST", "/v2/animate-with-text-v3", payload, _pl_headers())
        res = conn.getresponse(); body = res.read(); conn.close()
        if res.status not in (200, 202):
            raise RuntimeError(f"PixelLab {res.status}: {body.decode()[:200]}")
        start = json.loads(body)
        job_id = start.get("background_job_id")
        if not job_id:
            raise RuntimeError(f"no background_job_id — keys: {list(start.keys())}")
        data = _pl_poll(job_id)
        items = (data.get("images") or data.get("frames") or
                 (data.get("data") if isinstance(data.get("data"), list) else None))
        if not items:
            raise RuntimeError(f"unexpected API shape: {list(data.keys())}")
        raw_frames = []
        for item in items:
            raw = item if isinstance(item, str) else (
                item.get("base64") or item.get("image") or item.get("b64_json") or "")
            if raw.startswith("data:"):
                raw = raw.split(",", 1)[1]
            f = _PILImage.open(io.BytesIO(base64.b64decode(raw))).convert("RGBA")
            raw_frames.append(f)
        return [_lock(f) for f in raw_frames]

    locked = _call_pl(img)

    # 8 animation frames + repeat of frame 0 as the closing frame so the
    # loop is seamless (last frame == first frame).
    all_frames = locked + [locked[0]]
    n = len(all_frames)
    # Use actual frame dimensions returned by PixelLab (not a hardcoded constant).
    fW, fH = all_frames[0].size
    sheet = _PILImage.new("RGBA", (n * fW, fH), (0, 0, 0, 0))
    for i, f in enumerate(all_frames):
        sheet.paste(f, (i * fW, 0))
    out = io.BytesIO(); sheet.save(out, format="PNG")
    return out.getvalue(), n, fW


@dataclass
class _SpriteJob:
    id: str
    total: int = _FS_GENS
    done: int = 0
    status: str = "pending"
    error: str | None = None
    completed: list = field(default_factory=list)
    started_at: float = field(default_factory=time.time)


_SJOBS: dict[str, _SpriteJob] = {}
_SJOBS_LOCK = threading.Lock()


@app.get("/api/sprite/list")
async def sprite_list(request: Request) -> JSONResponse:
    _require_auth(request)
    sprites = []
    for p in sorted(SPRITES_DIR.glob("*/meta.json"),
                    key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            sprites.append(json.loads(p.read_text()))
        except Exception:
            pass
    return JSONResponse({"sprites": sprites})


@app.get("/api/sprite/jobs/{job_id}")
async def sprite_job_status(job_id: str, request: Request) -> JSONResponse:
    _require_auth(request)
    with _SJOBS_LOCK:
        sj = _SJOBS.get(job_id)
    if not sj:
        raise HTTPException(404, "job not found")
    return JSONResponse({"status": sj.status, "done": sj.done,
                         "total": sj.total, "completed": sj.completed,
                         "error": sj.error})


@app.post("/api/sprite/generate")
async def sprite_generate(request: Request, file: UploadFile = File(...)) -> JSONResponse:
    _require_auth(request)
    if not PIXELLAB_SECRET:
        raise HTTPException(400, "PIXELLAB_SECRET not configured on server")
    ref_bytes = await file.read()
    fname = file.filename or "fish.png"

    sj = _SpriteJob(id=uuid.uuid4().hex)
    with _SJOBS_LOCK:
        _SJOBS[sj.id] = sj

    def worker() -> None:
        sj.status = "running"
        for _ in range(_FS_GENS):
            try:
                sheet_bytes, n_frames, frame_w = _generate_one(ref_bytes)
                sid = uuid.uuid4().hex
                d = SPRITES_DIR / sid
                d.mkdir(parents=True, exist_ok=True)
                (d / "sheet.png").write_bytes(sheet_bytes)
                meta = {"id": sid, "name": fname, "cols": n_frames,
                        "rows": 1, "total": n_frames, "frameW": frame_w, "frameH": frame_w,
                        "created_at": time.time()}
                (d / "meta.json").write_text(json.dumps(meta))
                sj.completed.append(meta)
            except Exception as e:
                sj.error = str(e)
            finally:
                sj.done += 1
        sj.status = "done"

    threading.Thread(target=worker, daemon=True).start()
    return JSONResponse({"job_id": sj.id})


@app.post("/api/sprite/batch")
async def sprite_batch(request: Request,
                       files: list[UploadFile] = File(...)) -> JSONResponse:
    """Submit many fish at once. One server-side worker generates 3 sprites
    for each file sequentially, so the laptop can be closed after submission.
    """
    _require_auth(request)
    if not PIXELLAB_SECRET:
        raise HTTPException(400, "PIXELLAB_SECRET not configured on server")
    if not files:
        raise HTTPException(400, "no files uploaded")

    # Buffer everything before returning so the client can disconnect.
    payload = []
    for f in files:
        payload.append((f.filename or "fish.png", await f.read()))

    sj = _SpriteJob(id=uuid.uuid4().hex)
    sj.total = len(payload) * _FS_GENS
    with _SJOBS_LOCK:
        _SJOBS[sj.id] = sj

    def worker() -> None:
        sj.status = "running"
        for fname, ref_bytes in payload:
            for _ in range(_FS_GENS):
                try:
                    sheet_bytes, n_frames, frame_w = _generate_one(ref_bytes)
                    sid = uuid.uuid4().hex
                    d = SPRITES_DIR / sid
                    d.mkdir(parents=True, exist_ok=True)
                    (d / "sheet.png").write_bytes(sheet_bytes)
                    meta = {"id": sid, "name": fname, "cols": n_frames,
                            "rows": 1, "total": n_frames,
                            "frameW": frame_w, "frameH": frame_w,
                            "created_at": time.time()}
                    (d / "meta.json").write_text(json.dumps(meta))
                    sj.completed.append(meta)
                except Exception as e:
                    sj.error = str(e)
                finally:
                    sj.done += 1
        sj.status = "done"

    threading.Thread(target=worker, daemon=True).start()
    return JSONResponse({"job_id": sj.id, "files": len(payload),
                         "total_sprites": sj.total})


@app.get("/api/sprite/{sprite_id}/image")
async def sprite_image(sprite_id: str, request: Request) -> Response:
    _require_auth(request)
    p = SPRITES_DIR / sprite_id / "sheet.png"
    if not p.exists():
        raise HTTPException(404, "sprite not found")
    return Response(content=p.read_bytes(), media_type="image/png",
                    headers={"Cache-Control": "no-store"})


@app.delete("/api/sprite/{sprite_id}")
async def sprite_delete(sprite_id: str, request: Request) -> JSONResponse:
    _require_auth(request)
    d = SPRITES_DIR / sprite_id
    if not d.exists():
        raise HTTPException(404, "sprite not found")
    for f in d.iterdir():
        f.unlink()
    d.rmdir()
    return JSONResponse({"ok": True})
# ----- Fish generator (defined in fishgen.py) -----
# Importing the module also registers its FastAPI APIRouter, which
# exposes /fishgen + /api/fishgen/* endpoints. PixelLab + OpenAI keys
# come from the same env (PIXELLAB_SECRET, OPENAI_API_KEY).
import fishgen  # noqa: E402
app.include_router(fishgen.router)

import fish_anims  # noqa: E402
app.include_router(fish_anims.router)

import imagegen  # noqa: E402
app.include_router(imagegen.router)

import soundmap  # noqa: E402
app.include_router(soundmap.router)

import papergen  # noqa: E402
app.include_router(papergen.router)

