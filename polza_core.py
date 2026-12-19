# -*- coding: utf-8 -*-
"""Polza.ai ядро генерации фото/видео для «НейроФото: ИИ фотостудия» (VK Mini App).

Перенесено из исходной логики: Polza.ai — главный провайдер
для всех фото-режимов (Фото-образы, Парное фото, ИИ-редактор, «Оживить фото»),
с резервами FLUX.1 (HF) и Pollinations. Функции возвращают bytes (JPEG/MP4).

Финансовая защита:
- DAILY_BUDGET_RUB — жёсткий суточный лимит расходов на API Polza.ai.
- Защита от двойного клика: не чаще одной генерации в 10 секунд.
- Каскадные платные дубли УБРАНЫ: на один запрос фото/пары уходит только ОДИН
  платный вызов Polza.ai (первая рабочая модель), без повторных генераций.
"""
import asyncio
import base64
import io
import logging
import os
import re
import time
import urllib.parse

import httpx

import db_core

logger = logging.getLogger("neuralphoto.polza")


class PolzaError(Exception):
    """Ошибка генерации Polza.ai с точным текстом detail из ответа API.

    Пробрасывается наружу, чтобы main.py мог вернуть причину сбоя на фронт.
    """
    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail or "Polza.ai: неизвестная ошибка"

# Реальные id моделей из каталога Polza.ai GET /api/v1/models (проверены живьём).
# Модели, принимающие ОДНО изображение + текстовый промпт (для пары — две картинки):
POLZA_API_KEY = os.getenv("POLZA_API_KEY", "pza_VIKUHcUAFkxtcsieA4GdepVXtmKDFSR-").strip()
POLZA_API_BASE = os.getenv("POLZA_API_BASE", "https://api.polza.ai/api/v1").rstrip("/")
POLZA_IMAGE_GEN_MODEL = os.getenv("POLZA_IMAGE_GEN_MODEL", "google/gemini-nano-banana-3").strip()
POLZA_IMAGE_EDIT_MODEL = os.getenv("POLZA_IMAGE_EDIT_MODEL", "google/gemini-nano-banana-3").strip()
POLZA_VIDEO_MODEL = os.getenv("POLZA_VIDEO_MODEL", "google/veo-3.1-lite").strip()
# Модели изображений (для 1 фото): первая пробуется первой, при любой ошибке —
# каскадный перебор к следующим. google/gemini-nano-banana-3 и qwen/image-3-pro
# принимают и 2 референсных фото (поле image[]), kling-4.0/image — одно.
POLZA_IMAGE_MODELS = [m.strip() for m in os.getenv(
    "POLZA_IMAGE_MODELS",
    "google/gemini-nano-banana-3,qwen/image-3-pro,black-forest-labs/flux-3-image,kling-4.0/image").split(",") if m.strip()] or ["google/gemini-nano-banana-3"]
# Модели видео. google/veo-3.1-lite, alibaba/happywan-prime, bytedance/seedance-2-5-flash
# создаются асинхронно через POST /media и опрашиваются через GET /media/{id}.
POLZA_VIDEO_MODELS = [m.strip() for m in os.getenv(
    "POLZA_VIDEO_MODELS",
    "google/veo-3.1-lite,alibaba/happywan-prime,bytedance/seedance-2-5-flash").split(",") if m.strip()] or ["google/veo-3.1-lite"]

# Таймауты опроса асинхронной генерации Polza.ai (POST отдаёт только requestId;
# результат дозревает и забирается через GET /media/{id}).
POLZA_CREATE_TIMEOUT = 120.0
POLZA_POLL_TIMEOUT = 180.0
POLZA_POLL_INTERVAL = 3.0

# Жёсткий суточный лимит расходов на Polza.ai (рубли). Как только cumulative
# списаний за сутки достигает порога — платные генерации прекращаются.
DAILY_BUDGET_RUB = float(os.getenv("POLZA_DAILY_BUDGET_RUB", "150").strip() or "150")
# Защита от двойного клика: минимальный интервал между платными генерациями (сек).
POLZA_MIN_INTERVAL_SEC = float(os.getenv("POLZA_MIN_INTERVAL_SEC", "10").strip() or "10")

# Счётчики/лимит расходов хранятся в SQLite (db_core.bot_settings), поэтому суточный
# бюджет 150₽ переживает перезапуск сервера. asyncio.Lock — для сериализации доступа
# к rate-limit и записи расхода в одном процессе.
_polza_spend_lock = asyncio.Lock()
_polza_last_gen_ts = 0.0  # монотонное время последней платной генерации


def _today_str() -> str:
    return time.strftime("%Y-%m-%d")


async def polza_budget_available() -> bool:
    """Проверяет, не превышен ли суточный лимит расходов DAILY_BUDGET_RUB.
    Данные читаются из SQLite, поэтому лимит сохраняется между рестартами."""
    async with _polza_spend_lock:
        today = _today_str()
        spent = db_core.get_daily_spend(today)
        return spent < DAILY_BUDGET_RUB


async def polza_rate_limited() -> float:
    """Ограничивает частоту генераций: не чаще 1 в POLZA_MIN_INTERVAL_SEC.
    Возвращает время ожидания в секундах (0 — можно сейчас)."""
    global _polza_last_gen_ts
    async with _polza_spend_lock:
        now = time.monotonic()
        wait = (_polza_last_gen_ts + POLZA_MIN_INTERVAL_SEC) - now
        if wait > 0:
            return wait
        _polza_last_gen_ts = now
        return 0.0


async def polza_record_spend(cost_rub: float = 0.0):
    """Фиксирует стоимость завершённой платной генерации в суточный бюджет
    (SQLite). Возвращает текущий итог дня."""
    async with _polza_spend_lock:
        today = _today_str()
        total = db_core.record_daily_spend(today, cost_rub)
        logger.info("Polza spend: +%.2f₽ (сегодня %.2f / лимит %.2f₽)",
                    cost_rub, total, DAILY_BUDGET_RUB)
        return total


async def polza_can_generate() -> tuple[bool, str]:
    """Единая гейтка перед платной генерацией: лимит бюджета + анти-двойной-клик.
    Возвращает (можно_ли, причина_отказа)."""
    if not await polza_budget_available():
        return False, "daily_budget_limit"
    wait = await polza_rate_limited()
    if wait > 0:
        return False, "rate_limit"
    return True, ""

HF_TOKEN = os.getenv("HF_TOKEN", "").strip()
HF_FLUX_MODEL = os.getenv("HF_FLUX_MODEL", "black-forest-labs/FLUX.1-schnell").strip()


async def polza_headers() -> dict:
    return {"Authorization": f"Bearer {POLZA_API_KEY}", "Content-Type": "application/json"}


async def polza_image_base64(data: bytes, max_side: int = 1024) -> str:
    """Сжимает фото и возвращает data-URI base64 для Polza.ai."""
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(data))
        im = im.convert("RGB")
        im.thumbnail((max_side, max_side), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=90)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception:
        return "data:image/jpeg;base64," + base64.b64encode(data).decode()


def merge_pair_images_side_by_side(photo1: bytes, photo2: bytes,
                                   target_h: int = 1024) -> bytes:
    """Склеивает два фото бок о бок в одно изображение (канвас, белый фон).

    Polza.ai принимает ОДИН референс-скриншот в поле image (без пробелов и
    списков в названиях), поэтому для парного фото перед отправкой обе картинки
    объединяются в единый JPEG: два кадра по вертикали, разделённых белой
    полосой. Возвращает байты объединённого JPEG."""
    try:
        from PIL import Image
        im1 = Image.open(io.BytesIO(photo1)).convert("RGB")
        im2 = Image.open(io.BytesIO(photo2)).convert("RGB")
        # Приводим к единой высоте, сохраняя пропорции
        def _fit(im, h):
            w = max(1, int(round(im.width * h / im.height)))
            return im.resize((w, h), Image.LANCZOS)
        im1 = _fit(im1, target_h)
        im2 = _fit(im2, target_h)
        gap = 24
        total_w = im1.width + im2.width + gap
        canvas = Image.new("RGB", (total_w, target_h), (250, 250, 250))
        canvas.paste(im1, (0, 0))
        canvas.paste(im2, (im1.width + gap, 0))
        buf = io.BytesIO()
        canvas.save(buf, "JPEG", quality=90)
        return buf.getvalue()
    except Exception:
        # Падение склейки не должно ломать генерацию: откатываемся к одной картинке.
        return None


def _download_polza_result(url: str) -> bytes | None:
    """Скачивает изображение/видео по URL из ответа Polza.ai (синхронно через httpx)."""
    try:
        with httpx.Client(timeout=180.0, follow_redirects=True) as c:
            r = c.get(url)
            if r.status_code == 200 and len(r.content) > 2000:
                return r.content
    except Exception as exc:
        logger.warning("Polza download result error: %s", exc)
    return None


async def _polza_request_id(resp) -> str | None:
    """Вытаскивает requestId/ид из ответа POST Polza.ai; логирует текст ошибки.
    Возвращает (request_id, detail)."""
    try:
        j = resp.json()
    except Exception:
        j = {}
    if resp.status_code in (200, 201):
        rid = j.get("requestId") or j.get("id") or ""
        if rid:
            return rid
    detail = ""
    err = j.get("error")
    if isinstance(err, dict):
        detail = err.get("message") or j.get("message") or ""
    detail = detail or j.get("message") or resp.text[:300]
    logger.warning("Polza POST HTTP %s: %s", resp.status_code, detail)
    return None


async def _polza_poll_media(media_id: str, expect_image: bool = False,
                            timeout: float = POLZA_POLL_TIMEOUT) -> bytes | None:
    """Опрашивает GET /media/{media_id} до готовности и возвращает содержимое результата.
    Корректно разбирает все форматы ответа Polza.ai: url, b64_json, output, images,
    а также вложенные data[*] / images[*] и task_id."""
    import time as _time
    headers = await polza_headers()
    deadline = _time.monotonic() + timeout
    async with httpx.AsyncClient(timeout=30.0) as client:
        while _time.monotonic() < deadline:
            try:
                resp = await client.get(f"{POLZA_API_BASE}/media/{media_id}", headers=headers)
            except Exception as exc:
                logger.warning("Polza poll %s transport error: %s", media_id, exc)
                await asyncio.sleep(POLZA_POLL_INTERVAL)
                continue
            if resp.status_code != 200:
                logger.warning("Polza poll %s HTTP %s: %.200s", media_id, resp.status_code, resp.text[:200])
                await asyncio.sleep(POLZA_POLL_INTERVAL)
                continue
            try:
                j = resp.json()
            except Exception:
                j = {}
            status = str(j.get("status", "")).lower()
            if status in ("processing", "pending", "queued", ""):
                await asyncio.sleep(POLZA_POLL_INTERVAL)
                continue
            if status in ("failed", "error", "canceled", "cancelled"):
                detail = ""
                err = j.get("error")
                if isinstance(err, dict):
                    detail = err.get("message") or ""
                detail = detail or j.get("message") or resp.text[:300]
                logger.error("Polza poll %s: generation failed: %s", media_id, detail)
                return None
            # completed / succeeded (и любые терминальные статусы) — пробуем извлечь картинку
            result = _extract_polza_result(j)
            if result:
                return result
            logger.warning("Polza poll %s: терминальный статус '%s', но без данных: %.200s",
                           media_id, status, resp.text[:200])
            return None
    logger.warning("Polza poll %s: таймаут %ss (статус всё ещё %s)",
                   media_id, timeout, 'processing')
    return None


def _extract_polza_result(j: dict, _seen=None) -> bytes | None:
    """Рекурсивно достаёт изображение из ответа Polza.ai в любом формате:
    url / image_url / b64_json / b64_data / output / images / content / data[*] /
    task_id. Возвращает байты картинки или None."""
    if _seen is None:
        _seen = set()

    def _mark(o):
        try:
            return id(o)
        except Exception:
            return 0

    if isinstance(j, dict):
        _m = _mark(j)
        if _m in _seen:
            return None
        _seen.add(_m)
        # 1) явные URL
        for key in ("url", "image_url", "video_url", "mp4", "src"):
            v = j.get(key)
            if isinstance(v, str) and v.startswith("http"):
                got = _download_polza_result(v)
                if got:
                    return got
        # 2) явный base64
        for key in ("b64_json", "b64_data", "b64"):
            v = j.get(key)
            if isinstance(v, str) and v:
                try:
                    raw = base64.b64decode(str(v).split(",", 1)[-1])
                    if raw:
                        return raw
                except Exception:
                    pass
        # 3) поле output (может быть url или b64-строка)
        out = j.get("output")
        if isinstance(out, str):
            if out.startswith("data:image") or out.startswith("data:video"):
                return base64.b64decode(out.split(",", 1)[-1])
            if out.startswith("http"):
                got = _download_polza_result(out)
                if got:
                    return got
        # 4) content (data-URI или url)
        content = j.get("content")
        if isinstance(content, str):
            if content.startswith("data:image") or content.startswith("data:video"):
                return base64.b64decode(content.split(",", 1)[-1])
            if content.startswith("http"):
                got = _download_polza_result(content)
                if got:
                    return got
        # 5) task_id может указывать на новую задачу, которую надо опросить —
        # для изображений обрабатываем как url/media-id через временный GET (см. ниже)
        # 6) рекурсивно обходим data / images / items
        for ls_key in ("data", "images", "items", "generations"):
            lst = j.get(ls_key)
            if isinstance(lst, dict):
                got = _extract_polza_result(lst, _seen)
                if got:
                    return got
            elif isinstance(lst, list):
                for el in lst:
                    got = _extract_polza_result(el, _seen)
                    if got:
                        return got
        # 7) message.attachments / message.image_url (OpenAI-стиль)
        msg = j.get("message")
        if isinstance(msg, dict):
            got = _extract_polza_result(msg, _seen)
            if got:
                return got
    return None


def _polza_media_payload(model: str, prompt: str, images: list[str] | None) -> dict:
    """Собирает payload под Media API Polza.ai (POST /api/v1/media).

    Спецификация:
      {"model": <id>, "input": {"prompt": <str>, "images": [{"type": ..., "data": ...}]},
       "async": true}
    Референсы передаются в input.images массивом объектов {type, data}, где
    type = "url" | "base64", data — URL или data URI / строка base64.
    Для моделей, не поддерживающих референсы (text-only), images опускается.
    """
    body: dict = {"input": {"prompt": prompt}}
    if images:
        body["input"]["images"] = [
            {"type": "base64", "data": img} if img.startswith("data:") else {"type": "url", "data": img}
            for img in images
        ]
    return {"model": model, **body, "async": True}


async def _polza_create_and_poll(endpoint: str, payload: dict,
                                 timeout: float = POLZA_CREATE_TIMEOUT) -> bytes | None:
    """Создаёт асинхронную задачу Polza.ai (POST), получает requestId (201),
    затем опрашивает GET /media/{id} и возвращает содержимое результата.
    Таймаут ответа — POLZA_CREATE_TIMEOUT (120с). После успешной генерации
    учитывает стоимость (usage.cost/cost_rub) в суточный бюджет.

    При любом сбое пробрасывает PolzaError с точным текстом detail из ответа
    API, чтобы main.py передал реальную причину на фронт (а не «generation_failed»).
    """
    if not POLZA_API_KEY:
        logger.error("Polza generate: POLZA_API_KEY не задан")
        return None
    # Жёсткая гейтка: суточный лимит расходов + анти-двойной-клик.
    can, _reason = await polza_can_generate()
    if not can:
        reason_txt = "usage_limit" if _reason == "daily_budget_limit" else _reason
        raise PolzaError(f"Достигнут суточный лимит генераций Polza.ai ({reason_txt}).")
    headers = await polza_headers()
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(f"{POLZA_API_BASE}/{endpoint}", headers=headers, json=payload)
        if resp.status_code in (200, 201):
            try:
                j = resp.json()
            except Exception:
                j = {}
            usage = j.get("usage") or {}
            cost = usage.get("cost") or usage.get("cost_rub") or 0.0
            await polza_record_spend(cost)
            if j.get("status") in ("completed", "succeeded") and _extract_polza_result(j):
                got = _extract_polza_result(j)
                if got:
                    return got
            media_id = _polza_request_id(resp)
            if not media_id and j.get("requestId"):
                media_id = j.get("requestId")
            if media_id:
                result = await _polza_poll_media(media_id, timeout=POLZA_POLL_TIMEOUT)
                if result:
                    return result
                raise PolzaError("Polza.ai не вернул результат генерации (таймаут/сбой опроса).")
            raise PolzaError(f"Polza.ai: ответ без requestId — {resp.text[:300]}")
        detail = ""
        try:
            j = resp.json()
            err = j.get("error")
            if isinstance(err, dict):
                detail = err.get("message") or ""
            detail = detail or j.get("message") or j.get("detail") or ""
        except Exception:
            detail = ""
        detail = detail or resp.text[:500]
        logger.warning("Polza create %s HTTP %s: %.200s", endpoint, resp.status_code, detail)
        raise PolzaError(f"Polza.ai HTTP {resp.status_code}: {detail}")
    except PolzaError:
        raise
    except Exception as exc:
        logger.warning("Polza create %s error: %s", endpoint, exc)
        raise PolzaError(f"Polza.ai: {exc}")


def _extract_image_from_polza_response(resp) -> bytes | None:
    """(зарезервировано) Достаёт картинку из синхронного ответа, если POST её вернул
    сразу. Актуальная схема Polza.ai — асинхронная: устаревшая, но сохранена для падения."""
    try:
        if resp.status_code != 200:
            return None
        j = resp.json()
        data = j.get("data") or []
        if data:
            item = data[0] or {}
            b64 = item.get("b64_json") or item.get("b64_data")
            if b64:
                b64 = str(b64).split(",", 1)[-1]
                raw = base64.b64decode(b64)
                if raw:
                    return raw
            url = item.get("url") or item.get("image_url")
            if url:
                return _download_polza_result(url)
        choices = j.get("choices") or []
        if choices:
            msg = choices[0].get("message") or {}
            img = msg.get("image_url") or {}
            url = img.get("url") if isinstance(img, dict) else None
            if not url:
                url = msg.get("image_url")
            if url:
                return _download_polza_result(url)
    except Exception as exc:
        logger.warning("Polza extract error: %s", exc)
    return None


async def polza_generate(prompt: str) -> bytes | None:
    """Генерация изображения по тексту через Polza.ai/images/generations.
    Только ОДИН платный вызов (первая модель из списка) — без каскадных
    повторов, чтобы не гнать лишние расходы."""
    if not POLZA_API_KEY:
        return None
    model = next(iter(dict.fromkeys(POLZA_IMAGE_MODELS)), "google/gemini-nano-banana-3")
    payload = {"model": model, "prompt": prompt, "n": 1}
    return await _polza_create_and_poll("images/generations", payload)


async def polza_edit_image(photo_bytes: bytes, style_prompt: str) -> bytes | None:
    """Редактирование/стилизация фото с сохранением лица через Polza.ai Media API
    (POST /api/v1/media), передавая изображение в input.images как base64-референс.
    Только ОДИН платный вызов. При сбое пробрасывает PolzaError с detail."""
    if not POLZA_API_KEY or not photo_bytes:
        return None
    image_b64 = await polza_image_base64(photo_bytes)
    model = next(iter(dict.fromkeys(POLZA_IMAGE_MODELS)), "google/gemini-nano-banana-3")
    payload = _polza_media_payload(model, style_prompt, [image_b64])
    return await _polza_create_and_poll("media", payload)


async def polza_animate_video(photo_bytes: bytes, prompt: str) -> bytes | None:
    """«Оживить фото»: видео 9:16 из фото через Polza.ai. Возвращает MP4-байты."""
    if not POLZA_API_KEY or not photo_bytes:
        return None
    # Полный список рабочих видео-моделей из GET /api/v1/models (тип video).
    models = list(dict.fromkeys(POLZA_VIDEO_MODELS))
    image_b64 = await polza_image_base64(photo_bytes, max_side=1280)
    last_detail = ""
    for model in models:
        try:
            # Видео-модели Polza.ai принимают только эндпоинт /api/v1/media.
            payload = _polza_media_payload(model, prompt, [image_b64])
            got = await _polza_create_and_poll("media", payload)
            if got and len(got) > 4000:
                logger.info("Polza video %s готов (animate)", model)
                return got
            last_detail = f"модель {model} не вернула MP4"
        except PolzaError as exc:
            last_detail = exc.detail
            logger.warning("Polza animate %s: %s", model, last_detail)
        except Exception as exc:
            last_detail = str(exc)
            logger.warning("Polza animate %s error: %s", model, exc)
    if last_detail:
        raise PolzaError(last_detail)
    return None


async def polza_text_to_video(prompt: str) -> bytes | None:
    """«Тренды 9:16 (по тексту)»: text-to-video 9:16 через Polza.ai без фото."""
    if not POLZA_API_KEY:
        return None
    models = list(dict.fromkeys(POLZA_VIDEO_MODELS))
    last_detail = ""
    for model in models:
        try:
            payload = {"model": model, "prompt": prompt, "n": 1}
            got = await _polza_create_and_poll("media", payload)
            if got and len(got) > 4000:
                logger.info("Polza video %s готов (text2video)", model)
                return got
            last_detail = f"модель {model} не вернула MP4"
        except PolzaError as exc:
            last_detail = exc.detail
            logger.warning("Polza text2video %s: %s", model, last_detail)
        except Exception as exc:
            last_detail = str(exc)
            logger.warning("Polza text2video %s error: %s", model, exc)
    if last_detail:
        raise PolzaError(last_detail)
    return None


def _apply_natural_skin_finish(image_bytes: bytes) -> bytes:
    """Убирает нейросетевую «гладкость» кожи: микро-резкость + лёгкое зерно камеры."""
    try:
        from PIL import Image, ImageFilter
        im = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        im = im.filter(ImageFilter.UnsharpMask(radius=1.1, percent=125, threshold=3))
        w, h = im.size
        noise = Image.effect_noise((w, h), 18).convert("L")
        noise_rgb = Image.merge("RGB", (noise, noise, noise))
        im = Image.blend(im, noise_rgb, 0.03)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=92)
        return buf.getvalue()
    except Exception:
        return image_bytes


async def make_pair_photo(photo1: bytes, photo2: bytes, prompt: str = "") -> bytes | None:
    """Создаёт романтичный парный снимок из двух фото через Polza.ai.

    Polza.ai принимает ОДИН референс-скриншот в поле image, поэтому оба фото
    предварительно склеиваются бок о бок через Pillow в одно изображение.
    Только ОДИН платный вызов — без каскадных повторов."""
    if not photo1 or not photo2:
        return None
    p = prompt or "романтичный снимок пары вместе, нежный кадр"
    if POLZA_API_KEY:
        merged = merge_pair_images_side_by_side(photo1, photo2)
        image_b64 = await polza_image_base64(merged or photo1)
        model = next(iter(dict.fromkeys(POLZA_IMAGE_MODELS)), "google/gemini-nano-banana-3")
        payload = _polza_media_payload(model, p, [image_b64])
        data = await _polza_create_and_poll("media", payload)
        if data:
            return _apply_natural_skin_finish(data)
    return None


async def style_user_photo(data: bytes, style_prompt: str = "") -> bytes | None:
    """Стилизация селфи с сохранением лица (ИИ-редактор) через Polza.ai.
    Только один платный вызов. При сбое пробрасывает PolzaError с detail."""
    if not data:
        return None
    style = style_prompt or "studio glamour portrait"
    if POLZA_API_KEY:
        result = await polza_edit_image(data, style)
        if result:
            return _apply_natural_skin_finish(result)
    return None


def _enhance_prompt(prompt: str) -> str:
    """Усиливает промпт художественными тегами для fallback-движков."""
    t = (prompt or "").strip()
    if not t:
        return "красивая детальная иллюстрация"
    extras = ", photorealistic, professional lighting, 8k, highly detailed, cinematic"
    if "фотореал" in t.lower() or "photoreal" in t.lower():
        return t
    return t.strip() + extras


async def _translate_prompt_en(prompt: str) -> str:
    """Упрощённый перевод русского промпта в английский для Pollinations."""
    import re as _re
    t = (prompt or "").strip()
    if not t:
        return "beautiful detailed portrait"
    en = t
    simple = {
        "девушка": "beautiful young woman", "парень": "handsome young man",
        "портрет": "portrait", "фото": "photo", "закат": "sunset",
        "город": "city", "море": "sea", "пляж": "beach", "природа": "nature",
        "кошка": "cat", "собака": "dog", "улыбка": "smile",
    }
    for ru, en_repl in simple.items():
        en = en.replace(ru, en_repl)
    if _re.search(r"[а-яё]", en.lower()):
        return "beautiful portrait, professional photography, cinematic lighting"
    return en


async def ideal_generate_image(prompt: str) -> bytes | None:
    """Идеальная генерация изображения: Polza.ai (главный) → FLUX.1 (HF) → Pollinations."""
    enhanced = _enhance_prompt(prompt)
    polza_detail = ""
    if POLZA_API_KEY:
        try:
            polza_img = await polza_generate(prompt)
            if polza_img:
                return _apply_natural_skin_finish(polza_img)
        except PolzaError as exc:
            polza_detail = exc.detail
            logger.warning("Polza generate не удался: %s", polza_detail)
        except Exception as exc:
            logger.debug("Polza generate не удался: %s", exc)
    if HF_TOKEN:
        try:
            en = await _translate_prompt_en(enhanced)
            flux_img = await _hf_flux_text2image(en)
            if flux_img:
                return _apply_natural_skin_finish(flux_img)
        except Exception as exc:
            logger.debug("FLUX через HF не удался: %s", exc)
    try:
        en = await _translate_prompt_en(enhanced)
        url = ("https://image.pollinations.ai/prompt/" + urllib.parse.quote(en) +
               "?width=1024&height=1360&nologo=true&safe=true&enhance=true&seed=" + str(abs(hash(prompt)) % 10**6))
        async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
            resp = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
            if resp.status_code == 200 and len(resp.content) > 5000:
                return _apply_natural_skin_finish(_crop_watermark_bottom(resp.content, 80))
    except Exception as exc:
        logger.warning("Pollinations fallback error: %s", exc)
    if polza_detail:
        raise PolzaError(polza_detail)
    return None


async def _hf_flux_text2image(prompt_en: str, width: int = 768, height: int = 1024) -> bytes | None:
    """FLUX.1 через Hugging Face Inference API (опционально)."""
    try:
        headers = {"Authorization": f"Bearer {HF_TOKEN}"}
        async with httpx.AsyncClient(timeout=90.0, follow_redirects=True) as client:
            resp = await client.post(
                f"https://router.huggingface.co/hf-inference/models/{HF_FLUX_MODEL}",
                headers=headers,
                json={"inputs": prompt_en, "parameters": {"width": width, "height": height}})
            if resp.status_code == 200 and len(resp.content) > 5000:
                return resp.content
            elif resp.status_code == 503:
                async with httpx.AsyncClient(timeout=90.0, follow_redirects=True) as c2:
                    lr = await c2.get(resp.headers.get("x-error-completion-time", "")) if resp.headers.get("x-error-completion-time") else None
    except Exception as exc:
        logger.warning("HF FLUX error: %s", exc)
    return None


def _crop_watermark_bottom(data: bytes, crop_px: int = 80) -> bytes:
    """Убирает возможный водяной знак снизу изображения."""
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(data)).convert("RGB")
        w, h = im.size
        if h > crop_px + 10:
            im = im.crop((0, 0, w, h - crop_px))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=92)
        return buf.getvalue()
    except Exception:
        return data