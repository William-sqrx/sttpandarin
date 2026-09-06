"""Cloud Text-to-Speech with the Gemini TTS voices — the app's own voice.

Same voices, different door. Charon and Aoede are served both by AI Studio
(generativelanguage, API key) and by Cloud Text-to-Speech (OAuth). The AI
Studio door caps at **100 requests per project per day** on the preview TTS
model — Tier 1's own limit, which billing does not lift — so it is useless for
a word pack. Cloud TTS has no daily cap; what it has is a per-minute quota
(~20/min observed), which is a pacing problem rather than a wall. It is also a
TTS API rather than a chat model, so it says a single word without the
carrier-phrase dance the chat endpoint needs.

Auth is a service account — API keys are rejected with "API keys are not
supported by this API". GOOGLE_TTS_CREDENTIALS_JSON holds it, raw JSON or
base64 (base64 is what Render carries: the private key's newlines truncate a
raw blob on a dotenv line). Falls back to ambient ADC when unset.
"""

import base64
import json
import os
import re
import threading
import time

CLOUD_TTS_URL = "https://texttospeech.googleapis.com/v1/text:synthesize"
MODEL_DEFAULT = "gemini-2.5-flash-tts"
VOICE_FEMALE = "Aoede"
VOICE_MALE = "Charon"
VOICES = [VOICE_FEMALE, VOICE_MALE]

HANZI_RE = re.compile(r"[一-鿿]")
ATTEMPTS = 4

MODELS = {MODEL_DEFAULT, "gemini-2.5-pro-tts"}
# The qwen roster this app used to speak with. A browser holding a cached copy
# of the old page still posts one of these names, and Cloud TTS answers 400
# "Voice 'Serena' does not exist" for every word in the job — which is what a
# user sees as "the app is broken". Map the old names onto the two real voices
# by gender instead, and let an unknown name be the female one.
LEGACY_MALE_VOICES = {
    "ethan", "neil", "aiden", "ryan", "nofish", "kai", "moon", "andre",
    "vincent", "eldric sage", "arthur", "pip", "dylan", "marcus", "rocky",
}


def normalize_voice(voice: str) -> str:
    v = (voice or "").strip()
    if v in VOICES:
        return v
    return VOICE_MALE if v.lower() in LEGACY_MALE_VOICES else VOICE_FEMALE


def normalize_model(model: str) -> str:
    m = (model or "").strip()
    return m if m in MODELS else MODEL_DEFAULT

_SESSION = None
_SESSION_LOCK = threading.Lock()


class GeminiTTSError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def _credentials():
    from google.auth.transport.requests import AuthorizedSession  # noqa: F401
    from google.oauth2 import service_account

    scopes = ["https://www.googleapis.com/auth/cloud-platform"]
    raw = (os.getenv("GOOGLE_TTS_CREDENTIALS_JSON") or "").strip()
    if raw:
        if not raw.startswith("{"):
            try:
                raw = base64.b64decode(raw).decode("utf-8")
            except Exception as e:
                raise GeminiTTSError(
                    f"GOOGLE_TTS_CREDENTIALS_JSON is neither JSON nor base64 JSON: {e}"
                )
        return service_account.Credentials.from_service_account_info(
            json.loads(raw), scopes=scopes
        )
    import google.auth

    creds, _ = google.auth.default(scopes=scopes)
    return creds


def _session():
    global _SESSION
    with _SESSION_LOCK:
        if _SESSION is None:
            from google.auth.transport.requests import AuthorizedSession

            _SESSION = AuthorizedSession(_credentials())
        return _SESSION


def language_for(text: str) -> str:
    """Named off the TEXT, not a UI setting — a hanzi line is Mandarin whatever
    the rest of the pack is."""
    return "cmn-CN" if HANZI_RE.search(text) else "en-US"


def synthesize(text: str, voice: str = VOICE_FEMALE, model: str = MODEL_DEFAULT) -> bytes:
    """One word or line → WAV bytes (LINEAR16 comes back as a complete WAV)."""
    body = {
        "input": {"text": text},
        "voice": {
            "languageCode": language_for(text),
            "name": normalize_voice(voice),
            "model_name": normalize_model(model),
        },
        "audioConfig": {"audioEncoding": "LINEAR16"},
    }
    last: GeminiTTSError | None = None
    for attempt in range(ATTEMPTS):
        try:
            resp = _session().post(CLOUD_TTS_URL, json=body, timeout=180)
        except Exception as e:
            last = GeminiTTSError(f"cloud tts request failed: {e}")
            time.sleep(1 + attempt)
            continue
        if resp.status_code == 200:
            audio = (resp.json() or {}).get("audioContent")
            if not audio:
                last = GeminiTTSError("cloud tts returned no audio")
                continue
            return base64.b64decode(audio)
        detail = ""
        try:
            detail = ((resp.json() or {}).get("error") or {}).get("message", "")
        except Exception:
            detail = resp.text[:200]
        last = GeminiTTSError(f"cloud tts {resp.status_code}: {detail[:200]}", resp.status_code)
        # 401/403/400 are configuration, not weather — no point retrying.
        if resp.status_code in (400, 401, 403, 404):
            raise last
        # 429 here is the per-MINUTE quota: waiting is the fix.
        time.sleep((6 * (attempt + 1)) if resp.status_code == 429 else (1 + attempt))
    raise last or GeminiTTSError("cloud tts failed")
