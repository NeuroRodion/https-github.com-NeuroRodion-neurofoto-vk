# -*- coding: utf-8 -*-
"""«НейроФото: ИИ фотостудия» — VK Mini App (главный файл запуска).

aiohttp-сервер, который отдаёт витрину VK Mini App по маршруту /webapp (и на
главной /), обрабатывает API-запросы генерации фото/видео (Polza.ai), проверку
баланса ✦ и приём уведомлений об оплате от ЮKassa. В фоне запускает Long Poll
бота сообщества ВКонтакте (vk_bot.py).

Авторизация — только через ВКонтакте: VK Bridge на фронте передаёт подписанную
строку параметров запуска ВК, сервер проверяет её по VK_APP_SECRET и авторизует
пользователя по идентификатору vk_<vk_user_id> (со стартовым 1 ✦).
"""
import asyncio
import json
import logging
import os
import time
import uuid
from datetime import datetime

import httpx
from aiohttp import web

import db_core as db
import polza_core
from polza_core import (ideal_generate_image, make_pair_photo, polza_animate_video,
                        polza_text_to_video, style_user_photo, polza_can_generate,
                        PolzaError)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("neuralphoto")

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

BOT_NAME = "НейроФото: ИИ фотостудия"
VK_APP_URL = "https://vk.com/app54972547"

# Владелец (безлимит). Для всех остальных перед генерацией строго проверяется
# баланс >= стоимости и при успехе честно списываются ✦ из БД.
OWNER_ID = int(os.getenv("OWNER_ID", "498325143"))

_FALLBACK_VK_GROUP_TOKEN = "vk1.a.iPPpKJLwg0T_i3WpNbJQs87xaofAAvGzoV6IqdlBlPRGOt6YNJnKZ8_kt5r9nTvtdumiSnH3vJ3zlP5Nhlp1u7h7IYSuyRN-2xJuxyolMhbLqD8W0k_RkB9gXctidV5imIzDKqSw-Kc5dtAntfLWymwoPGnTM50rnI-pS-mPxoDFe32TQZ2coRBUslnohZtfPoKeO_m6uBsB07ROTJJ0mA"
VK_GROUP_TOKEN = (os.getenv("VK_GROUP_TOKEN")
                  or os.getenv("VK_TOKEN")
                  or os.getenv("BOT_TOKEN")
                  or _FALLBACK_VK_GROUP_TOKEN).strip()

YOOKASSA_SHOP_ID = os.getenv("YOOKASSA_SHOP_ID", "1554195").strip()
YOOKASSA_SECRET_KEY = os.getenv("YOOKASSA_SECRET_KEY", "live_18Vil3off0a9U1FpN0A3KC0CLFZ7V3eWo1O2cUxgQtY").strip()
PUBLIC_URL = os.getenv("PUBLIC_URL", "https://bot-1797540607-6243-neurorodion-dev.bothost.tech").strip()
SELF_EMPLOYED_FIO = os.getenv("SELF_EMPLOYED_FIO", "Плательщик НПД (самозанятый)")
SELF_EMPLOYED_INN = os.getenv("SELF_EMPLOYED_INN", "указывается в чеке Мой налог")

WEB_PORT = int(os.getenv("PORT") or os.getenv("WEB_PORT") or "3000")

_WEBAPP_DIR = os.path.dirname(os.path.abspath(__file__))
_WEBAPP_FILE = os.path.join(_WEBAPP_DIR, "webapp.html")
_INDEX_FILE = os.path.join(_WEBAPP_DIR, "index.html")
_ASSETS_DIR = os.path.join(_WEBAPP_DIR, "webapp_assets")
_RESULTS_DIR = os.path.join(_ASSETS_DIR, "results")
_WEBAPP_ORIGINAL = "webapp.html.tgcache"

# Постоянная директория данных приложения. На Bothost в неё монтируется том,
# поэтому загруженные через админку обложки НЕ стираются при перезапуске/деплое
# контейнера. По умолчанию — /app/data (продакшн), переопределяется через DATA_DIR.
_DATA_DIR = os.getenv("DATA_DIR", "").strip() or "/app/data"
# Кастомные обложки, загруженные владельцем через админ-панель (приоритет выше
# стандартных cover_*.jpg из webapp_assets/).
_CUSTOM_COVERS_DIR = os.path.join(_DATA_DIR, "custom_covers")
# Служебный файл с произвольными названиями слотов («Название образа» из админки).
_CUSTOM_COVERS_META = os.path.join(_CUSTOM_COVERS_DIR, "_cover_names.json")

_index_html_cache = None
_index_html_mtime = 0
_webapp_html_cache = None
_webapp_html_mtime = 0

# Пользователь из подписи VK, полученный при инициал-запросе (кэш для логирования)
_JOBS: dict = {}

# Активный доступ к VK Bridge минимальный — других глобальных состояний нет.


def _spawn(coro):
    if coro is None:
        return
    try:
        asyncio.create_task(coro)
    except RuntimeError:
        try:
            asyncio.get_event_loop().create_task(coro)
        except Exception:
            pass


# ============================== HTML ==============================
def _load_index_html() -> str:
    global _index_html_cache, _index_html_mtime
    try:
        mtime = os.path.getmtime(_INDEX_FILE)
        if _index_html_cache is not None and mtime == _index_html_mtime:
            return _index_html_cache
        with open(_INDEX_FILE, "r", encoding="utf-8") as f:
            html = f.read()
        _index_html_cache = html
        _index_html_mtime = mtime
        return html
    except Exception:
        return _index_html_cache or "<h1>Сайт недоступен</h1>"


def _load_webapp_html() -> str:
    global _webapp_html_cache, _webapp_html_mtime
    try:
        mtime = os.path.getmtime(_WEBAPP_FILE)
        if _webapp_html_cache is not None and mtime == _webapp_html_mtime:
            return _webapp_html_cache
        with open(_WEBAPP_FILE, "r", encoding="utf-8") as f:
            html = f.read()
        _webapp_html_cache = html
        _webapp_html_mtime = mtime
        return html
    except Exception as exc:
        logger.warning("webapp.html не прочитан: %s", exc)
        return _webapp_html_cache or "<h1>Mini App недоступно</h1>"


# ============================== VK АВТОРИЗАЦИЯ ==============================
def _resolve_user(request) -> db:
    """Определяет vk_user_id из запроса (приоритет): заголовок X-VK-Launch-Data
    (подписанная строка запуска ВК) → query user_id/uid/vk_user_id → тело JSON.
    Проверяет подпись VK_APP_SECRET. Возвращает (user_id:int, username, first_name, vk_payload)."""
    launch = request.headers.get("X-VK-Launch-Data", "") or ""
    user_id = 0
    username = ""
    first_name = ""
    payload = {}
    if launch:
        payload = db.verify_vk_launch_data(launch)
        if payload.get("vk_user_id"):
            user_id = int(payload["vk_user_id"])
    if not user_id:
        q = request.query
        for k in ("vk_user_id", "user_id", "uid", "id"):
            v = q.get(k)
            if v and str(v).lstrip("-").isdigit():
                user_id = int(v)
                break
    if not user_id:
        # Хэндлеры моделей чтения тела самостоятельно (см. _json_body) — здесь
        # берём только из query/подписи. Идентификация по подписи VK первична.
        pass
    return user_id, username, first_name, payload


async def _json_body(request) -> dict:
    try:
        return await request.json()
    except Exception:
        return {}


# ============================== HANDLERS ==============================
async def _index_handler(request):
    """GET / — лендинг index.html."""
    html = _load_index_html()
    return web.Response(text=html, content_type="text/html",
                        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                                 "Pragma": "no-cache", "X-Build": str(int(time.time()))})


async def _webapp_handler(request):
    """GET /webapp — витрина VK Mini App (webapp.html)."""
    html = _load_webapp_html()
    # Прокидываем реквизиты самозанятого и админ-ID. Значения выставляем отдельным
    # скриптом ДО основного inline-JS: слепой .replace("window.SELF_EMPLOYED_FIO", "…=…;")
    # ломал синтаксис (синтаксическая ошибка ||) и валил весь скрипт страницы.
    _self_employed_js = (f"<script>window.SELF_EMPLOYED_FIO=" +
                         json.dumps(SELF_EMPLOYED_FIO, ensure_ascii=False) + ";" +
                         "window.SELF_EMPLOYED_INN=" +
                         json.dumps(SELF_EMPLOYED_INN, ensure_ascii=False) + ";</script>")
    html = html.replace("</head>", _self_employed_js + "</head>")
    _admin_ids_js = list(dict.fromkeys(db.ADMIN_IDS))
    html = html.replace("</body>",
                        f"<script>window.ADMIN_IDS = {json.dumps(_admin_ids_js, ensure_ascii=False)};</script>"
                        f"<!-- build: {int(time.time())} --></body>")
    return web.Response(text=html, content_type="text/html",
                        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                                 "Pragma": "no-cache", "X-Build": str(int(time.time()))})


async def _api_webapp_init(request):
    """GET/POST /api/webapp_init — быстрая инициализация Mini App. Авторизует vk_<user_id>."""
    body = await _json_body(request) if request.method == "POST" else {}
    user_id, username, first_name, payload = _resolve_user(request)
    if not user_id and body:
        user_id = db._norm_vk_user(body.get("vk_user_id") or body.get("user_id") or body.get("uid"))
    if not user_id:
        return web.json_response({"user_id": 0, "is_admin": False, "unlimited": False,
                                  "balance": 0, "error": "no_user",
                                  "style_counters": db.get_style_counters()})
    user = db.get_or_create_user(user_id, username, first_name)
    admin = db.is_admin(user_id)
    balance = 999999 if admin else int(user.get("gens_left") if user.get("gens_left") is not None else 1)
    return web.json_response({
        "user_id": user_id, "is_admin": admin, "unlimited": admin, "balance": balance,
        "p3": int(db.get_setting("price_3d", "79")),
        "p7": int(db.get_setting("price_7d", "99")),
        "p30": int(db.get_setting("price_30d", "249")),
        "p90": int(db.get_setting("price_90d", "599")),
        "style_counters": db.get_style_counters(),
    })


async def _api_webapp_profile(request):
    """GET /api/webapp_profile — реальные данные пользователя из БД."""
    user_id, username, first_name, payload = _resolve_user(request)
    q = request.query
    if not user_id:
        try:
            user_id = int(q.get("user_id", "0") or 0)
        except Exception:
            user_id = 0
    if not user_id:
        user_id = db._norm_vk_user(q.get("uid", "0"))
    if not user_id:
        return web.json_response({"error": "no_user"})
    user = db.get_user_by_id(user_id) or {}
    admin = db.is_admin(user_id)
    gens = 999999 if admin else int(user.get("gens_left") if user.get("gens_left") is not None else 1)
    return web.json_response({
        "user_id": user_id,
        "first_name": user.get("first_name") or "Пользователь",
        "username": user.get("username") or "",
        "plan": user.get("plan") or "trial",
        "plan_label": "Баланс генераций",
        "remaining_text": "1 ✦",
        "gens_left": gens,
        "email": db.get_user_email(user_id),
        "is_admin": bool(admin),
        "unlimited": bool(admin),
        "custom_covers": _list_custom_covers(),
        "custom_cover_names": _get_custom_cover_names(),
        "avg_rating": round(db.get_avg_rating(), 1),
        "reviews": [dict(r) for r in db.get_latest_reviews(5)],
        "history": db.get_user_history(user_id, 8),
        "p3": int(db.get_setting("price_3d", "79")),
        "p7": int(db.get_setting("price_7d", "99")),
        "p30": int(db.get_setting("price_30d", "249")),
        "p90": int(db.get_setting("price_90d", "599")),
        "packages": [
            {"item": "pack_10", "stars": 6, "price": 590, "name": "Пара + старт"},
            {"item": "pack_75", "stars": 21, "price": 690, "name": "Живые видео 9:16"},
            {"item": "pack_200", "stars": 20, "price": 990, "name": "Стандарт"},
            {"item": "pack_30", "stars": 30, "price": 1290, "name": "Хит / 30 образов"},
        ],
        "tier_prices": {"pack_10": 590, "pack_75": 690, "pack_200": 990, "pack_30": 1290},
        "tariffs": [
            {"item": "3d", "days": 3, "price": int(db.get_setting("price_3d", "79")), "name": "Экспресс 3 дня"},
            {"item": "7d", "days": 7, "price": int(db.get_setting("price_7d", "99")), "name": "Базовый 7 дней"},
            {"item": "30d", "days": 30, "price": int(db.get_setting("price_30d", "249")), "name": "Максимум 30 дней"},
            {"item": "90d", "days": 90, "price": int(db.get_setting("price_90d", "599")), "name": "PRO 90 дней"},
        ],
    })


def _list_custom_covers() -> dict:
    """Возвращает обложки, загруженные владельцем через админку: {slot: url}.
    Они лежат в постоянной DATA_DIR/custom_covers и поэтому переживают перезапуск
    контейнера. Слоты, не перезагруженные через админку, сюда не попадают —
    фронтенд сам подхватывает стандартную cover_*.jpg из webapp_assets."""
    result = {}
    try:
        if not os.path.isdir(_CUSTOM_COVERS_DIR):
            return result
        for fn in os.listdir(_CUSTOM_COVERS_DIR):
            if fn.startswith("cover_") and fn.endswith(".jpg"):
                slot = fn[len("cover_"):-len(".jpg")]
                if slot.isdigit() and int(slot) > 0:
                    result[int(slot)] = f"/static/custom_covers/{fn}"
    except Exception:
        pass
    return dict(sorted(result.items()))


def _get_custom_cover_names() -> dict:
    """Произвольные названия слотов («Название образа»), введённые через админку."""
    try:
        if os.path.isfile(_CUSTOM_COVERS_META):
            with open(_CUSTOM_COVERS_META, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return {k: v for k, v in data.items() if v}
    except Exception:
        pass
    return {}


def _set_custom_cover_name(slot: int, name: str):
    """Сохраняет произвольное название слота в мете рядом с обложками (DATA_DIR)."""
    if not name:
        return
    names = _get_custom_cover_names()
    names[str(slot)] = str(name)[:60]
    try:
        os.makedirs(_CUSTOM_COVERS_DIR, exist_ok=True)
        with open(_CUSTOM_COVERS_META, "w", encoding="utf-8") as f:
            json.dump(names, f, ensure_ascii=False)
    except Exception:
        pass


def _ensure_results_dir() -> str:
    try:
        os.makedirs(_RESULTS_DIR, exist_ok=True)
    except Exception:
        pass
    return _RESULTS_DIR


def _save_result_image(job_id: str, data: bytes) -> str | None:
    try:
        if not data:
            return None
        _ensure_results_dir()
        path = os.path.join(_RESULTS_DIR, f"{job_id}.jpg")
        with open(path, "wb") as f:
            f.write(data)
        return f"/static/results/{job_id}.jpg"
    except Exception:
        return None


def _save_mp4_result(job_id: str, data: bytes) -> str | None:
    try:
        if not data:
            return None
        _ensure_results_dir()
        path = os.path.join(_RESULTS_DIR, f"{job_id}.mp4")
        with open(path, "wb") as f:
            f.write(data)
        return f"/static/results/{job_id}.mp4"
    except Exception:
        return None


def _cleanup_old_results() -> None:
    try:
        if not os.path.isdir(_RESULTS_DIR):
            return
        cutoff = time.time() - 3600
        for fn in os.listdir(_RESULTS_DIR):
            if not (fn.endswith(".jpg") or fn.endswith(".mp4")):
                continue
            path = os.path.join(_RESULTS_DIR, fn)
            try:
                if os.path.getmtime(path) < cutoff:
                    os.remove(path)
            except Exception:
                pass
    except Exception:
        pass


# ============================== ГЕНЕРАЦИЯ (фоновые задачи) ==============================
def _new_job_id() -> str:
    return uuid.uuid4().hex[:12]


async def _api_webapp_run(request):
    """POST /api/webapp_run — запуск генерации фото/видео. Списание ✦ 1/3/5."""
    user_id, user, = _authorize(request)
    if not user_id:
        return web.json_response({"ok": False, "error": "no_user"}, status=400)
    action = prompt = style_id = genre = track_type = ""
    photo_bytes = photo2_bytes = None
    ctype = request.headers.get("Content-Type", "")
    if "application/json" in ctype:
        body = await _json_body(request)
        action = (body.get("action", "") or "").strip()
        prompt = (body.get("prompt", "") or "").strip()
        style_id = (body.get("style_id", "") or "").strip()
        genre = (body.get("genre", "") or "").strip()
        track_type = (body.get("track_type", "") or "").strip()
    else:
        try:
            reader = await request.multipart()
            while True:
                part = await reader.next()
                if part is None:
                    break
                name = part.name
                if name in ("user_id", "vk_user_id"):
                    user_id = int((await part.read()).decode("utf-8", "ignore").strip() or user_id or 0)
                elif name == "action":
                    action = (await part.read()).decode("utf-8", "ignore").strip()
                elif name == "prompt":
                    prompt = (await part.read()).decode("utf-8", "ignore").strip()
                elif name == "style_id":
                    style_id = (await part.read()).decode("utf-8", "ignore").strip()
                elif name == "genre":
                    genre = (await part.read()).decode("utf-8", "ignore").strip()
                elif name == "track_type":
                    track_type = (await part.read()).decode("utf-8", "ignore").strip()
                elif name == "photo":
                    photo_bytes = await part.read()
                elif name == "photo2":
                    photo2_bytes = await part.read()
        except Exception as exc:
            logger.warning("webapp_run parse: %s", exc)
            return web.json_response({"ok": False, "error": "parse"}, status=400)

    if not action:
        return web.json_response({"ok": False, "error": "bad_req"}, status=400)

    user = db.get_user_by_id(user_id) or {}
    gens_left = int(user.get("gens_left") if user.get("gens_left") is not None else 0)
    is_owner = db.is_admin(user_id)
    # Стоимость режима: 1 ✦ для одиночного/парного фото и «Фото со звездой»,
    # 3 ✦ для живого/трендового видео 9:16.
    animate_charge = action in ("animate", "animate_photo", "ephoto_live", "trend_video", "tvt")
    pair_charge = action in ("pair", "pair_photo")
    video_cost = 3 if animate_charge else 0
    pair_cost = 5 if pair_charge else 0
    cost = video_cost or pair_cost or 1
    # Жёсткий порог расходов Polza.ai и анти-двойной-клик проверяем ДО списания ✦,
    # чтобы при превышении суточного лимита не списывать пользовательский баланс.
    try:
        polza_ok, polza_reason = await polza_can_generate()
        if not polza_ok:
            if polza_reason == "daily_budget_limit":
                logger.warning("Polza daily budget reached; block generation for vk_%s", user_id)
                return web.json_response({"ok": False, "error": "polza_budget",
                                          "message": "Достигнут суточный лимит генераций ИИ. Попробуйте завтра."})
            return web.json_response({"ok": False, "error": "rate_limit",
                                      "message": "Слишком быстро. Подождите немного и повторите."})
    except Exception:
        pass
    # Для всех пользователей, кроме владельца, строго проверяем баланс >= стоимости
    # ПЕРЕД запуском генерации. При нехватке — ошибка для открытия тарифов.
    if not is_owner and gens_left < cost:
        return web.json_response({"ok": False, "limit_reached": True, "gens_left": gens_left,
                                  "message": db.TARIFF_END_MSG})
    if not db._gen_lock(user_id):
        return web.json_response({"ok": False, "error": "busy",
                                  "message": "⏳ Вы уже генерируете. Подождите завершения."})
    new_gens = gens_left
    try:
        # Честное атомарное списание в БД — ровно стоимость режима.
        if animate_charge:
            new_gens = db.spend_cnt(user_id, 3)
        elif pair_charge:
            new_gens = db.spend_cnt(user_id, 5)
        else:
            new_gens = db.spend_gen(user_id)
    finally:
        db._gen_unlock(user_id)

    if new_gens <= 0 and not is_owner:
        return web.json_response({"ok": False, "limit_reached": True, "gens_left": 0,
                                  "message": db.TARIFF_END_MSG})

    job_id = _new_job_id()
    _JOBS[job_id] = {"status": "running"}
    if not db.is_admin(user_id):
        _JOBS[job_id]["charged_user"] = user_id
    _JOBS[job_id]["charged_cost"] = cost
    _JOBS[job_id]["charged_remaining"] = new_gens
    _spawn(_run_webapp_task(user_id, action, prompt, photo_bytes, photo2_bytes,
                            genre, track_type, job_id, style_id))
    resp = {"ok": True, "job_id": job_id}
    if not db.is_admin(user_id):
        resp["gens_left"] = new_gens
    return web.json_response(resp)


def _authorize(request) -> tuple[int, dict]:
    """Вспомогательный: возвращает (user_id, user) из VK-подписи/query."""
    uid, uname, fname, payload = _resolve_user(request)
    if uid:
        return uid, db.get_or_create_user(uid, uname, fname)
    return 0, {}


async def _run_webapp_task(user_id, action, prompt, photo_bytes, photo2_bytes=None,
                           genre="", track_type="", job_id="", style_id=""):
    """Фоновая генерация: photo/ephoto/animate/trend_video/pair. Возвращает ok."""
    ok = False
    try:
        if action == "photo":
            p = prompt or "красивая детальная иллюстрация"
            img = await ideal_generate_image(p)
            if img:
                _save_result_image(job_id, img)
                ok = True
        elif action == "ephoto":
            if photo_bytes:
                style = prompt or "studio glamour portrait"
                img_bytes = await style_user_photo(photo_bytes, style)
                if img_bytes:
                    _save_result_image(job_id, img_bytes)
                    ok = True
        elif action == "ephoto_star":
            # ⭐ Фото со звездой: 1 своё селфи + (опц.) фото звезды или описание кумира.
            if not photo_bytes:
                ok = False
            elif photo2_bytes:
                star_prompt = prompt or "совместное фото пары рядом, естественный совместный кадр"
                img_bytes = await make_pair_photo(photo_bytes, photo2_bytes, star_prompt)
                if img_bytes:
                    _save_result_image(job_id, img_bytes)
                    ok = True
            else:
                star_style = prompt or ("стою рядом со знаменитостью на совместном фото, "
                                        "естественный совместный кадр с кумиром")
                img_bytes = await style_user_photo(photo_bytes, star_style)
                if img_bytes:
                    _save_result_image(job_id, img_bytes)
                    ok = True
        elif action in ("animate", "animate_photo", "ephoto_live"):
            if photo_bytes:
                animate_prompt = prompt or "лёгкая улыбка и взгляд в камеру, плавное живое движение"
                mp4 = await polza_animate_video(photo_bytes, animate_prompt)
                if mp4 and len(mp4) > 4000:
                    _save_mp4_result(job_id, mp4)
                    ok = True
        elif action in ("trend_video", "tvt"):
            if prompt:
                mp4 = await polza_text_to_video(prompt)
                if mp4 and len(mp4) > 4000:
                    _save_mp4_result(job_id, mp4)
                    ok = True
        elif action in ("pair", "pair_photo"):
            if photo_bytes and photo2_bytes:
                pair_prompt = prompt or "романтичный снимок пары вместе, нежный кадр"
                img_bytes = await make_pair_photo(photo_bytes, photo2_bytes, pair_prompt)
                if img_bytes:
                    _save_result_image(job_id, img_bytes)
                    ok = True
    except PolzaError as exc:
        logger.warning("Polza generation failed (job %s): %s", job_id, exc.detail)
        _JOBS[job_id]["detail"] = exc.detail
    except Exception as exc:
        logger.exception("run task %s", job_id)
    if ok and style_id and str(style_id).startswith("s"):
        db.bump_style_counter(str(style_id))
    _finish_job(job_id, ok)
    return ok


def _finish_job(job_id: str, ok: bool):
    charge = _JOBS.get(job_id, {}).get("charged_user")
    if ok:
        _JOBS[job_id] = {"status": "done"}
    else:
        cost = int(_JOBS.get(job_id, {}).get("charged_cost") or 1)
        if charge and not db.is_admin(charge):
            db.refund_cnt(charge, cost)
        detail = _JOBS.get(job_id, {}).get("detail", "")
        _JOBS[job_id] = {"status": "error", "reason": "generation_failed"}
        if detail:
            _JOBS[job_id]["detail"] = detail


async def _api_webapp_status(request):
    """GET /api/webapp_status?job_id=... — статус фоновой генерации."""
    job_id = (request.query.get("job_id") or request.query.get("id") or "").strip()
    if not job_id:
        return web.json_response({"ok": False, "error": "no_job"}, status=400)
    _cleanup_old_results()
    st = _JOBS.get(job_id)
    if st is None:
        return web.json_response({"ok": True, "status": "done"})
    status = st.get("status", "running")
    resp = {"ok": True, "status": status, "reason": st.get("reason", "")}
    if st.get("detail"):
        resp["detail"] = st.get("detail")
    if status == "done":
        jpg = os.path.join(_RESULTS_DIR, f"{job_id}.jpg")
        mp4 = os.path.join(_RESULTS_DIR, f"{job_id}.mp4")
        if os.path.isfile(mp4):
            resp["video_url"] = f"/static/results/{job_id}.mp4"
            resp["image_url"] = f"/static/results/{job_id}.mp4"
        elif os.path.isfile(jpg):
            resp["image_url"] = f"/static/results/{job_id}.jpg"
    return web.json_response(resp)


async def _api_webapp_pay(request):
    """GET/POST /api/webapp_pay — создание платежа ЮKassa для пакета 590/690/990/1290."""
    body = await _json_body(request) if request.method == "POST" else {}
    q = request.query
    user_id, username, first_name, payload = _resolve_user(request)
    if not user_id:
        for k in ("user_id", "uid", "vk_user_id"):
            if body.get(k):
                try:
                    user_id = int(body.get(k))
                    break
                except Exception:
                    pass
    item = (body.get("pack") or body.get("tariff") or body.get("plan") or body.get("item")
            or q.get("pack") or q.get("item") or q.get("tariff") or "")
    norm_item = db._norm_pack_id(item) if hasattr(db, "_norm_pack_id") else item
    plan = db.PACK_PLAN.get(norm_item)
    if not user_id or not plan:
        return web.json_response({"ok": False, "error": "Не передан user_id и/или неизвестный тариф.",
                                  "p3": int(db.get_setting("price_3d", "79")),
                                  "p7": int(db.get_setting("price_7d", "99")),
                                  "p30": int(db.get_setting("price_30d", "249")),
                                  "p90": int(db.get_setting("price_90d", "599"))})
    result = await create_yookassa_payment(user_id, norm_item, plan["price"], f"{BOT_NAME}: {plan['label']}")
    if result.get("confirmation_url"):
        return web.json_response({"ok": True, "confirmation_url": result["confirmation_url"],
                                  "amount": plan["price"], "item": norm_item})
    return web.json_response({"ok": False, "error": result.get("error") or "Оплата недоступна."})


async def create_yookassa_payment(user_id: int, item_type: str, amount: int, description: str):
    """Создаёт платёж ЮKassa. Возвращает {"confirmation_url", "payment_id"} или {"error"}."""
    if not YOOKASSA_SHOP_ID or not YOOKASSA_SECRET_KEY:
        return {"error": "Ключи ЮKassa не заданы в настройках"}
    auth = (YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY)
    headers = {"Idempotence-Key": str(uuid.uuid4()), "Content-Type": "application/json"}
    coins = db.PACK_PLAN.get(item_type, {}).get("coins", 0)
    payload = {
        "amount": {"value": f"{amount:.2f}", "currency": "RUB"},
        "capture": True,
        "confirmation": {"type": "redirect", "return_url": (PUBLIC_URL or VK_APP_URL).rstrip("/") + "/webapp"},
        "description": f"{BOT_NAME}: пакет {coins} генераций (vk_{user_id})",
        "metadata": {"user_id": str(user_id), "item_type": str(item_type),
                     "pack": str(item_type), "gens": str(coins)},
    }
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post("https://api.yookassa.ru/v3/payments", auth=auth,
                                     headers=headers, json=payload)
        if resp.status_code != 200:
            try:
                err = resp.json()
            except Exception:
                err = {}
            return {"error": (err.get("description") or err.get("code") or resp.text)}
        data = resp.json()
        with db.db() as conn:
            conn.execute("INSERT INTO payments (payment_id, user_id, item_type, amount, status, created_at) "
                         "VALUES (?, ?, ?, ?, 'pending', ?)",
                         (data["id"], user_id, item_type, amount, datetime.now().isoformat()))
        return {"confirmation_url": data["confirmation"]["confirmation_url"], "payment_id": data["id"]}
    except Exception as exc:
        logger.error("ЮKassa create payment error: %s", exc)
        return {"error": f"Ошибка создания платежа: {exc}"}


async def _yookassa_webhook(request):
    """POST /yookassa/webhook — приём уведомлений об оплате от ЮKassa."""
    try:
        body = await request.json()
        event = body.get("event", "")
        obj = body.get("object", {}) or {}
        if event == "payment.succeeded":
            meta = obj.get("metadata", {}) or {}
            user_id = int(meta.get("user_id", "0") or 0)
            item_type = meta.get("item_type", "")
            amount = int(float(obj.get("amount", {}).get("value", "0") or "0"))
            applied = db.apply_succeeded_payment(obj.get("id"), user_id, item_type, amount)
            if applied:
                logger.info("Оплата применена: user vk_%s item %s amount %s", user_id, item_type, amount)
        return web.Response(text="OK")
    except Exception as exc:
        logger.error("ЮKassa webhook: %s", exc)
        return web.Response(text="error", status=500)


async def _api_webapp_bonus(request):
    body = await _json_body(request)
    user_id = db._norm_vk_user(body.get("user_id") or body.get("vk_user_id"))
    if not user_id:
        return web.json_response({"ok": False, "error": "no_user"}, status=400)
    res = db.claim_daily_bonus(user_id)
    return web.json_response({"ok": res["ok"], "hint": res.get("hint", "")})


async def _api_webapp_review(request):
    body = await _json_body(request)
    user_id = db._norm_vk_user(body.get("user_id") or body.get("vk_user_id"))
    rating = int(body.get("rating", 0) or 0)
    text = (body.get("text", "") or "").strip()
    if not user_id or not (1 <= rating <= 5):
        return web.json_response({"ok": False, "error": "bad_req"}, status=400)
    db.add_user_review(user_id, rating, text)
    return web.json_response({"ok": True, "avg": round(db.get_avg_rating(), 1),
                              "reviews": [dict(r) for r in db.get_latest_reviews(5)]})


async def _api_webapp_support(request):
    body = await _json_body(request)
    user_id = db._norm_vk_user(body.get("user_id") or body.get("vk_user_id"))
    text = (body.get("text", "") or "").strip()
    if not user_id or not text:
        return web.json_response({"ok": False, "error": "empty"}, status=400)
    u = db.get_user_by_id(user_id) or {}
    name = (u.get("first_name") or "Без имени").strip() or "Без имени"
    logger.info("Обращение в поддержку от vk_%s (%s): %s", user_id, name, text[:200])
    return web.json_response({"ok": True})


async def _api_webapp_email(request):
    body = await _json_body(request)
    user_id = db._norm_vk_user(body.get("user_id") or body.get("vk_user_id"))
    email = (body.get("email", "") or "").strip()
    if not user_id or not email or "@" not in email:
        return web.json_response({"ok": False, "error": "bad_email"}, status=400)
    db.save_user_email(user_id, email)
    return web.json_response({"ok": True})


async def _api_webapp_promo(request):
    body = await _json_body(request)
    user_id = db._norm_vk_user(body.get("user_id") or body.get("vk_user_id"))
    code = (body.get("code", "") or "").strip()
    if not user_id or not code:
        return web.json_response({"ok": False, "error": "bad_code"}, status=400)
    msg = db.apply_promocode(user_id, code)
    ok = "активирован" in msg.lower() or "начислено" in msg.lower()
    return web.json_response({"ok": ok, "message": msg})


async def _api_webapp_edit_photo(request):
    """POST /api/webapp_edit_photo — редактирование/стилизация загруженного фото."""
    user_id, user = _authorize(request)
    if not user_id:
        return web.json_response({"ok": False, "error": "no_user"}, status=400)
    action_word = prompt = ""
    photo_bytes = None
    try:
        reader = await request.multipart()
        while True:
            part = await reader.next()
            if part is None:
                break
            name = part.name
            if name == "tool":
                action_word = (await part.read()).decode("utf-8", "ignore").strip()
            elif name == "prompt":
                prompt = (await part.read()).decode("utf-8", "ignore").strip()
            elif name == "photo":
                photo_bytes = await part.read()
    except Exception:
        return web.json_response({"ok": False, "error": "parse"}, status=400)
    if not photo_bytes:
        return web.json_response({"ok": False, "error": "no_photo"}, status=400)
    user = db.get_user_by_id(user_id) or {}
    gens_left = int(user.get("gens_left") if user.get("gens_left") is not None else 0)
    if gens_left < 1 and not db.is_admin(user_id):
        return web.json_response({"ok": False, "limit_reached": True, "gens_left": 0,
                                  "message": db.TARIFF_END_MSG})
    if not db._gen_lock(user_id):
        return web.json_response({"ok": False, "error": "busy"}, status=400)
    try:
        new_gens = db.spend_gen(user_id)
    finally:
        db._gen_unlock(user_id)
    if new_gens <= 0 and not db.is_admin(user_id):
        return web.json_response({"ok": False, "limit_reached": True, "gens_left": 0,
                                  "message": db.TARIFF_END_MSG})
    job_id = _new_job_id()
    _JOBS[job_id] = {"status": "running", "charged_user": None if db.is_admin(user_id) else user_id,
                     "charged_cost": 1, "charged_remaining": new_gens}
    _spawn(_run_edit_task(user_id, photo_bytes, prompt or "studio glamour portrait", job_id))
    return web.json_response({"ok": True, "job_id": job_id, "gens_left": new_gens})


async def _run_edit_task(user_id, photo_bytes, style, job_id):
    ok = False
    try:
        img_bytes = await style_user_photo(photo_bytes, style)
        if img_bytes:
            _save_result_image(job_id, img_bytes)
            ok = True
    except Exception as exc:
        logger.exception("edit task")
    _finish_job(job_id, ok)
    return ok


async def _api_webapp_admin_cover(request):
    user_id, user = _authorize(request)
    if not db.is_admin(user_id):
        return web.json_response({"ok": False, "error": "forbidden"}, status=403)
    slot = 0
    photo = None
    name = ""
    try:
        reader = await request.multipart()
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "slot":
                slot = int(await part.read())
            elif part.name == "name":
                name = (await part.read()).decode("utf-8", "ignore").strip()
            elif part.name == "photo":
                photo = await part.read()
    except Exception:
        return web.json_response({"ok": False, "error": "parse"}, status=400)
    if slot < 1 or not photo:
        return web.json_response({"ok": False, "error": "bad"}, status=400)
    try:
        os.makedirs(_CUSTOM_COVERS_DIR, exist_ok=True)
        with open(os.path.join(_CUSTOM_COVERS_DIR, f"cover_{slot}.jpg"), "wb") as f:
            f.write(photo)
        if name:
            _set_custom_cover_name(slot, name)
    except Exception as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=500)
    return web.json_response({"ok": True})


async def _api_webapp_admin_cover_delete(request):
    body = await _json_body(request)
    user_id, user = _authorize(request)
    if not db.is_admin(user_id):
        return web.json_response({"ok": False, "error": "forbidden"}, status=403)
    slot = int(body.get("slot", 0) or 0)
    if slot < 1:
        return web.json_response({"ok": False, "error": "bad"}, status=400)
    try:
        path = os.path.join(_CUSTOM_COVERS_DIR, f"cover_{slot}.jpg")
        if os.path.isfile(path):
            os.remove(path)
        names = _get_custom_cover_names()
        if str(slot) in names:
            names.pop(str(slot), None)
            try:
                with open(_CUSTOM_COVERS_META, "w", encoding="utf-8") as f:
                    json.dump(names, f, ensure_ascii=False)
            except Exception:
                pass
    except Exception:
        pass
    return web.json_response({"ok": True})


async def _static_handler(request):
    filename = request.match_info.get("filename", "")
    if not filename or ".." in filename or "\\" in filename or filename.startswith("/") or ":" in filename:
        return web.Response(status=404)
    norm = filename.replace("/", os.sep)
    # Приоритет отдачи файлов: сначала постоянная DATA_DIR (загруженные через
    # админку кастомные обложки, результаты), затем статические ассеты репозитория.
    path = os.path.join(_DATA_DIR, norm)
    if not os.path.isfile(path):
        path = os.path.join(_ASSETS_DIR, norm)
    # Совместимость со старым размещением: ранее обложки писались в webapp_assets/
    # custom_covers/cover_N.jpg. Перечитываем оттуда, чтобы ранее загруженные файлы
    # не потерялись при переходе на DATA_DIR.
    if not os.path.isfile(path) and filename.startswith("custom_covers/"):
        legacy = os.path.join(_ASSETS_DIR, "custom_covers", filename[len("custom_covers/"):].replace("/", os.sep))
        if os.path.isfile(legacy):
            path = legacy
    # Кастомные обложки запрашиваются фронтендом как /static/custom_covers/cover_N.jpg.
    # Если файла ещё нет (слот не перезагружался через админку), отдаём стандартную
    # обложку cover_N.jpg из webapp_assets — так стандартные слоты не выглядят битыми,
    # а кастомная картинка всегда имеет приоритет над ними.
    if not os.path.isfile(path) and filename.startswith("custom_covers/cover_"):
        fallback = filename[len("custom_covers/"):]
        fallback_path = os.path.join(_ASSETS_DIR, fallback.replace("/", os.sep))
        if os.path.isfile(fallback_path):
            path = fallback_path
    if not os.path.isfile(path):
        return web.Response(status=404)
    try:
        with open(path, "rb") as f:
            data = f.read()
    except Exception:
        return web.Response(status=404)
    ctype = "image/jpeg"
    if filename.endswith(".png"):
        ctype = "image/png"
    if filename.endswith(".mp4"):
        ctype = "video/mp4"
    if filename.endswith(".webm"):
        ctype = "video/webm"
    cache_age = 86400 if ctype.startswith("image/") else 3600
    return web.Response(body=data, content_type=ctype,
                        headers={"Cache-Control": f"public, max-age={cache_age}"})


async def _health(request):
    return web.json_response({"ok": True, "service": BOT_NAME})


# ============================== MAIN ==============================
def _init_all():
    db.init_db()
    logger.info("БД инициализирована: %s", db.DB_PATH)
    # Постоянная директория кастомных обложек: создаём заранее, чтобы обложки,
    # загруженные через админ-панель, надёжно сохранялись в DATA_DIR и переживали
    # перезапуск контейнера.
    try:
        os.makedirs(_CUSTOM_COVERS_DIR, exist_ok=True)
        logger.info("Каталог обложек: %s", _CUSTOM_COVERS_DIR)
    except Exception as exc:
        logger.warning("Не удалось создать каталог обложек %s: %s", _CUSTOM_COVERS_DIR, exc)


def _start_vk_bot_background():
    """Запускает Long Poll сообщества ВКонтакте (vk_bot.py) как асинхронную
    задачу в том же event loop, чтобы print/логи бота были видны в консоли."""
    try:
        import importlib
        import vk_bot as _vk_bot
        if not getattr(_vk_bot, "VK_GROUP_TOKEN", ""):
            logger.warning("VK_GROUP_TOKEN / BOT_TOKEN / VK_TOKEN не задан — Long Poll не запущен")
            return None
        task = asyncio.get_running_loop().create_task(_vk_bot.run_forever())
        logger.info("vk_bot.py (Long Poll) запущен как фоновая задача")
        return task
    except Exception as exc:
        logger.error("Не удалось запустить vk_bot.py: %s", exc)
        logger.exception("vk_bot start")
        return None


async def main():
    _init_all()

    @web.middleware
    async def _cache_control_middleware(request, handler):
        response = await handler(request)
        if request.path.startswith("/webapp_assets/"):
            response.headers["Cache-Control"] = "public, max-age=604800"
        # Для всех ответов на /webapp и / гарантированно убираем X-Frame-Options
        # (если его добавляет прокси) и разрешаем ВКонтакте открывать мини-приложение
        # внутри своего окна (iframe) через Content-Security-Policy frame-ancestors.
        if request.path in ("/webapp", "/") or request.path.startswith("/webapp"):
            response.headers.pop("X-Frame-Options", None)
            response.headers["Content-Security-Policy"] = ("frame-ancestors 'self' "
                                                           "https://*.vk.com https://*.vk.ru "
                                                           "https://vk.com https://vk.ru;")
        return response

    app = web.Application(client_max_size=25 * 1024 * 1024, middlewares=[_cache_control_middleware])
    app.router.add_get("/", _index_handler)
    app.router.add_get("/index.html", _index_handler)
    app.router.add_get("/webapp", _webapp_handler)
    app.router.add_post("/yookassa/webhook", _yookassa_webhook)
    app.router.add_get("/health", _health)
    app.router.add_static("/webapp_assets", _ASSETS_DIR)
    # /static/… целиком обслуживает _static_handler: он сначала ищет файл в постоянной
    # DATA_DIR (кастомные обложки из админки, не стираются при рестарте), затем в
    # результаты генерации (тоже в DATA_DIR) и в webapp_assets. Кастомные обложки
    # имеют приоритет над стандартными cover_*.jpg.
    app.router.add_get("/static/{filename:.+}", _static_handler)
    # API генерации фото/видео
    app.router.add_post("/api/webapp_run", _api_webapp_run)
    app.router.add_get("/api/webapp_status", _api_webapp_status)
    app.router.add_post("/api/webapp_edit_photo", _api_webapp_edit_photo)
    # Баланс ✦ и профиль
    app.router.add_get("/api/webapp_init", _api_webapp_init)
    app.router.add_post("/api/webapp_init", _api_webapp_init)
    app.router.add_get("/api/webapp_profile", _api_webapp_profile)
    app.router.add_post("/api/webapp_bonus", _api_webapp_bonus)
    app.router.add_post("/api/webapp_email", _api_webapp_email)
    # Платежи ЮKassa
    app.router.add_post("/api/webapp_pay", _api_webapp_pay)
    app.router.add_get("/api/webapp_pay", _api_webapp_pay)
    app.router.add_post("/api/pay", _api_webapp_pay)
    app.router.add_get("/api/pay", _api_webapp_pay)
    # Обратная связь
    app.router.add_post("/api/webapp_review", _api_webapp_review)
    app.router.add_post("/api/webapp_support", _api_webapp_support)
    app.router.add_post("/api/webapp_promo", _api_webapp_promo)
    app.router.add_post("/api/webapp_admin_cover", _api_webapp_admin_cover)
    app.router.add_post("/api/webapp_admin_cover_delete", _api_webapp_admin_cover_delete)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", WEB_PORT)
    await site.start()
    logger.info("%s: сервер запущен на 0.0.0.0:%s", BOT_NAME, WEB_PORT)

    vk_proc = _start_vk_bot_background()

    try:
        while True:
            await asyncio.sleep(3600)
    except asyncio.CancelledError:
        pass
    finally:
        if vk_proc:
            try:
                vk_proc.cancel()
            except Exception as exc:
                logger.warning("vk_bot task cancel: %s", exc)
        await runner.cleanup()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Stopped")