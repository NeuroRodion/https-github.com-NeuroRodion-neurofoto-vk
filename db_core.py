# -*- coding: utf-8 -*-
"""База данных «НейроФото: ИИ фотостудия» (VK Mini App).

SQLite-хранилище: пользователи (vk_<vk_user_id>), баланс генераций ✦, платежи
ЮKassa, отзывы, промокоды, история генераций. Авторизация — через VK Bridge
(подпись VK_APP_SECRET), идентификатор пользователя — vk_<vk_user_id>.
"""
import hashlib
import hmac
import logging
import os
import re
import sqlite3
import time
import urllib.parse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

logger = logging.getLogger("neuralphoto.db")

MIASS_TZ = timezone(timedelta(hours=5))  # UTC+5

_DB_DEFAULT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vk_bot.db")
DB_PATH = os.getenv("VK_DB_PATH", "").strip() or _DB_DEFAULT

TRIAL_DAYS = 1

PACK_PLAN = {
    "pack_10": {"price": 590, "coins": 6, "label": "💑 Пара + старт (6 ✦)"},
    "pack_30": {"price": 1290, "coins": 30, "label": "🔥 Хит / 30 образов (30 ✦)"},
    "pack_75": {"price": 690, "coins": 21, "label": "🎬 Живые видео 9:16 (21 ✦)"},
    "pack_200": {"price": 990, "coins": 20, "label": "✨ Стандарт (20 ✦)"},
}
_PACK_ID_ALIAS = {str(v["coins"]): k for k, v in PACK_PLAN.items()}


def _norm_pack_id(item) -> str:
    """Приводит ID пакета к каноническому виду pack_XX: pack_10 / 10 / 590 → pack_10."""
    s = str(item or "").strip().lower()
    if s in PACK_PLAN:
        return s
    if s in _PACK_ID_ALIAS:
        return _PACK_ID_ALIAS[s]
    digits = re.sub(r"\D", "", s)
    if digits and digits in _PACK_ID_ALIAS:
        return _PACK_ID_ALIAS[digits]
    return s


ITEM_DAYS = {"3d": 3, "7d": 7, "30d": 30, "90d": 90,
             "pack_10": 6, "pack_30": 30, "pack_75": 21, "pack_200": 20}

TARIFF_END_MSG = "⚠️ Ваш тариф закончился, оплатите пакет генераций, чтобы продолжить!"

VK_APP_ID = os.getenv("VK_APP_ID", "54972547").strip()
VK_APP_SECRET = os.getenv("VK_APP_SECRET", "mwYynuJmjRMhlmFafLKN").strip()

# Зарезервированные ID владельца/админов (vk_user_id из VK).
ADMIN_IDS = [s.strip() for s in os.getenv("ADMIN_IDS", "498325143").split(",") if s.strip()]

_ACTIVE_GEN_USERS: set = set()


@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with db() as conn:
        c = conn.cursor()
        c.execute("CREATE TABLE IF NOT EXISTS users ("
                  "user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT, "
                  "plan TEXT DEFAULT 'trial', plan_until TEXT, trial_until TEXT, "
                  "trial_warned INTEGER DEFAULT 0, trial_warned_24h INTEGER DEFAULT 0, "
                  "trial_expired_notified INTEGER DEFAULT 0, gender TEXT DEFAULT '', "
                  "is_banned INTEGER DEFAULT 0, ref_by INTEGER, ref_count INTEGER DEFAULT 0, "
                  "created_at TEXT, last_active_at TEXT, ui_state TEXT, "
                  "gens_left INTEGER)")
        c.execute("CREATE TABLE IF NOT EXISTS bot_settings (key TEXT PRIMARY KEY, value TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS feedback (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                  "user_id INTEGER, text TEXT, created_at TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS payments (payment_id TEXT PRIMARY KEY, user_id INTEGER, "
                  "item_type TEXT, amount INTEGER, status TEXT DEFAULT 'pending', created_at TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS promocodes (code TEXT PRIMARY KEY, bonus_days INTEGER, "
                  "max_uses INTEGER DEFAULT 1, used_count INTEGER DEFAULT 0, expires_at TEXT, created_at TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS processed (key TEXT PRIMARY KEY, created_at INTEGER)")
        c.execute("CREATE TABLE IF NOT EXISTS user_reviews (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                  "user_id INTEGER, rating INTEGER, text TEXT, created_at TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS daily_bonus (user_id INTEGER PRIMARY KEY, last_claim TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS user_email (user_id INTEGER PRIMARY KEY, email TEXT, updated_at TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS gen_history (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                  "user_id INTEGER, kind TEXT, caption TEXT, created_at TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS style_counters ("
                  "style_id TEXT PRIMARY KEY, cnt INTEGER DEFAULT 0)")
        for k, v in {
            "price_7d": "99", "price_30d": "249", "price_90d": "599", "price_3d": "79",
            "flag_antispam": "1", "nsfw_filter_enabled": "1", "flag_maintenance": "0",
            "flag_notify_payment": "1",
        }.items():
            c.execute("INSERT OR IGNORE INTO bot_settings (key, value) VALUES (?, ?)", (k, v))
    _ensure_gens_left_col()
    _normalize_unpaid_gens_left()


def _ensure_gens_left_col():
    try:
        with db() as conn:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
            if "gens_left" not in cols:
                conn.execute("ALTER TABLE users ADD COLUMN gens_left INTEGER")
    except Exception as exc:
        logger.warning("gens_left column: %s", exc)


def _normalize_unpaid_gens_left():
    """Неоплаченным пользователям без покупок ставим gens_left = 1 (стартовый ✦)."""
    try:
        with db() as conn:
            conn.execute(
                "UPDATE users SET gens_left = 1 "
                "WHERE COALESCE(gens_left, 0) > 1 AND user_id NOT IN "
                "(SELECT DISTINCT user_id FROM payments WHERE status='succeeded')")
            conn.execute("UPDATE users SET gens_left = 1 WHERE gens_left IS NULL")
    except Exception as exc:
        logger.warning("normalize gens_left: %s", exc)


def get_setting(key: str, default: str = "") -> str:
    try:
        with db() as conn:
            row = conn.execute("SELECT value FROM bot_settings WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default
    except Exception:
        return default


def set_setting(key: str, value: str) -> None:
    try:
        with db() as conn:
            conn.execute("INSERT INTO bot_settings (key, value) VALUES (?, ?) "
                         "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(value)))
    except Exception:
        pass


# ============================== СУТОЧНЫЙ БЮДЖЕТ POLZA ==============================
def _daily_key(day: str) -> str:
    return f"polza_daily_spend_{day}"


def get_daily_spend(day: str) -> float:
    """Возвращает накопленный расход Polza.ai за дату day (YYYY-MM-DD) в рублях."""
    try:
        with db() as conn:
            row = conn.execute("SELECT value FROM bot_settings WHERE key = ?",
                               (_daily_key(day),)).fetchone()
        if row and row["value"]:
            try:
                return float(row["value"])
            except (TypeError, ValueError):
                return 0.0
        return 0.0
    except Exception:
        return 0.0


def record_daily_spend(day: str, cost_rub: float) -> float:
    """Прибавляет cost_rub к расходу за дату day. Возвращает новый итог за день."""
    try:
        cost_rub = float(cost_rub or 0.0)
    except (TypeError, ValueError):
        cost_rub = 0.0
    if cost_rub <= 0:
        return get_daily_spend(day)
    try:
        with db() as conn:
            conn.execute(
                "INSERT INTO bot_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = CAST(value AS REAL) + ?",
                (_daily_key(day), str(cost_rub), cost_rub))
        return get_daily_spend(day)
    except Exception:
        return get_daily_spend(day)


def is_admin(user_id) -> bool:
    candidate = str(user_id).strip()
    return candidate in ADMIN_IDS


def get_user_by_id(user_id: int):
    try:
        with db() as conn:
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        return dict(row) if row else None
    except Exception:
        return None


def get_or_create_user(vk_user_id: int, username: str = "", first_name: str = "") -> dict:
    """Создаёт/возвращает пользователя с идентификатором vk_<vk_user_id>.

    Новому пользователю выдаётся стартовый баланс 1 ✦.
    """
    user_id = int(vk_user_id or 0)
    now = datetime.now()
    now_iso = now.isoformat()
    with db() as conn:
        row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        is_new = False
        if not row:
            is_new = True
            trial_until = (now + timedelta(days=TRIAL_DAYS)).isoformat()
            conn.execute(
                "INSERT INTO users (user_id, username, first_name, plan, trial_until, created_at, last_active_at, gens_left) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
                (user_id, username, first_name, "trial", trial_until, now_iso, now_iso))
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        user = dict(row)
        conn.execute("UPDATE users SET last_active_at=?, username=?, first_name=? WHERE user_id=?",
                     (now_iso, username or user.get("username"), first_name or user.get("first_name"), user_id))
        user.update(last_active_at=now_iso, username=username or user.get("username"),
                    first_name=first_name or user.get("first_name"))
        user["_is_new_user"] = is_new
    return user


def spend_gen(user_id: int) -> int:
    """Атомарно списывает 1 генерацию (✦). Для админов не списывает. Возвращает новый остаток."""
    if is_admin(user_id):
        try:
            u = get_user_by_id(user_id)
            return int(u.get("gens_left") if u.get("gens_left") is not None else 0)
        except Exception:
            return -1
    try:
        with db() as conn:
            cur = conn.execute(
                "UPDATE users SET gens_left = gens_left - 1 "
                "WHERE user_id = ? AND COALESCE(gens_left, 0) > 0", (user_id,))
            if cur.rowcount == 0:
                return 0
            row = conn.execute("SELECT gens_left FROM users WHERE user_id=?", (user_id,)).fetchone()
            return int(row["gens_left"]) if row and row["gens_left"] is not None else 0
    except Exception as exc:
        logger.warning("spend_gen: %s", exc)
        return 0


def spend_cnt(user_id: int, n: int = 1) -> int:
    """Атомарно списывает n генераций (✦). Для админов не списывает."""
    n = max(1, int(n or 1))
    if is_admin(user_id):
        try:
            u = get_user_by_id(user_id)
            return int(u.get("gens_left") if u.get("gens_left") is not None else 0)
        except Exception:
            return -1
    try:
        with db() as conn:
            cur = conn.execute(
                "UPDATE users SET gens_left = gens_left - ? "
                "WHERE user_id = ? AND COALESCE(gens_left, 0) >= ?", (n, user_id, n))
            if cur.rowcount == 0:
                return 0
            row = conn.execute("SELECT gens_left FROM users WHERE user_id=?", (user_id,)).fetchone()
            return int(row["gens_left"]) if row and row["gens_left"] is not None else 0
    except Exception as exc:
        logger.warning("spend_cnt: %s", exc)
        return 0


def refund_coin(user_id: int) -> None:
    """Возвращает 1 списанный ✦ при сбое."""
    try:
        if is_admin(user_id):
            return
        with db() as conn:
            conn.execute("UPDATE users SET gens_left = COALESCE(gens_left,0) + 1 WHERE user_id = ?", (user_id,))
    except Exception as exc:
        logger.warning("refund_coin: %s", exc)


def refund_cnt(user_id: int, n: int = 1) -> None:
    """Возвращает n списанных ✦ при сбое."""
    n = max(1, int(n or 1))
    try:
        if is_admin(user_id):
            return
        with db() as conn:
            conn.execute("UPDATE users SET gens_left = COALESCE(gens_left,0) + ? WHERE user_id = ?", (n, user_id))
    except Exception as exc:
        logger.warning("refund_cnt: %s", exc)


def _gen_lock(user_id: int) -> bool:
    if is_admin(user_id):
        return True
    if user_id in _ACTIVE_GEN_USERS:
        return False
    _ACTIVE_GEN_USERS.add(user_id)
    return True


def _gen_unlock(user_id: int) -> None:
    _ACTIVE_GEN_USERS.discard(user_id)


def add_user_review(user_id: int, rating: int, text: str) -> None:
    with db() as conn:
        conn.execute("INSERT INTO user_reviews (user_id, rating, text, created_at) VALUES (?, ?, ?, ?)",
                     (user_id, int(rating), (text or ""), datetime.now().isoformat()))


def get_latest_reviews(limit: int = 10) -> list:
    try:
        with db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT r.*, u.username, u.first_name FROM user_reviews r "
                "LEFT JOIN users u ON u.user_id = r.user_id ORDER BY r.id DESC LIMIT ?", (limit,)).fetchall()]
    except Exception:
        return []


def get_avg_rating() -> float:
    try:
        with db() as conn:
            row = conn.execute("SELECT AVG(rating) AS m, COUNT(*) AS c FROM user_reviews WHERE rating>0").fetchone()
        return float(row["m"]) if row and row["c"] else 0.0
    except Exception:
        return 0.0


def claim_daily_bonus(user_id: int) -> dict:
    now = datetime.now(MIASS_TZ)
    with db() as conn:
        row = conn.execute("SELECT last_claim FROM daily_bonus WHERE user_id=?", (user_id,)).fetchone()
        if row and row["last_claim"]:
            try:
                prev = datetime.fromisoformat(row["last_claim"]).astimezone(MIASS_TZ)
                if now - prev < timedelta(hours=24):
                    left = timedelta(hours=24) - (now - prev)
                    minutes = int(left.total_seconds() // 60)
                    return {"ok": False, "hint": f"Бонус ещё не доступен. Вернись через {minutes // 60} ч {minutes % 60} мин."}
            except Exception:
                pass
        conn.execute("INSERT OR REPLACE INTO daily_bonus (user_id, last_claim) VALUES (?, ?)",
                     (user_id, now.isoformat()))
    u = get_user_by_id(user_id) or {}
    base = datetime.now()
    try:
        src = u.get("plan_until") or u.get("trial_until") or ""
        if src:
            base = datetime.fromisoformat(src)
    except Exception:
        pass
    new_until = (base + timedelta(hours=3)).isoformat()
    with db() as conn:
        conn.execute("UPDATE users SET plan='trial', trial_until=?, trial_warned_24h=0 WHERE user_id=?",
                     (new_until, user_id))
    return {"ok": True, "hint": "🎁 +3 часа бонуса начислены!"}


def save_user_email(user_id: int, email: str) -> None:
    with db() as conn:
        conn.execute("INSERT OR REPLACE INTO user_email (user_id, email, updated_at) VALUES (?, ?, ?)",
                     (user_id, (email or "").strip(), datetime.now().isoformat()))


def get_user_email(user_id: int) -> str:
    try:
        with db() as conn:
            row = conn.execute("SELECT email FROM user_email WHERE user_id=?", (user_id,)).fetchone()
        return str(row["email"]) if row else ""
    except Exception:
        return ""


def get_user_history(user_id: int, limit: int = 12) -> list:
    try:
        with db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM gen_history WHERE user_id=? ORDER BY id DESC LIMIT ?", (user_id, limit)).fetchall()]
    except Exception:
        return []


def apply_promocode(user_id: int, code: str) -> str:
    code = (code or "").strip().upper()
    if not code:
        return "Введите промокод"
    with db() as conn:
        row = conn.execute("SELECT * FROM promocodes WHERE code = ?", (code,)).fetchone()
        if not row:
            return "Промокод не найден"
        if row["expires_at"]:
            try:
                if datetime.fromisoformat(row["expires_at"]) < datetime.now():
                    return "Срок действия промокода истёк"
            except Exception:
                pass
        if int(row["max_uses"] or 0) > 0 and int(row["used_count"] or 0) >= int(row["max_uses"]):
            return "Промокод уже использован"
        conn.execute("UPDATE promocodes SET used_count = used_count + 1 WHERE code = ?", (code,))
        conn.execute("INSERT OR IGNORE INTO processed (key, created_at) VALUES (?, ?)",
                     (f"promo:{user_id}:{code}", int(time.time())))
    bonus = int(row["bonus_days"] or 0)
    if bonus > 0:
        with db() as conn:
            conn.execute("UPDATE users SET plan='trial', trial_until=? WHERE user_id=?",
                         ((datetime.now() + timedelta(days=bonus)).isoformat(), user_id))
    return "Секретный промокод активирован"


def grant_subscription(user_id: int, days: int) -> str:
    until = (datetime.now() + timedelta(days=days)).isoformat()
    with db() as conn:
        conn.execute("UPDATE users SET plan = 'trial', trial_until = ?, trial_warned=0, "
                     "trial_warned_24h=0, trial_expired_notified=0 WHERE user_id = ?", (until, user_id))
    return until


def add_to_balance(user_id: int, coins: int) -> None:
    coins = int(coins or 0)
    if coins <= 0:
        return
    with db() as conn:
        conn.execute("UPDATE users SET gens_left = COALESCE(gens_left,0) + ? WHERE user_id = ?", (coins, user_id))


def apply_succeeded_payment(payment_id: str, user_id: int, item_type: str, amount: int) -> bool:
    """Идемпотентно начисляет оплату (пакет ✦). Возвращает True, если начислено впервые."""
    try:
        item_type = str(item_type or "").strip()
        coins = 0
        if item_type.startswith("pack_"):
            coins = PACK_PLAN.get(item_type, {}).get("coins", 0)
        with db() as conn:
            cur = conn.execute(
                "UPDATE payments SET status='succeeded' WHERE payment_id=? AND status != 'succeeded'",
                (payment_id,))
            if cur.rowcount == 0:
                return False
            if coins > 0:
                conn.execute("UPDATE users SET gens_left = COALESCE(gens_left,0) + ? WHERE user_id=?",
                             (coins, user_id))
            elif item_type in ITEM_DAYS:
                grant_subscription(user_id, ITEM_DAYS[item_type])
        return True
    except Exception as exc:
        logger.error("Применить оплату %s: %s", payment_id, exc)
        return False


# ============================== VK ЗАПРОС (проверка подписи запуска) ==============================
def verify_vk_launch_data(launch_params: str) -> dict:
    """Проверяет подпись параметров запуска VK Mini App и возвращает данные пользователя.

    Строка параметров имеет вид: vk_app_id=...&vk_user_id=...&sign=... (или encoded).
    Подпись sign — HMAC-SHA512(secret, unordered '='-joined query to secret).
    Возвращает dict с vk_user_id и прочими полями либо {} при невалидной подписи.
    Если VK_APP_SECRET не задан — возвращает только vk_user_id из параметров (режим разработки).
    """
    if not launch_params:
        return {}
    try:
        raw = launch_params.strip()
        if raw.startswith("?"):
            raw = raw[1:]
        params = {}
        for pair in raw.split("&"):
            if "=" not in pair:
                continue
            k, v = pair.split("=", 1)
            params[k] = urllib.parse.unquote_plus(v)
        if not params.get("vk_user_id"):
            return {}
        user_id_raw = str(params.get("vk_user_id") or "")
        if not user_id_raw.isdigit():
            return {}
        user_id = int(user_id_raw)
        if VK_APP_SECRET:
            sign = params.get("sign", "")
            if not sign:
                return {}
            query = "=".join(sorted(f"{k}={v}" for k, v in params.items() if k != "sign"))
            secret_key = hmac.new(VK_APP_SECRET.encode(), b"", hashlib.sha256).digest()
            expected = hmac.new(secret_key, query.encode(), hashlib.sha512).hexdigest()
            if not hmac.compare_digest(str(sign).strip(), expected):
                return {}
        info = {"vk_user_id": user_id}
        for k in ("vk_app_id", "vk_is_app_user", "vK_are_notifications_enabled",
                  "vk_language", "vk_ref", "vk_access_token_settings", "sign"):
            if k in params:
                info[k] = params[k]
        return info
    except Exception as exc:
        logger.warning("verify_vk_launch_data error: %s", exc)
        return {}


def _norm_vk_user(vk_user_id) -> int:
    """Возвращает числовой vk_user_id из строки vk_<id> или из числа."""
    s = str(vk_user_id or "").strip()
    if s.startswith("vk_"):
        s = s[3:]
    m = re.sub(r"\D", "", s)
    return int(m) if m else 0


def format_vk_id(user_id) -> str:
    """Форматирует внутренний идентификатор как vk_<user_id>."""
    return f"vk_{int(user_id or 0)}"


# ============================== СТИЛИ / СКАУНТЕРЫ ==============================
def get_style_counters() -> dict:
    try:
        with db() as conn:
            rows = conn.execute("SELECT style_id, cnt FROM style_counters").fetchall()
        return {str(r["style_id"]): int(r["cnt"] or 0) for r in rows}
    except Exception:
        return {}


def bump_style_counter(style_id: str) -> None:
    if not style_id:
        return
    try:
        with db() as conn:
            conn.execute(
                "INSERT INTO style_counters (style_id, cnt) VALUES (?, 1) "
                "ON CONFLICT(style_id) DO UPDATE SET cnt = cnt + 1", (str(style_id),))
    except Exception:
        pass