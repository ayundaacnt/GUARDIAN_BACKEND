"""LLM-powered explanation generator using Google Gemini.

When no API key is configured, falls back to a simple template so the
pipeline never breaks.
"""

import json
import logging
import os
import time
from typing import Any, Dict

logger = logging.getLogger(__name__)

# Google menolak deadline di bawah 10 detik (400 INVALID_ARGUMENT).
_TIMEOUT_S = 10

# Retry hanya untuk error transient (429 kuota/rate limit, 503 server sedang
# sibuk, 504 gateway timeout) -- bukan 404 (model salah) atau error lain yang
# tidak akan membaik walau dicoba ulang.
_RETRYABLE_CODES = {429, 503, 504}
_MAX_RETRIES = 2
_BACKOFF_BASE_S = 1.0

_SYSTEM_PROMPT: str | None = None


def _load_system_prompt() -> str:
    """Load the system prompt from the bundled markdown file."""
    global _SYSTEM_PROMPT
    if _SYSTEM_PROMPT is not None:
        return _SYSTEM_PROMPT
    prompt_path = os.path.join(
        os.path.dirname(__file__), os.pardir, "prompts", "explain_system_prompt.md"
    )
    with open(prompt_path, "r", encoding="utf-8") as fh:
        _SYSTEM_PROMPT = fh.read()
    return _SYSTEM_PROMPT


def template_fallback(text: str, label: str, confidence: float) -> Dict[str, Any]:
    """Return a static explanation when the LLM is not available.

    Juga dipakai sebagai isi awal alert (lihat classify.py) sebelum Gemini
    sempat dipanggil di background -- supaya alert & push tidak menunggu
    Gemini, yang kadang perlu hampir 10 detik untuk menjawab.
    """
    return {
        "penjelasan": (
            "Pesan ini terdeteksi mengandung indikasi perundungan "
            "berdasarkan kata-kata yang digunakan. "
            "Disarankan untuk mendiskusikan hal ini dengan anak Anda."
        ),
        "kata_kunci": [],
        "sumber": "template",
    }


def explain(
    text: str,
    label: str,
    confidence: float,
    config,
) -> Dict[str, Any]:
    """Generate an explanation for a bullying prediction.

    Returns a dict with keys ``penjelasan`` (str) and ``kata_kunci`` (list[str]).
    """
    if not config.GEMINI_API_KEY:
        logger.info("No GEMINI_API_KEY configured; using template fallback")
        return template_fallback(text, label, confidence)

    try:
        from google import genai
        from google.genai import errors as genai_errors

        client = genai.Client(api_key=config.GEMINI_API_KEY)

        system_prompt = _load_system_prompt()

        user_content = (
            f"Label: {label}\n"
            f"Confidence: {confidence:.2f}\n"
            f"---BEGIN MESSAGE---\n{text}\n---END MESSAGE---"
        )

        gen_config = genai.types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=0.3,
            max_output_tokens=512,
            # Tanpa batas waktu, Gemini yang macet menahan alert & push.
            http_options=genai.types.HttpOptions(timeout=int(_TIMEOUT_S * 1000)),
        )

        response = None
        for attempt in range(_MAX_RETRIES + 1):
            try:
                response = client.models.generate_content(
                    model=config.GEMINI_MODEL,
                    contents=user_content,
                    config=gen_config,
                )
                break
            except genai_errors.APIError as exc:
                if exc.code not in _RETRYABLE_CODES or attempt == _MAX_RETRIES:
                    raise
                delay = _BACKOFF_BASE_S * (2 ** attempt)
                logger.warning(
                    "Gemini %s (percobaan %d/%d), tunggu %.1fs lalu coba lagi",
                    exc.code, attempt + 1, _MAX_RETRIES + 1, delay,
                )
                time.sleep(delay)

        raw = response.text.strip()
        # Try to parse JSON from the response.
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()

        result = json.loads(raw)
        return {
            "penjelasan": result.get("penjelasan", ""),
            "kata_kunci": result.get("kata_kunci", []),
            "sumber": "gemini",
        }

    except Exception:
        logger.exception("Gemini explanation call failed; using template fallback")
        return template_fallback(text, label, confidence)
