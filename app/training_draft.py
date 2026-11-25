"""Мгновенный черновик расшифровки для страницы обучения: запись уходит на офисную видеокарту.

Запись стерео: у входящих наш сотрудник на левой дорожке, клиент на правой (у исходящих наоборот; роли
перепутаны бывают — на странице есть отметка). Каждая дорожка распознаётся отдельно, реплики склеиваются
по времени, формат строк «[мм:сс] роль: текст», как у порций обучения. Сервер отвечает за секунды.
"""
from __future__ import annotations

import logging
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)
BAD = re.compile(r"субтитр|продолжение следует|редактор|корректор|спасибо за просмотр|dimatorzok", re.IGNORECASE)


class DraftError(RuntimeError):
    pass


def _channel_wav(mp3: Path, channel: int) -> bytes:
    """Один канал стерео в 16 кГц моно WAV."""
    cmd = ["ffmpeg", "-v", "error", "-i", str(mp3), "-af", f"pan=mono|c0=c{channel}", "-ar", "16000", "-f", "wav", "-"]
    done = subprocess.run(cmd, capture_output=True, timeout=120)
    if done.returncode != 0 or len(done.stdout) < 1000:
        raise DraftError("не удалось разделить запись на дорожки")
    return done.stdout


def _one(mp3: Path, channel: int, role: str, url: str, token: str) -> list[dict[str, Any]]:
    try:
        r = httpx.post(url, files={"file": (f"{role}.wav", _channel_wav(mp3, channel), "audio/wav")},
                       data={"role": role, "language": "ru"}, headers={"X-Analysis-Token": token}, timeout=300)
        r.raise_for_status()
        payload = r.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise DraftError(f"офисное распознавание не ответило: {exc}") from exc
    out = []
    for s in payload.get("segments") or []:
        text = str(s.get("text") or "").strip()
        if text and not BAD.search(text):
            out.append({"start": round(float(s.get("start") or 0), 2), "end": round(float(s.get("end") or 0), 2),
                        "role": role, "text": text})
    return out


def make_draft(mp3: Path, direction: str, url: str, token: str) -> list[dict[str, Any]]:
    """Реплики звонка [{start, end, role, text}] по времени. Пустой список — речи нет. Дорожки идут параллельно."""
    if not url or not token:
        raise DraftError("офисное распознавание не настроено")
    roles = ("клиент", "менеджер") if direction == "out" else ("менеджер", "клиент")
    with ThreadPoolExecutor(max_workers=2) as pool:
        parts = list(pool.map(lambda a: _one(mp3, a[0], a[1], url, token), enumerate(roles)))
    segments = [s for part in parts for s in part]
    segments.sort(key=lambda x: (x["start"], x["role"]))
    return segments
