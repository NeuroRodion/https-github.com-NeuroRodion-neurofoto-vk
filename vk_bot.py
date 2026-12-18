# -*- coding: utf-8 -*-
"""Бот сообщества ВКонтакте «НейроФото: ИИ фотостудия».

Работает через Long Poll API сообщества (библиотека vk-api). Токен читается из
VK_GROUP_TOKEN, либо стандартных BOT_TOKEN / VK_TOKEN. Обрабатывает входящие
сообщения группы:
- основная клавиатура с нативными кнопками open_app (открытие мини-приложения
  по хэшам: старт, tariffs, animate) и текстовыми кнопками «💰 Мой баланс» /
  «❓ Как это работает»;
- inline-кнопка open_app «🚀 Запустить фотостудию» к приветствию и ответам;
- при отправке селфи в чат — запускает генерацию через polza_core со списанием 1 ✦
  и отправляет готовое фото обратно (с возвратом 1 ✦ при ошибке API).
Запускается в фоне из main.py (Long Poll цикл).
"""
import asyncio
import json
import logging
import os
import time

import httpx

import db_core as db
import polza_core

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("neuralphoto.vkbot")

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

_FALLBACK_VK_GROUP_TOKEN = "vk1.a.iPPpKJLwg0T_i3WpNbJQs87xaofAAvGzoV6IqdlBlPRGOt6YNJnKZ8_kt5r9nTvtdumiSnH3vJ3zlP5Nhlp1u7h7IYSuyRN-2xJuxyolMhbLqD8W0k_RkB9gXctidV5imIzDKqSw-Kc5dtAntfLWymwoPGnTM50rnI-pS-mPxoDFe32TQZ2coRBUslnohZtfPoKeO_m6uBsB07ROTJJ0mA"

token = (os.getenv("VK_GROUP_TOKEN")
         or os.getenv("VK_TOKEN")
         or os.getenv("BOT_TOKEN")
         or _FALLBACK_VK_GROUP_TOKEN).strip()

VK_GROUP_TOKEN = token

VK_APP_URL = os.getenv("VK_APP_URL", "https://vk.com/app54972547").strip()

_API = "https://api.vk.com/method/"


def _vk_call(method: str, params: dict, timeout: float = 20.0) -> dict:
    """Выполняет вызов VK API; возвращает dict (response) либо {} при ошибке."""
    params = dict(params)
    params["access_token"] = token
    params["v"] = "5.199"
    try:
        with httpx.Client(timeout=timeout) as c:
            r = c.post(_API + method, data=params)
            j = r.json()
        if "error" in j:
            logger.error("VK API %s error: %s", method, j["error"])
            return {}
        return j.get("response", {})
    except Exception as exc:
        logger.error("VK API %s exception: %s", method, exc)
        return {}


def _get_long_poll_server() -> dict:
    """Получает Long Poll сервер группы (key, server, ts)."""
    group_id = _resolve_group_id()
    if not group_id:
        logger.error("groups.getLongPollServer: group_id не определён "
                     "(задайте VK_GROUP_ID или получите его через groups.getById)")
        return {}
    return _vk_call("groups.getLongPollServer", {"group_id": group_id})


def _verify_app_binding(group_id: str):
    """Проверяет, привязано ли VK-приложение (app_id) к сообществу group_id.

    VK API не позволяет программно «привязать» мини-приложение к группе — это
    делается вручную в настройках сообщества (Разделы → Приложения / Мини-приложения)
    либо через конфигурацию приложения у разработчика. Поэтому здесь мы логируем
    фактический статус: определяем группу, пробуем получить её профиль (группа доступна
    по токену) и фиксируем в логе ожидаемую связку app_id ↔ group_id."""
    app_id = os.getenv("VK_APP_ID", "54972547")
    try:
        resp = _vk_call("groups.getById", {"group_id": group_id, "v": "5.199"})
        items = (resp or {}).get("items") or []
        if items:
            g = items[0]
            gid = g.get("id") or group_id
            screen = g.get("screen_name") or ""
            # VK API не возвращает мини-приложения сообщества в groups.getById.
            # Проверяем доступность группы по токену и логируем ожидаемую связку.
            logger.info("[VK_BIND] Группа найдена: id=%s, screen=%s. "
                        "Мини-приложение VK App %s должно быть привязано в настройках "
                        "сообщества (Разделы → Мини-приложения). Программная привязка "
                        "через VK API недоступна — подтвердите вручную в админ-панели ВК.",
                        gid, screen, app_id)
            print(f"[VK_BIND] group_id={gid} screen=@{screen} app_id={app_id} "
                  f"— привязка настраивается в настройках сообщества ВКонтакте", flush=True)
            return True
        logger.warning("[VK_BIND] Группа %s не найдена по токену", group_id)
        return False
    except Exception as exc:
        logger.error("[VK_BIND] Ошибка проверки группы %s: %s", group_id, exc)
        return False


def _resolve_group_id() -> str:
    """Определяет id группы: из VK_GROUP_ID либо через groups.getById."""
    env_id = os.getenv("VK_GROUP_ID") or "244315916"
    if env_id.strip():
        return env_id.strip()
    return _get_group_id()


def _get_group_id() -> str:
    resp = _vk_call("groups.getById", {"fields": "screen_name"})
    if resp:
        items = resp.get("items") or []
        if items:
            return str(items[0].get("id") or "")
    return ""


def _send_message(user_id: int, text: str, keyboard=None, inline=None) -> bool:
    """Отправляет сообщение пользователю с (опционально) клавиатурой и/или
    inline-клавиатурой. Возвращает True при успехе, False при ошибке."""
    try:
        params = {"user_id": user_id, "message": text, "random_id": int(time.time() * 1000)}
        if keyboard:
            params["keyboard"] = json.dumps(keyboard if isinstance(keyboard, dict) else
                                            {"one_time": False, "buttons": keyboard},
                                            ensure_ascii=False)
        if inline:
            params["keyboard"] = json.dumps(inline if isinstance(inline, dict) else
                                            {"inline": True, "buttons": inline},
                                            ensure_ascii=False)
        resp = _vk_call("messages.send", params)
        ok = bool(resp)
        status = "OK" if ok else "VK_ERROR"
        # Подробное логирование каждого отправленного сообщения для логов Bothost.
        logger.info("messages.send -> user %s | %s | %.200s", user_id, status,
                    " ".join(text.split()))
        print(f"[VK_BOT] messages.send -> user {user_id} | {status} | "
              f"{' '.join(text.split())[:200]}", flush=True)
        return ok
    except Exception as exc:
        logger.error("messages.send failed for user %s: %s", user_id, exc)
        print(f"[VK_BOT] messages.send error for {user_id}: {exc}", flush=True)
        logger.exception("messages.send for user %s", user_id)
        return False


def _app_button(label: str, hash_: str = "") -> dict:
    """Кнопка типа open_link: открывает мини-приложение по ссылке (deep-link).

    ВКонтакте для кнопок open_link принимает только поля type, link и label
    (поле color не передаётся).
    """
    link = "https://vk.com/app54972547"
    if hash_:
        link += "#" + hash_
    return {
        "action": {
            "type": "open_link",
            "link": link,
            "label": label,
        }
    }


def _inline_open_keyboard() -> dict:
    """Inline-кнопка открытия мини-приложения ИИ-фотостудии (открывает стартовый экран)."""
    return {
        "inline": True,
        "buttons": [[_app_button("🚀 Запустить фотостудию")]],
    }


def _main_button(label: str, color: str) -> dict:
    """Стандартная текстовая кнопка основной клавиатуры.

    Текстовые кнопки с цветами ВКонтакте отображаются всегда и на всех
    устройствах (телефоны и ПК) без ограничений.
    """
    return {"action": {"type": "text", "label": label, "color": color}}


def _build_keyboard() -> dict:
    """Основная клавиатура сообщества: гарантированно видимые текстовые кнопки.

    Используются только стандартные текстовые кнопки с цветами (primary /
    positive / secondary), которые ВКонтакте отображает всегда и везде.
    Ряд 1 — открыть фотостудию; ряд 2 — тренды TikTok; ряд 3 — тарифы и баланс;
    ряд 4 — оживить фото и помощь.
    """
    kb = {}
    try:
        kb = {
            "one_time": False,
            "inline": False,
            "buttons": [
                [_main_button("🎨 Открыть фотостудию", "primary")],
                [_main_button("🔥 Тренды TikTok", "primary")],
                [_main_button("💎 Тарифы и оплата", "positive"),
                 _main_button("💰 Мой баланс", "secondary")],
                [_main_button("🎬 Оживить фото", "secondary"),
                 _main_button("❓ Помощь", "secondary")],
            ],
        }
    except Exception:
        pass
    return kb


def _trends_keyboard() -> dict:
    """Клавиатура выбора тренда: открывает мини-приложение по хэшу категории.

    Ряд 1 — танцы; ряд 2 — пары; ряд 3 — 3D/арт и ASMR; ряд 4 — анимация фото;
    ряд 5 — назад в меню.
    """
    return {
        "one_time": False,
        "inline": False,
        "buttons": [
            [_main_button("💃 Танцы и экшен", "primary")],
            [_main_button("🤗 Объятия и пары", "primary")],
            [_main_button("🧸 3D Pixar и Аниме", "secondary"),
             _main_button("✨ ASMR и эффекты", "secondary")],
            [_main_button("🎬 Оживить фото 9:16", "secondary")],
            [_main_button("🔙 Назад в меню", "secondary")],
        ],
    }


_TREND_MENU_LINKS = {
    "💃 Танцы и экшен": "trends_dance",
    "🤗 Объятия и пары": "pair",
    "🧸 3D Pixar и Аниме": "trends_art",
    "✨ ASMR и эффекты": "trends_asmr",
    "🎬 Оживить фото 9:16": "animate",
}


def _short_keyboard() -> dict:
    """Компактная клавиатура для сообщений про недостаток ✦/завершение генерации."""
    return {
        "one_time": False,
        "buttons": [
            [_app_button("💎 Тарифы и баланс", "tariffs"),
             {"action": {"type": "text", "label": "💰 Мой баланс", "color": "secondary",
                         "payload": json.dumps({"cmd": "balance"})}}],
        ],
    }


def _paywall_keyboard() -> dict:
    """Клавиатура Paywall: прямые кнопки перехода на оплату пакетов через ЮKassa.

    Открывает мини-приложение на экране тарифов по хэшу #tariffs.
    """
    return {
        "one_time": False,
        "inline": False,
        "buttons": [
            [_app_button("💎 6 генераций — 590 ₽", "tariffs")],
            [_app_button("🎬 21 генерация (Видео) — 690 ₽", "tariffs")],
            [_app_button("🔥 30 генераций (Хит) — 1290 ₽", "tariffs")],
            [{"action": {"type": "text", "label": "💰 Проверить баланс", "color": "secondary",
                         "payload": json.dumps({"cmd": "balance"})}}],
        ],
    }


_PAYWALL_TEXT = ("✨ Бесплатные генерации закончились!\n\n"
                 "Чтобы продолжить создавать 8K-фотосессии и живые видео 9:16, "
                 "пополните баланс удобным пакетом через ЮKassa 👇")


def _send_paywall(user_id: int) -> None:
    """Отправляет сообщение Paywall: бесплатные генерации закончились + кнопки оплаты."""
    _send_message(user_id, _PAYWALL_TEXT, keyboard=_paywall_keyboard())


def _parse_payload(obj) -> str:
    try:
        p = (obj.get("payload") or "")
        if p:
            return (json.loads(p) or {}).get("cmd", "")
    except Exception:
        pass
    return ""


def _extract_message(event) -> dict:
    """Универсально извлекает тело сообщения из события message_new.

    Новые версии Bots Long Poll (API 5.103+): event = {"type": "message_new",
    "object": {"message": {..., "from_id": ..., "peer_id": ..., "text": ...}}}.
    Старые версии: текст и from_id лежат прямо в object.
    Возвращает dict с полями сообщения либо пустой dict, если распознать не удалось.
    """
    obj = event.get("object") or {}
    if not isinstance(obj, dict):
        return {}
    # Новый формат: текст/отправитель внутри object["message"].
    msg = obj.get("message") or obj.get("message_new") or obj
    if not isinstance(msg, dict):
        msg = obj
    return msg


def _handle_message(event):
    """Обрабатывает одно входящее сообщение чата сообщества."""
    message = _extract_message(event)
    user_id = int(message.get("from_id") or 0)
    # from_id у входящих личных сообщений — положительный (id пользователя).
    # Отрицательные from_id — это сообщения от имени сообщества (сами себе) — их
    # не обрабатываем, чтобы не зацикливаться. В личной переписке сообщений
    # «от сообщества» не бывает, поэтому почти всегда работаем с положительным id.
    if not user_id:
        # Не удалось определить автора — логируем сырое событие и не отвечаем.
        logger.warning("message_new без from_id: %s", json.dumps(event, ensure_ascii=False)[:500])
        print(f"[VK_BOT] message_new без from_id: "
              f"{json.dumps(event, ensure_ascii=False)[:500]}", flush=True)
        return
    # Сообщение, отправленное группой само себе (from_id < 0) — игнорируем,
    # чтобы бот не отвечал на собственные сообщения.
    if user_id < 0:
        return
    user_id = abs(int(user_id))
    text = (message.get("text") or "").strip()
    peer_id = int(message.get("peer_id") or 0)
    print(f"[VK_BOT] Incoming message_from user {user_id} (peer {peer_id}): "
          f"{json.dumps(text, ensure_ascii=False)}", flush=True)
    logger.info("message_new from user %s (peer %s): %s", user_id, peer_id, text[:300])
    cmd = _parse_payload(message)
    attachments = message.get("attachments") or []
    has_photo = any(a.get("type") == "photo" for a in attachments)
    inline = _inline_open_keyboard()

    # Команда «Открыть фотостудию» → ссылка на мини-приложение и inline-кнопка.
    if cmd == "open" or (text and text.strip().lower() in ("фотостудия", "студия", "открыть фотостудию")):
        _send_message(user_id,
                      "🎨 ИИ-фотостудия «НейроФото»!\n\nОткройте приложение и создавайте "
                      "глянцевые образы из вашего селфи и живые видео 9:16.",
                      keyboard=_build_keyboard(), inline=inline)
        return

    text_low = text.strip().lower()
    # Меню трендов TikTok: подборка категорий с кнопками выбора тренда.
    if cmd == "trends" or text_low in ("тренды tiktok", "тренды", "подборка трендов"):
        _send_message(user_id,
                      "🔥 Тренды TikTok!\n\nВыберите категорию — откроется мини-приложение "
                      "с соответствующей подборкой трендов:",
                      keyboard=_trends_keyboard())
        return
    if text in _TREND_MENU_LINKS:
        # При нулевом балансе (не владелец) — показываем Paywall с оплатой.
        u = db.get_or_create_user(user_id)
        if int(u.get("gens_left") if u.get("gens_left") is not None else 0) < 1 and not db.is_admin(user_id):
            _send_paywall(user_id)
            return
        _send_message(user_id,
                      f"Открываю подборку «{text}» в студии →",
                      inline={"inline": True, "buttons": [[_app_button(text, _TREND_MENU_LINKS[text])]]})
        return
    if text_low == "назад в меню" or cmd == "menu":
        _send_message(user_id, "🎨 Главное меню «НейроФото»:", keyboard=_build_keyboard())
        return

    if cmd == "selphy" or (text and ("селфи" in text.lower() or "фото" in text.lower())):
        if not has_photo:
            _send_message(user_id, "📸 Пришлите ваше селфи или фото в этот чат — я создам журнальный образ "
                                   "(спишется 1 ✦).", keyboard=_build_keyboard())
            return
        _handle_selfie(user_id, attachments)
        return

    if cmd in ("buy", "tariffs") or (text and ("куп" in text.lower() or "тариф" in text.lower()
                                               or "цена" in text.lower())):
        _send_message(user_id,
                      "💎 Пакеты ✦:\n• 💑 Пара + старт 6 ✦ — 590 ₽\n• 🎬 Живые видео 9:16 21 ✦ — 690 ₽\n"
                      "• ✨ Стандарт 20 ✦ — 990 ₽\n• 🔥 Хит / 30 образов 30 ✦ — 1 290 ₽\n\n"
                      "Оплата через ЮKassa. Тарифы и оплата — в приложении по кнопке ниже →",
                      keyboard=_build_keyboard(), inline=inline)
        return

    if cmd == "animate" or (text and "оживить" in text.lower()):
        _send_message(user_id,
                      "🎬 Оживите фото!\n\nПревратите ваше селфи в живое видео 9:16 — "
                      "загрузите фото в студию и оживите образ.\n\n→ https://vk.com/app54972547#animate",
                      keyboard=_build_keyboard(), inline=inline)
        return

    if cmd == "balance" or (text and text.strip().lower() in ("мой баланс", "баланс")):
        _send_message(user_id, _balance_text(user_id), keyboard=_build_keyboard(), inline=inline)
        return

    if cmd == "how" or (text and text.strip().lower() in ("как это работает", "как работает")):
        _send_message(user_id,
                      "❓ Как это работает «НейроФото»:\n\n"
                      "• 📸 Загрузите своё фото в студию — выберите образ и получите себя в нём (1 ✦);\n"
                      "• 💑 Парное фото — романтичный снимок с любимым человеком;\n"
                      "• 🎬 Оживите фото — ваше селфи станет живым видео 9:16;\n"
                      "• ✨ Редактор — одежда, локация, бьюти-ретушь, HD.\n\n"
                      "Откройте студию по кнопке ниже →",
                      keyboard=_build_keyboard(), inline=inline)
        return

    if cmd == "help" or (text and "помощь" in text.lower()):
        _send_message(user_id,
                      "❓ Помощь по «НейроФото»:\n\n"
                      "• 📸 Пришлите селфи в этот чат — создам журнальный образ (1 ✦);\n"
                      "• 🎨 Откройте мини-приложение по кнопке ниже — там больше стилей и видео;\n"
                      "• 💎 Тарифы и оплата — по кнопке «Тарифы и баланс».",
                      keyboard=_build_keyboard(), inline=inline)
        return

    if text and text.strip().lower() in ("старт", "start", "меню", "привет", "здравствуй", "hi", "hello"):
        _send_message(user_id,
                      "✨ Привет! Это ИИ-фотостудия «НейроФото». Создавайте глянцевые образы из "
                      "вашего селфи и живые видео 9:16.\n\nОткройте приложение или пришлите селфи прямо сюда.",
                      keyboard=_build_keyboard(), inline=inline)
        return

    # Если пришло фото без явной команды — запускаем генерацию.
    if has_photo and not text:
        _handle_selfie(user_id, attachments)
        return

    # Гарантированный ответ на ЛЮБОЕ другое сообщение: приветствие с описанием
    # фотостудии, обычной клавиатурой и inline-кнопкой открытия мини-приложения.
    _send_message(user_id,
                  "✨ Это ИИ-фотостудия «НейроФото».\n\n"
                  "Создаю глянцевые журнальные образы из вашего селфи и живые видео 9:16 прямо в ВКонтакте.\n\n"
                  "• 📸 Пришлите селфи — создам образ (1 ✦)\n"
                  "• 💎 Баланс и тарифы — листайте кнопки ниже\n\n"
                  "Загляните в мини-приложение по кнопке — там всю студия с доп. стилями.",
                  keyboard=_build_keyboard(), inline=inline)


def _get_photo_url(attachments) -> str | None:
    """Возвращает URL наибольшего фото из вложения."""
    for a in attachments:
        if a.get("type") == "photo":
            sizes = a.get("photo", {}).get("sizes") or []
            if sizes:
                best = max(sizes, key=lambda s: s.get("width", 0) * s.get("height", 0))
                return best.get("url")
    return None


def _handle_selfie(user_id: int, attachments):
    """Генерирует образ по селфи: списание 1 ✦ → Polza → отправка фото обратно."""
    url = _get_photo_url(attachments)
    if not url:
        _send_message(user_id, "Не удалось получить фото. Попробуйте прислать его ещё раз.")
        return
    # Проверка баланса
    user = db.get_or_create_user(user_id)
    gens = int(user.get("gens_left") if user.get("gens_left") is not None else 0)
    if gens < 1 and not db.is_admin(user_id):
        _send_paywall(user_id)
        return
    # Списание 1 ✦
    new_gens = db.spend_gen(user_id)
    if new_gens <= 0 and not db.is_admin(user_id):
        _send_paywall(user_id)
        return
    _send_message(user_id, f"🎨 Получил ваше селфи! Генерю журнальный образ (~15 сек)... "
                           f"(списано 1 ✦, остаток {new_gens} ✦)", keyboard=_short_keyboard())

    async def _generate():
        """Скачивает фото и запускает генерацию идеального образа."""
        try:
            async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
                r = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
                if r.status_code != 200 or len(r.content) < 1000:
                    _refund_and_error(user_id)
                    return
                photo_bytes = r.content
            img = await polza_core.style_user_photo(
                photo_bytes, "studio glamour editorial portrait, journal cover, photorealistic")
            if img:
                _upload_and_send_photo(user_id, img)
            else:
                _refund_and_error(user_id)
        except Exception as exc:
            logger.exception("selphy generation")
            _refund_and_error(user_id)

    asyncio.create_task(_generate())


def _refund_and_error(user_id: int):
    """Возвращает 1 ✦ и сообщает об ошибке при сбое API/генерации."""
    db.refund_coin(user_id)
    _send_message(user_id, "⚠️ Произошёл сбой нейросети. Списанная 1 ✦ возвращена на ваш баланс. "
                           "Попробуйте позже.", keyboard=_short_keyboard())


def _upload_and_send_photo(user_id: int, photo_bytes: bytes):
    """Загружает сгенерированное фото в VK и отправляет пользователю."""
    try:
        server = _vk_call("photos.getMessagesUploadServer", {"peer_id": user_id})
        if not server or not server.get("upload_url"):
            _refund_and_error(user_id)
            return
        upload_url = server["upload_url"]
        with httpx.Client(timeout=60.0) as c:
            up = c.post(upload_url, files={"photo": ("result.jpg", photo_bytes, "image/jpeg")}).json()
        if not up.get("photo") or not up.get("server") or not up.get("hash"):
            _refund_and_error(user_id)
            return
        saved = _vk_call("photos.saveMessagesPhoto", {
            "photo": up["photo"], "server": up["server"], "hash": up["hash"]})
        if not saved:
            _refund_and_error(user_id)
            return
        item = saved[0]
        photo_attach = f"photo{item.get('owner_id')}_{item.get('id')}"
        # Отправляем с вложением
        _vk_call("messages.send", {"user_id": user_id, "attachment": photo_attach,
                                   "message": "✨ Ваш образ готов! Откройте фотостудию для большего.",
                                   "random_id": int(time.time() * 1000)})
        u = db.get_user_by_id(user_id) or {}
        gens = int(u.get("gens_left") if u.get("gens_left") is not None else 0)
        if gens == 0 and not db.is_admin(user_id):
            _send_paywall(user_id)
    except Exception as exc:
        logger.exception("upload photo")
        _refund_and_error(user_id)


def _balance_text(user_id: int) -> str:
    """Возвращает текст с текущим балансом ✦ пользователя из БД."""
    user = db.get_or_create_user(user_id)
    gens = int(user.get("gens_left") if user.get("gens_left") is not None else 0)
    return (f"💰 Ваш баланс: <b>{gens} ✦</b>.\n\n"
            "Пополнить ✦ можно по кнопке «Тарифы и баланс» или прямо в приложении 👇")

async def _run_long_poll():
    """Основной цикл Long Poll: получает события сообщений группы."""
    try:
        group_id = _get_group_id()
    except Exception as exc:
        logger.exception("get group_id")
        group_id = ""
    print(f"[VK_BOT] Token loaded: len={len(token)}, group_id={group_id}", flush=True)
    logger.info("Long Poll стартован для group_id=%s", group_id)
    try:
        _verify_app_binding(group_id or _resolve_group_id())
    except Exception as exc:
        logger.warning("verify app binding: %s", exc)
    ts = None
    while True:
        try:
            lp = _get_long_poll_server()
            if not lp or not lp.get("server"):
                await asyncio.sleep(10)
                continue
            server = lp["server"]
            key = lp["key"]
            if not ts:
                ts = lp["ts"]
            params = {"act": "a_check", "key": key, "ts": ts, "wait": 25}
            async with httpx.AsyncClient(timeout=35) as c:
                r = await c.post(server if server.startswith("http") else "https://" + server, data=params)
                data = r.json()
            if "failed" in data:
                if data["failed"] in (1, 2, 3):
                    ts = None
                await asyncio.sleep(1)
                continue
            ts = data.get("ts", ts)
            for update in data.get("updates", []):
                utype = update.get("type")
                if utype == "message_new":
                    # Обрабатываем в фоне, чтобы не блокировать цикл.
                    print(f"[VK_BOT] Got event message_new: "
                          f"{json.dumps(update, ensure_ascii=False)[:500]}", flush=True)
                    logger.info("Long Poll event message_new: %s",
                                json.dumps(update, ensure_ascii=False)[:500])
                    try:
                        _handle_message(update)
                    except Exception as exc:
                        logger.error("handle message exception: %s", exc)
                        logger.exception("handle message update")
                        print(f"[VK_BOT] handle message error: {exc}", flush=True)
        except asyncio.CancelledError:
            logger.info("Long Poll остановлен")
            break
        except Exception as exc:
            logger.error("Long Poll exception: %s", exc)
            print(f"[VK_BOT] Long Poll exception: {exc}", flush=True)
            logger.exception("Long Poll cycle")
            await asyncio.sleep(5)
    # Оставляем цикл живым при закрытии main.py.

async def run_forever():
    await _run_long_poll()


if __name__ == "__main__":
    if not token:
        raise SystemExit("VK_GROUP_TOKEN / BOT_TOKEN / VK_TOKEN не задан")
    db.init_db()
    asyncio.run(run_forever())