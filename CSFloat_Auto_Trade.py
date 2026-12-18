import asyncio
import html
import json
import logging
import os
import random
import re
import sys
import time
import aiohttp
from pathlib import Path
from types import SimpleNamespace
from datetime import datetime, timedelta
from logging.handlers import TimedRotatingFileHandler
from urllib.parse import urlparse, parse_qs

from aiosteampy import SteamClient, AppContext
from aiosteampy.utils import get_jsonable_cookies
from aiosteampy.helpers import restore_from_cookies
from aiosteampy.mixins.guard import SteamGuardMixin
from aiosteampy.mixins.web_api import SteamWebApiMixin
from aiosteampy.models import ItemDescription, EconItem, BaseTradeOfferItem
from aiosteampy.constants import (
    Currency,
    MarketHistoryEventType,
    STEAM_URL,
    TradeOfferStatus,
    TRADABLE_AFTER_DATE_FORMAT,
)
from aiosteampy.exceptions import SessionExpired


class SteamRateLimited(RuntimeError):
    """Steam ограничил запросы (HTTP 429) или действует пауза после лимита."""


# =============================================================================
# ЛОГИРОВАНИЕ И ХЕЛПЕРЫ
# =============================================================================

LOG_DIR = Path("logs")                             # папка для лог-файлов
LOG_FILE = LOG_DIR / "csfloat_auto_trade.log"      # основной файл логов
LOG_RETENTION_DAYS = 45

_LOG_TIMESTAMP_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")


def _parse_log_line_time(line: str):
    match = _LOG_TIMESTAMP_RE.match(line)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _prune_current_log(cutoff: datetime):
    if not LOG_FILE.is_file():
        return
    try:
        with LOG_FILE.open("r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError:
        return

    kept = []
    keep = True
    for line in lines:
        line_time = _parse_log_line_time(line)
        if line_time is not None:
            keep = line_time >= cutoff
        if keep:
            kept.append(line)

    if len(kept) == len(lines):
        return

    tmp_path = LOG_FILE.with_name(LOG_FILE.name + ".prune.tmp")
    try:
        with tmp_path.open("w", encoding="utf-8") as f:
            f.writelines(kept)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, LOG_FILE)
    except OSError as e:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        print(f"Failed to prune log file: {e}", file=sys.stderr)


def _prune_rotated_logs(cutoff: datetime):
    if not LOG_FILE.parent.exists():
        return
    cutoff_date = cutoff.date()
    for path in LOG_FILE.parent.glob(LOG_FILE.name + ".*"):
        if not path.is_file():
            continue
        suffix = path.name[len(LOG_FILE.name) + 1:]
        try:
            file_date = datetime.strptime(suffix, "%Y-%m-%d").date()
            remove = file_date < cutoff_date
        except ValueError:
            try:
                remove = datetime.fromtimestamp(path.stat().st_mtime) < cutoff
            except OSError:
                continue
        if remove:
            try:
                path.unlink()
            except OSError:
                pass


def prune_old_logs():
    cutoff = datetime.now() - timedelta(days=LOG_RETENTION_DAYS)
    _prune_rotated_logs(cutoff)


def setup_logging():
    if logging.getLogger().handlers:
        return
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    cutoff = datetime.now() - timedelta(days=LOG_RETENTION_DAYS)
    _prune_current_log(cutoff)
    _prune_rotated_logs(cutoff)
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    console = logging.StreamHandler()
    console.setFormatter(formatter)
    root.addHandler(console)
    file_handler = TimedRotatingFileHandler(
        LOG_FILE, when="midnight", interval=1, backupCount=0, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)


setup_logging()
logger = logging.getLogger(__name__)


def with_jitter(seconds: float, ratio: float = 0.2) -> float:
    """Разброс вокруг базовой задержки, чтобы не долбить Steam ровным ритмом."""
    if seconds <= 0:
        return 0.0
    return seconds * random.uniform(1 - ratio, 1 + ratio)

# =============================================================================
# ПАТЧИ ДЛЯ AIOSTEAMPY (фикс парсинга дат и inspect-ссылок)
# =============================================================================

def _patched_set_d_id(self):
    try:
        if (i_action := next(filter(lambda a: "Inspect" in a.name, self.actions), None)) is not None:
            link = i_action.link
            if "%D" in link:
                object.__setattr__(self, "d_id", int(link.split("%D")[1]))
            else:
                object.__setattr__(self, "d_id", 0)
    except (IndexError, ValueError):
        object.__setattr__(self, "d_id", 0)


def _parse_tradable_after_date(date_string: str) -> datetime:
    date_string = date_string.strip().rstrip(".")
    try:
        return datetime.strptime(date_string, TRADABLE_AFTER_DATE_FORMAT)
    except ValueError:
        pass
    now = datetime.now()
    dt = datetime.strptime(f"{date_string} {now.year}", "%d %b @ %I:%M%p %Y")
    if dt < now:
        dt = dt.replace(year=now.year + 1)
    return dt


def _patched_set_tradable_after(self):
    desc = self.description
    if desc is None or not desc.market_tradable_restriction:
        return
    for sep in (
        "Tradable/Marketable After ",
        "This item is trade-protected and cannot be consumed, modified, or transferred until ",
    ):
        t_a_descr = next(
            filter(lambda d: sep in d.value, desc.owner_descriptions or ()),
            None,
        )
        if t_a_descr is not None:
            date_string = t_a_descr.value.split(sep, 1)[1]
            try:
                self.tradable_after = _parse_tradable_after_date(date_string)
            except ValueError:
                pass
            return


def apply_aiosteampy_patches():
    """Навешивает патчи на aiosteampy, но не падает, если внутренности библиотеки изменились."""
    patched = []
    if hasattr(ItemDescription, "_set_d_id"):
        ItemDescription._set_d_id = _patched_set_d_id
        patched.append("ItemDescription._set_d_id")
    else:
        logger.warning("aiosteampy patch skipped: ItemDescription._set_d_id not found (library changed?)")
    for cls in (EconItem, BaseTradeOfferItem):
        if hasattr(cls, "_set_tradable_after"):
            cls._set_tradable_after = _patched_set_tradable_after
            patched.append(f"{cls.__name__}._set_tradable_after")
        else:
            logger.warning(f"aiosteampy patch skipped: {cls.__name__}._set_tradable_after not found (library changed?)")
    logger.info(f"aiosteampy patches applied: {', '.join(patched) if patched else 'none'}")


apply_aiosteampy_patches()

# =============================================================================
# КОНФИГУРАЦИЯ И КОНСТАНТЫ
# =============================================================================

CHECK_INTERVAL_MINUTES = 30                     # интервал проверки трейдов, мин
CHECK_INTERVAL_JITTER_SEC = 60                  # случайный разброс интервала, сек
STEAM_API_MIN_INTERVAL_SEC = 3                  # минимальная пауза между запросами к Steam, сек
STEAM_RATE_LIMIT_BACKOFF_SEC = 15 * 60          # пауза после лимита Steam (429), сек
SELLER_SYNC_INTERVAL_SEC = 6 * 60 * 60          # интервал синхронизации статусов продавца, сек
SELLER_SYNC_BATCH_SIZE = 5                      # сколько pending-трейдов проверять за раз
SELLER_SYNC_TRANSIENT_RETRY_SEC = 15 * 60       # повтор проверки pending при транзиентной ошибке
SELLER_SYNC_ERROR_RETRY_SEC = 12 * 60 * 60      # повтор при постоянной (нетранзиентной) ошибке
SELLER_SYNC_LOOKBACK_DAYS = 4                   # синхронизировать только свежие pending-трейды
ASF_CONFIRM_MAX_AGE_SEC = 95 * 60               # не подтверждать офферы старше окна (CSFloat дедлайн 2ч)
CSFLOAT_OFFER_REPORT_MAX_AGE_SEC = 48 * 60 * 60 # не репортить в CSFloat офферы старше 48ч
CSFLOAT_FAILED_TRADE_STATES = {"failed", "cancelled", "canceled", "expired", "refunded"}
PROCESSED_TRADES_TTL_DAYS = 30                  # сколько хранить обработанные трейды
CSFLOAT_SELL_FEE_PERCENT = 2.0                  # комиссия CSFloat при продаже, %

# Статистика по Steam: проверка баланса и истории рынка раз в N циклов
STEAM_FINANCE_SYNC_EVERY_N_CYCLES = 7           # синхронизация финансов раз в N циклов
STEAM_MARKET_HISTORY_PAGE_SIZE = 50             # размер первой страницы истории Steam-маркета
STEAM_MARKET_HISTORY_FOLLOWUP_PAGE_SIZE = 50    # размер последующих страниц истории
STEAM_MARKET_HISTORY_INITIAL_MAX_PAGES = 30     # страниц истории при первой синхронизации
STEAM_MARKET_HISTORY_INCREMENTAL_MAX_PAGES = 5  # страниц истории при обычной синхронизации
STEAM_HISTORY_LOOKBACK_DAYS = 365               # глубина истории Steam-маркета, дней
STEAM_SALE_REPORT_WINDOW_DAYS = 14              # окно отчётов о продажах Steam, дней
STEAM_FINANCE_STATE_MAX_PROCESSED = 5000        # сколько обработанных продаж хранить
STEAM_FINANCE_STATE_MAX_EVENT_KEYS = 20000      # сколько ключей событий истории хранить
STEAM_FINANCE_CACHE_VERSION = 2                 # версия кэша финансового состояния
FINANCE_LEDGER_TTL_DAYS = 400                   # срок хранения записей ledger, дней
FINANCE_LEDGER_BACKFILL_VERSION = 3             # версия миграции/дозаполнения ledger
STEAM_FINANCE_RESYNC_VERSION = 1                # версия полного ресинка истории Steam

# Периодические отчёты
WEEKLY_REPORT_WEEKDAY = 6                       # день недели недельного отчёта (0=Пн)
MONTHLY_REPORT_DAY = 30                         # день месяца месячного отчёта
MONTHLY_REPORT_FEB_DAY = 28                     # день месячного отчёта в феврале
REPORT_HOUR = 18                                # час отправки отчётов

API_USER_INFO = "https://csfloat.com/api/v1/me"  # профиль пользователя CSFloat
API_TRADES = "https://csfloat.com/api/v1/me/trades?state=queued,pending&limit=500"  # активные трейды CSFloat
API_ACCEPT_TRADE = "https://csfloat.com/api/v1/trades/{trade_id}/accept"  # принятие трейда CSFloat
API_TRADE = "https://csfloat.com/api/v1/trades/{trade_id}"  # детали трейда CSFloat
API_STEAM_STATUS_NEW_OFFER = "https://csfloat.com/api/v1/trades/steam-status/new-offer"  # привязка Steam-оффера
API_STEAM_STATUS_OFFER = "https://csfloat.com/api/v1/trades/steam-status/offer"  # статус Steam-оффера

STEAM_OFFER_STATE_CODES = {
    "INVALID": 1,
    "ACTIVE": 2,
    "ACCEPTED": 3,
    "COUNTERED": 4,
    "EXPIRED": 5,
    "CANCELED": 6,
    "DECLINED": 7,
    "INVALID_ITEMS": 8,
    "CONFIRMATION_NEED": 9,
    "CANCELED_BY_SECONDARY_FACTOR": 10,
    "STATE_IN_ESCROW": 11,
    "TRADE_REVERSED": 12,
}
CSFLOAT_REPORTABLE_OFFER_STATUSES = ("ACTIVE", "ACCEPTED", "STATE_IN_ESCROW")

COOKIE_FILE = Path("cookies.json")                                # cookies Steam-сессии
PROCESSED_TRADES_FILE = Path("processed_trades.json")             # обработанные трейды
SELLER_PENDING_VERIFICATION_LOG_FILE = Path("seller_sent_pending_verification.json")  # ожидающие подтверждения CSFloat
BUYER_PURCHASES_LOG_FILE = Path("buyer_purchases_log.json")       # лог покупок на CSFloat
TG_CONFIG_FILE = Path("tg.json")                                  # настройки Telegram
STEAM_BACKOFF_FILE = Path("steam_rate_limit.json")                # пауза из-за лимита Steam
STEAM_AUTH_BACKOFF_FILE = Path("steam_auth_backoff.json")         # пауза после ошибок авторизации
STEAM_FINANCE_STATE_FILE = Path("steam_finance_state.json")       # финансовое состояние Steam

# User-Agent для запросов к Steam/CSFloat
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36 Edg/126.0.0.0"
)

# Настройки отправки Steam-офферов
STEAM_SEND_COOLDOWN_SEC = 15           # пауза между созданием офферов, сек
MAX_STEAM_SENDS_PER_PASS = 15          # максимум офферов за один проход
STEAM_MOBILECONF_MIN_INTERVAL_SEC = 15 # минимальный интервал между mobileconf/getlist, сек
SEND_TRADE_MAX_RETRIES = 2             # попыток отправки оффера
SEND_TRADE_RETRY_DELAY_SEC = 15        # пауза перед повтором после 500, сек
CSFLOAT_429_RETRY_DELAY_SEC = 30       # пауза после 429 CSFloat, сек

# Порог ошибок 429, после которого пропускаем оставшиеся трейды
MAX_429_ERRORS_PER_PASS = 2            # сколько 429 допустимо за один проход

# Переотправка seller-офферов, которые Steam закрыл в терминальном статусе
MAX_SELLER_RESEND_ATTEMPTS = 3         # максимум переотправок одного seller-трейда
TERMINAL_STEAM_OFFER_STATUSES = {      # статусы оффера, при которых возможна переотправка
    "DECLINED",
    "CANCELED",
    "EXPIRED",
    "INVALID",
    "INVALID_ITEMS",
    "CANCELED_BY_SECONDARY_FACTOR",
}

# Авторизация Steam: при протухшей сессии бот перелогинивается,
# а при повторных неудачах логина полностью останавливает Steam-действия.
STEAM_AUTH_BACKOFF_SEC = 60 * 60       # пауза после серии неудачных релогинов, сек
MAX_STEAM_AUTH_FAILURES = 3            # сколько неудачных релогинов терпеть

_steam_api_lock = None
_steam_last_api_call = 0.0
_steam_auth_failures = 0
try:
    _steam_backoff_until = datetime.fromisoformat(json.loads(STEAM_BACKOFF_FILE.read_text(encoding="utf-8"))["until"]).timestamp()
    _steam_backoff_until = time.monotonic() + max(0, _steam_backoff_until - time.time())
except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
    _steam_backoff_until = 0.0
try:
    _steam_auth_backoff_until = datetime.fromisoformat(json.loads(STEAM_AUTH_BACKOFF_FILE.read_text(encoding="utf-8"))["until"]).timestamp()
    _steam_auth_backoff_until = time.monotonic() + max(0, _steam_auth_backoff_until - time.time())
except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
    _steam_auth_backoff_until = 0.0


async def steam_api_call(awaitable_factory, *, client=None):
    """Serialize Steam requests, apply cooldown after HTTP 429 and re-login on session expiry."""
    global _steam_api_lock, _steam_last_api_call
    if _steam_api_lock is None:
        _steam_api_lock = asyncio.Lock()
    async with _steam_api_lock:
        for attempt in range(2):
            now = time.monotonic()
            if _steam_backoff_until > now:
                raise SteamRateLimited(f"Steam API cooldown active for {int(_steam_backoff_until - now)}s")
            if _steam_auth_backoff_until > now:
                raise RuntimeError(f"Steam auth cooldown active for {int(_steam_auth_backoff_until - now)}s")
            wait_for = STEAM_API_MIN_INTERVAL_SEC - (now - _steam_last_api_call)
            if wait_for > 0:
                await asyncio.sleep(wait_for + random.uniform(0, 1.0))
            try:
                result = await awaitable_factory()
            except Exception as exc:
                error_text = str(exc).lower()
                if getattr(exc, "status", None) == 429 or "429" in error_text or "rate limited" in error_text or "rate limit" in error_text:
                    cooldown = _set_steam_backoff(exc)
                    raise SteamRateLimited(f"Steam rate limited; cooldown {int(cooldown)}s") from exc
                if attempt == 0 and client is not None and _is_auth_error(exc):
                    if await _reauthenticate(client):
                        _steam_last_api_call = time.monotonic()
                        continue
                raise
            _steam_last_api_call = time.monotonic()
            return result


def _steam_retry_delay(exc, default):
    headers = getattr(exc, "headers", None) or {}
    try:
        value = headers.get("Retry-After")
    except AttributeError:
        value = None
    if value:
        try:
            return max(0.0, float(value))
        except (TypeError, ValueError):
            pass
    try:
        reset = headers.get("X-RateLimit-Reset")
    except AttributeError:
        reset = None
    if reset:
        try:
            return max(0.0, float(reset) - time.time())
        except (TypeError, ValueError):
            pass
    return default


def _set_steam_backoff(exc=None) -> float:
    global _steam_backoff_until
    delay = _steam_retry_delay(exc, STEAM_RATE_LIMIT_BACKOFF_SEC)
    backoff = with_jitter(delay, 0.15)
    _steam_backoff_until = max(_steam_backoff_until, time.monotonic() + backoff)
    until = datetime.fromtimestamp(time.time() + backoff).isoformat(timespec="seconds")
    _atomic_write_json(STEAM_BACKOFF_FILE, {"until": until})
    return backoff


def _set_steam_auth_backoff():
    global _steam_auth_backoff_until
    backoff = with_jitter(STEAM_AUTH_BACKOFF_SEC, 0.15)
    _steam_auth_backoff_until = max(_steam_auth_backoff_until, time.monotonic() + backoff)
    until = datetime.fromtimestamp(time.time() + backoff).isoformat(timespec="seconds")
    try:
        _atomic_write_json(STEAM_AUTH_BACKOFF_FILE, {"until": until})
    except OSError:
        pass


def _clear_steam_auth_backoff():
    global _steam_auth_backoff_until
    _steam_auth_backoff_until = 0.0
    try:
        STEAM_AUTH_BACKOFF_FILE.unlink()
    except OSError:
        pass


def _is_auth_error(exc: Exception) -> bool:
    if isinstance(exc, SessionExpired):
        return True
    if getattr(exc, "status", None) == 401:
        return True
    error_text = str(exc).lower()
    return "401" in error_text and "unauthorized" in error_text


def _is_transient_error(exc: Exception) -> bool:
    """Транзиентные ошибки (лимиты/паузы/сеть), которые не должны блокировать проверку надолго."""
    if isinstance(exc, (SteamRateLimited, asyncio.TimeoutError, aiohttp.ClientConnectionError,
                        aiohttp.ClientPayloadError, aiohttp.ServerDisconnectedError, OSError)):
        return True
    status = getattr(exc, "status", None)
    if isinstance(status, int) and (status == 429 or status >= 500):
        return True
    error_text = str(exc).lower()
    return any(token in error_text for token in (
        "cooldown", "rate limit", "429", "timeout", "timed out", "temporarily",
        "connect", "connection", "network", "dns", "unreachable", "reset",
        "refused", "no route", "ssl",
    ))


def _save_steam_cookies(client):
    try:
        _atomic_write_json(COOKIE_FILE, get_jsonable_cookies(client.session))
    except Exception as e:
        logger.warning(f"Failed to persist Steam cookies: {e}")


async def _reauthenticate(client) -> bool:
    """Re-login after a session expiry. Applies a long cooldown after repeated failures."""
    global _steam_auth_failures
    try:
        await client.login(init_session=False)
    except Exception as e:
        _steam_auth_failures += 1
        logger.warning(f"Steam re-login failed ({_steam_auth_failures}/{MAX_STEAM_AUTH_FAILURES}): {e}")
        if _steam_auth_failures >= MAX_STEAM_AUTH_FAILURES:
            _set_steam_auth_backoff()
            await send_telegram_notification(
                "⚠️ <b>Steam re-login failed</b>\n"
                "All Steam actions paused for 1 hour to avoid account restrictions.\n"
                "Check credentials / session manually.",
                parse_mode="HTML",
            )
        return False
    _steam_auth_failures = 0
    _clear_steam_auth_backoff()
    _save_steam_cookies(client)
    logger.info("Steam session re-authenticated successfully.")
    return True

# ==================== НАСТРОЙКИ ASF IPC (загружаются из asf.json) ====================

def load_asf_config():
    """Загружает параметры ASF IPC из файла asf.json."""
    config_path = Path("asf.json")
    if not config_path.is_file():
        logger.warning("asf.json не найден. ASF-подтверждение будет недоступно.")
        return None
    try:
        with config_path.open("r", encoding="utf-8") as f:
            cfg = json.load(f)
        return cfg
    except Exception as e:
        logger.warning(f"Ошибка чтения asf.json: {e}")
        return None

_asf_cfg = load_asf_config()
if _asf_cfg:
    ASF_API_URL = _asf_cfg.get("api_url", "http://localhost:1242")
    ASF_PASSWORD = _asf_cfg.get("password", "")
    ASF_BOT_NAME = _asf_cfg.get("bot_name", None)  # новое поле
else:
    ASF_API_URL = "http://localhost:1242"
    ASF_PASSWORD = ""
    ASF_BOT_NAME = None

# =============================================================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ (Telegram, JSON-хранилища)
# =============================================================================

def load_steam_config(config_path='steam.json'):
    with open(config_path, 'r', encoding='utf-8') as file:
        return json.load(file)


def load_tg_config():
    if not TG_CONFIG_FILE.is_file():
        return None
    with TG_CONFIG_FILE.open("r", encoding="utf-8") as f:
        try:
            cfg = json.load(f)
        except json.JSONDecodeError:
            return None
    if not isinstance(cfg, dict):
        return None
    token = cfg.get("bot_token") or cfg.get("api_key")
    chat_id = cfg.get("chat_id") or cfg.get("user_id")
    if not token or not chat_id:
        return None
    return {"token": str(token), "chat_id": str(chat_id)}


def _tg_escape(value) -> str:
    return html.escape(str(value), quote=False)


def _tg_field(label, value, mono: bool = False) -> str:
    value_text = _tg_escape(value)
    if mono:
        value_text = f"<code>{value_text}</code>"
    return f"<b>{_tg_escape(label)}:</b> {value_text}"


async def send_telegram_notification(text: str, parse_mode: str | None = None) -> bool:
    cfg = load_tg_config()
    if not cfg:
        return False
    url = f"https://api.telegram.org/bot{cfg['token']}/sendMessage"
    payload = {"chat_id": cfg["chat_id"], "text": text, "disable_web_page_preview": True}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    last_status = None
    last_error = None
    for attempt in range(1, 4):
        try:
            async with aiohttp.ClientSession() as tg_session:
                async with tg_session.post(url, json=payload) as resp:
                    if resp.status == 200:
                        return True
                    last_status = resp.status
                    if resp.status in (429, 500, 502, 503, 504) and attempt < 3:
                        await asyncio.sleep(with_jitter(2 * attempt))
                        continue
                    break
        except Exception as e:
            last_error = e
            if attempt < 3:
                await asyncio.sleep(with_jitter(2 * attempt))
                continue
            break
    logger.warning(
        f"Telegram notification not sent (status={last_status}, error={last_error})"
    )
    return False


def _atomic_write_json(path: Path, data, *, ensure_ascii: bool = True):
    """Атомарная запись JSON: temp-файл + os.replace, чтобы краш не повредил данные."""
    tmp_path = path.with_name(path.name + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=ensure_ascii)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)


def load_processed_trades() -> dict:
    if PROCESSED_TRADES_FILE.is_file():
        with PROCESSED_TRADES_FILE.open("r", encoding="utf-8") as f:
            try:
                data = json.load(f)
            except json.JSONDecodeError:
                return {}
        if isinstance(data, dict):
            return {str(k): v for k, v in data.items()}
        if isinstance(data, list):  # миграция со старого формата (без таймстемпов)
            now_iso = datetime.now().isoformat(timespec="seconds")
            return {str(k): now_iso for k in data}
    return {}


def save_processed_trades(processed_trades: dict):
    """Убирает из памяти/файла трейды старше PROCESSED_TRADES_TTL_DAYS."""
    cutoff = datetime.now() - timedelta(days=PROCESSED_TRADES_TTL_DAYS)
    pruned = {}
    for trade_id, ts in processed_trades.items():
        try:
            if datetime.fromisoformat(ts) >= cutoff:
                pruned[trade_id] = ts
        except (TypeError, ValueError):
            pass
    processed_trades.clear()
    processed_trades.update(pruned)
    _atomic_write_json(PROCESSED_TRADES_FILE, pruned)


def _mark_processed(processed_trades: dict, trade_id):
    processed_trades[str(trade_id)] = datetime.now().isoformat(timespec="seconds")


def load_seller_pending_verification_log():
    if SELLER_PENDING_VERIFICATION_LOG_FILE.is_file():
        with SELLER_PENDING_VERIFICATION_LOG_FILE.open("r", encoding="utf-8") as f:
            try:
                data = json.load(f)
                return data if isinstance(data, list) else []
            except json.JSONDecodeError:
                return []
    return []


def save_seller_pending_verification_log(entries: list[dict]):
    _atomic_write_json(SELLER_PENDING_VERIFICATION_LOG_FILE, entries, ensure_ascii=False)


def upsert_seller_pending_verification(entry: dict):
    entries = load_seller_pending_verification_log()
    trade_id = str(entry.get("trade_id"))
    updated = False
    for i, old in enumerate(entries):
        if str(old.get("trade_id")) == trade_id:
            entries[i] = {**old, **entry}
            updated = True
            break
    if not updated:
        entries.append(entry)
    save_seller_pending_verification_log(entries)


def remove_seller_pending_verification(trade_id):
    entries = load_seller_pending_verification_log()
    trade_id_str = str(trade_id)
    new_entries = [e for e in entries if str(e.get("trade_id")) != trade_id_str]
    if len(new_entries) != len(entries):
        save_seller_pending_verification_log(new_entries)


def load_seller_pending_by_trade_id() -> dict[str, dict]:
    return {
        str(e.get("trade_id")): e
        for e in load_seller_pending_verification_log()
        if isinstance(e, dict) and e.get("trade_id") is not None
    }


# =============================================================================
# СТАТИСТИКА STEAM: БАЛАНС, ИСТОРИЯ РЫНКА, ПРОЦЕНТЫ ВЫВОДА/ЗАВОЗА
# =============================================================================

def _parse_price_text(price_text: str):
    if not price_text:
        return None, None
    match = re.match(r"^\s*([0-9]+(?:[.,][0-9]+)?)\s*([A-Za-z]{2,})?", str(price_text))
    if not match:
        return None, None
    try:
        amount = float(match.group(1).replace(",", "."))
    except ValueError:
        return None, None
    currency = (match.group(2) or "").upper() or None
    return amount, currency


def _load_steam_finance_state() -> dict:
    if STEAM_FINANCE_STATE_FILE.is_file():
        try:
            with STEAM_FINANCE_STATE_FILE.open("r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                if not isinstance(data.get("purchases"), dict):
                    data["purchases"] = {}
                if not isinstance(data.get("reported_withdrawals"), dict):
                    data["reported_withdrawals"] = {}
                if not isinstance(data.get("processed_steam_sales"), list):
                    data["processed_steam_sales"] = []
                if not isinstance(data.get("seen_event_keys"), list):
                    data["seen_event_keys"] = []
                if not isinstance(data.get("sale_events"), dict):
                    data["sale_events"] = {}
                if not isinstance(data.get("finance_ledger"), list):
                    data["finance_ledger"] = []
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {
        "purchases": {},
        "reported_withdrawals": {},
        "processed_steam_sales": [],
        "seen_event_keys": [],
        "sale_events": {},
        "finance_ledger": [],
    }


def _save_steam_finance_state(state: dict):
    _atomic_write_json(STEAM_FINANCE_STATE_FILE, state, ensure_ascii=False)


def _migrate_steam_finance_state(state: dict):
    if state.get("cache_version") == STEAM_FINANCE_CACHE_VERSION:
        return
    old_sales = state.get("sale_events") if isinstance(state.get("sale_events"), dict) else {}
    broken_sale_keys = set()
    for key, sale in old_sales.items():
        if not isinstance(sale, dict):
            continue
        try:
            if int(sale.get("gross") or 0) == 0:
                broken_sale_keys.add(str(key))
        except (TypeError, ValueError):
            broken_sale_keys.add(str(key))
    state["processed_steam_sales"] = [
        key for key in state.get("processed_steam_sales", [])
        if str(key) not in broken_sale_keys
    ]
    state["purchases"] = {}
    state["sale_events"] = {}
    state["seen_event_keys"] = []
    state.pop("last_sync_at", None)
    state["cache_version"] = STEAM_FINANCE_CACHE_VERSION


def _parse_iso_datetime(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def _format_duration_minutes(delta):
    if delta is None:
        return None
    total_minutes = int(delta.total_seconds() // 60)
    if total_minutes < 0:
        return None
    days, rem = divmod(total_minutes, 1440)
    hours, minutes = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _listing_on_sale_text(listed_at, sold_at):
    if listed_at is None or sold_at is None:
        return None
    return _format_duration_minutes(sold_at - listed_at)


def _trade_listing_time(trade):
    if not isinstance(trade, dict):
        return None
    contract = trade.get("contract")
    if not isinstance(contract, dict):
        return None
    return _parse_iso_datetime(contract.get("created_at"))


def ensure_reporting_baseline():
    state = _load_steam_finance_state()
    if state.get("reporting_since"):
        return
    now_iso = datetime.now().isoformat(timespec="seconds")
    reported = state.setdefault("reported_withdrawals", {})
    for entry in load_seller_pending_verification_log():
        if not isinstance(entry, dict):
            continue
        trade_id = entry.get("trade_id")
        if trade_id is not None:
            reported.setdefault(str(trade_id), {
                "seeded": True,
                "reported_at": now_iso,
            })
    state["reporting_since"] = now_iso
    _save_steam_finance_state(state)


def _steam_event_key(event) -> str:
    if event.type == MarketHistoryEventType.LISTING_PURCHASED:
        new_asset_id = getattr(event.listing.item, "new_asset_id", None)
        return f"p:{new_asset_id}:{int(event.time_event.timestamp())}"
    return f"s:{event.listing.id}:{int(event.time_event.timestamp())}"


def _steam_sale_event_key(event) -> str:
    return _steam_event_key(event)


def _find_csfloat_purchase_for_sale(purchases: list[dict], item_name: str):
    for entry in purchases:
        if (
            isinstance(entry, dict)
            and entry.get("item_name") == item_name
            and not entry.get("steam_sale_reported_at")
            and not entry.get("csfloat_sale_reported_at")
        ):
            return entry
    return None


def _csfloat_purchase_is_settled(entry: dict) -> bool:
    return bool(entry.get("steam_sale_reported_at") or entry.get("csfloat_sale_reported_at"))


def _find_csfloat_purchase_for_withdrawal(asset_id, item_name=None):
    """Ищет незакрытую покупку на CSFloat по asset_id для продажи на CSFloat."""
    purchases = load_buyer_purchases_log()
    if asset_id is not None:
        target_asset = str(asset_id)
        for entry in purchases:
            if (
                isinstance(entry, dict)
                and not _csfloat_purchase_is_settled(entry)
                and entry.get("asset_id") is not None
                and str(entry.get("asset_id")) == target_asset
            ):
                return entry
    if item_name:
        for entry in purchases:
            if (
                isinstance(entry, dict)
                and not _csfloat_purchase_is_settled(entry)
                and entry.get("item_name") == item_name
            ):
                return entry
    return None


def _find_steam_purchase_for_withdrawal(state, asset_id, item_name=None, sale_time=None):
    purchases = state.get("purchases") or {}
    if asset_id is not None:
        key = str(asset_id)
        exact = purchases.get(key)
        if isinstance(exact, dict):
            return key, exact
    if not item_name:
        return None, None
    reported = state.get("reported_withdrawals") or {}
    used_keys = set()
    for entry in reported.values():
        if not isinstance(entry, dict) or entry.get("skipped"):
            continue
        if entry.get("purchase_key"):
            used_keys.add(str(entry.get("purchase_key")))
        if entry.get("asset_id") is not None:
            used_keys.add(str(entry.get("asset_id")))
    candidates = []
    for key, entry in purchases.items():
        if not isinstance(entry, dict):
            continue
        if entry.get("name") != item_name:
            continue
        if entry.get("csfloat_sale_trade_id") or str(key) in used_keys:
            continue
        purchased_at = _parse_iso_datetime(entry.get("time"))
        if sale_time is not None and purchased_at is not None and purchased_at > sale_time:
            continue
        candidates.append((purchased_at or datetime.min, str(key), entry))
    if not candidates:
        return None, None
    candidates.sort(key=lambda item: item[0])
    _, key, entry = candidates[0]
    return key, entry


def _mark_csfloat_purchase_sold(entry: dict, trade_id):
    if not isinstance(entry, dict):
        return
    entry["csfloat_sale_reported_at"] = datetime.now().isoformat(timespec="seconds")
    if trade_id is not None:
        entry["csfloat_sale_trade_id"] = str(trade_id)
    upsert_buyer_purchase(entry)


def _steam_purchase_report_lines(sale_price_text, asset_id, item_name=None, sale_time=None, trade_id=None):
    state = _load_steam_finance_state()
    purchase_key, purchase = _find_steam_purchase_for_withdrawal(
        state, asset_id, item_name=item_name, sale_time=sale_time,
    )
    matched_buyer = None
    cost_amount = None
    cost_currency = None
    cost_text = "unknown price"
    cost_label = "🛒 Steam purchase"
    profit_label = "📉 Withdrawal from Steam"

    if purchase:
        if trade_id is not None:
            purchase["csfloat_sale_trade_id"] = str(trade_id)
        cost_amount = int(purchase.get("paid") or 0) / 100
        cost_currency = (purchase.get("currency") or "USD").upper()
        cost_text = f"{cost_amount:.2f} {cost_currency}"
    else:
        matched_buyer = _find_csfloat_purchase_for_withdrawal(asset_id, item_name=item_name)
        if not matched_buyer:
            return None, state, None, None
        cost_label = "🛍️ Bought on CSFloat"
        profit_label = "📉 Profit vs CSFloat purchase"
        cost_text = matched_buyer.get("sale_price") or "unknown price"
        cost_amount, cost_currency = _parse_price_text(cost_text)
        cost_currency = (cost_currency or "").upper() or None

    lines = [_tg_field(cost_label, cost_text)]
    amount, sale_currency = _parse_price_text(sale_price_text)
    if amount is not None:
        net = amount * (1 - CSFLOAT_SELL_FEE_PERCENT / 100)
        fee_currency = sale_currency or cost_currency or "USD"
        lines.append(
            _tg_field(
                f"💰 CSFloat net after {CSFLOAT_SELL_FEE_PERCENT:g}% fee",
                f"{net:.2f} {fee_currency}",
            )
        )
        if (
            cost_amount is not None
            and cost_amount > 0
            and cost_currency
            and (sale_currency or cost_currency) == cost_currency
        ):
            percent = (net / cost_amount - 1) * 100
            lines.append(_tg_field(profit_label, f"{percent:+.1f}%"))
        else:
            lines.append(_tg_field(profit_label, "n/a (currency mismatch)"))
    return lines, state, matched_buyer, purchase_key


def _append_finance_ledger(state, entry):
    ledger = state.setdefault("finance_ledger", [])
    reference = entry.get("reference")
    entry_type = entry.get("type")
    if reference is not None:
        for existing in ledger:
            if (
                isinstance(existing, dict)
                and existing.get("type") == entry_type
                and str(existing.get("reference")) == str(reference)
            ):
                if entry.get("cost") is not None and existing.get("cost") is None:
                    existing["cost"] = entry["cost"]
                    existing["cost_currency"] = entry.get("cost_currency")
                if entry.get("source") and not existing.get("source"):
                    existing["source"] = entry["source"]
                if (
                    entry.get("item_name")
                    and existing.get("item_name") in (None, "unknown item")
                ):
                    existing["item_name"] = entry["item_name"]
                return
    ledger.append(entry)


def _record_withdrawal_ledger(state, trade_id, item_name, sale_price_text, asset_id, event_time=None,
                              cost_amount=None, cost_currency=None, cost_source=None):
    amount, sale_currency = _parse_price_text(sale_price_text)
    if amount is None:
        return

    source = (cost_source or "").lower() or None
    purchase_paid = cost_amount
    purchase_currency = (cost_currency or "").upper() or None
    if purchase_paid is None:
        purchase = state.get("purchases", {}).get(str(asset_id)) if asset_id is not None else None
        if isinstance(purchase, dict):
            try:
                purchase_paid = int(purchase.get("paid") or 0) / 100
            except (TypeError, ValueError):
                purchase_paid = None
            purchase_currency = (purchase.get("currency") or "USD").upper()
            source = source or "steam"
    source = source or "steam"

    sale_currency = (
        sale_currency
        or purchase_currency
        or (state.get("wallet_currency") or "").upper()
        or "USD"
    )
    net = amount * (1 - CSFLOAT_SELL_FEE_PERCENT / 100)
    when = event_time or datetime.now()
    entry = {
        "type": "withdrawal",
        "reference": str(trade_id),
        "time": when.isoformat(timespec="seconds"),
        "item_name": item_name,
        "amount": round(net, 4),
        "currency": sale_currency,
        "source": source,
    }
    if purchase_paid is not None and purchase_paid > 0:
        entry["cost"] = round(purchase_paid, 4)
        entry["cost_currency"] = purchase_currency
    _append_finance_ledger(state, entry)


def _record_deposit_ledger(state, reference, item_name, net_amount, net_currency,
                           cost_amount=None, cost_currency=None, event_time=None):
    if net_amount is None or net_amount <= 0:
        return
    when = event_time or datetime.now()
    entry = {
        "type": "deposit",
        "reference": str(reference),
        "time": when.isoformat(timespec="seconds"),
        "item_name": item_name,
        "amount": round(float(net_amount), 4),
        "currency": (net_currency or "").upper() or None,
    }
    if cost_amount is not None and cost_amount > 0:
        entry["cost"] = round(float(cost_amount), 4)
        entry["cost_currency"] = (cost_currency or "").upper() or None
    _append_finance_ledger(state, entry)


def _prune_finance_ledger(state, now=None):
    cutoff = (now or datetime.now()) - timedelta(days=FINANCE_LEDGER_TTL_DAYS)
    kept = []
    for entry in state.get("finance_ledger", []):
        if not isinstance(entry, dict):
            continue
        event_time = _parse_iso_datetime(entry.get("time"))
        if event_time is None or event_time >= cutoff:
            kept.append(entry)
    state["finance_ledger"] = kept


def _resync_withdrawal_purchase_matches(state, now):
    reported = state.get("reported_withdrawals") or {}
    entries = []
    for trade_id, entry in reported.items():
        if not isinstance(entry, dict) or entry.get("skipped") or entry.get("pending"):
            continue
        when = _parse_iso_datetime(entry.get("reported_at")) or now
        entries.append((when, str(trade_id), entry))
    entries.sort(key=lambda item: item[0])

    for when, trade_id, entry in entries:
        asset_id = entry.get("asset_id")
        item_name = entry.get("item_name")
        sale_price_text = entry.get("sale_price")

        purchase_key = entry.get("purchase_key")
        purchase = None
        if purchase_key is not None:
            purchase = (state.get("purchases") or {}).get(str(purchase_key))
        if not isinstance(purchase, dict):
            purchase_key, purchase = _find_steam_purchase_for_withdrawal(
                state, asset_id, item_name=item_name, sale_time=when,
            )
        if isinstance(purchase, dict):
            entry["purchase_key"] = str(purchase_key)
            purchase["csfloat_sale_trade_id"] = trade_id
            cost_amount = int(purchase.get("paid") or 0) / 100
            cost_currency = (purchase.get("currency") or "USD").upper()
            _record_withdrawal_ledger(
                state, trade_id, item_name, sale_price_text, asset_id, when,
                cost_amount=cost_amount, cost_currency=cost_currency, cost_source="steam",
            )
            continue

        matched_buyer = _find_csfloat_purchase_for_withdrawal(asset_id, item_name=item_name)
        if matched_buyer:
            cost_amount, cost_currency = _parse_price_text(matched_buyer.get("sale_price"))
            cost_currency = (cost_currency or "").upper() or None
            _record_withdrawal_ledger(
                state, trade_id, item_name, sale_price_text, asset_id, when,
                cost_amount=cost_amount, cost_currency=cost_currency, cost_source="csfloat",
            )
            _mark_csfloat_purchase_sold(matched_buyer, trade_id)
            continue

        _record_withdrawal_ledger(
            state, trade_id, item_name, sale_price_text, asset_id, when,
        )


def _backfill_finance_ledger(state):
    if (
        state.get("ledger_backfilled")
        and state.get("ledger_backfill_version", 0) >= FINANCE_LEDGER_BACKFILL_VERSION
    ):
        return
    now = datetime.now()

    _resync_withdrawal_purchase_matches(state, now)

    for entry in load_seller_pending_verification_log():
        if (
            not isinstance(entry, dict)
            or entry.get("steam_offer_status") not in ("ACCEPTED", "STATE_IN_ESCROW")
            or entry.get("csfloat_trade_failed_notified_at")
        ):
            continue
        when = (
            _parse_iso_datetime(entry.get("sent_at"))
            or _parse_iso_datetime(entry.get("last_checked_at"))
            or now
        )
        _record_withdrawal_ledger(
            state, entry.get("trade_id"), entry.get("item_name"),
            entry.get("sale_price"), entry.get("asset_id"), when,
        )

    for key, sale in (state.get("sale_events") or {}).items():
        if not isinstance(sale, dict):
            continue
        try:
            net = int(sale.get("net") or 0) / 100
        except (TypeError, ValueError):
            continue
        when = _parse_iso_datetime(sale.get("time"))
        if net <= 0 or when is None:
            continue
        _record_deposit_ledger(
            state,
            f"deposit:{key}",
            sale.get("item_name"),
            net,
            sale.get("net_currency") or "USD",
            None,
            None,
            when,
        )

    state["ledger_backfilled"] = True
    state["ledger_backfill_version"] = FINANCE_LEDGER_BACKFILL_VERSION


def ensure_finance_ledger():
    state = _load_steam_finance_state()
    _backfill_finance_ledger(state)
    _prune_finance_ledger(state)
    _save_steam_finance_state(state)


def _monthly_day(year, month):
    return MONTHLY_REPORT_FEB_DAY if month == 2 else MONTHLY_REPORT_DAY


def _scheduled_weekly_time(now):
    days_since = (now.weekday() - WEEKLY_REPORT_WEEKDAY) % 7
    candidate = (now - timedelta(days=days_since)).replace(
        hour=REPORT_HOUR, minute=0, second=0, microsecond=0
    )
    if candidate > now:
        candidate -= timedelta(days=7)
    return candidate


def _scheduled_monthly_time(now):
    candidate = now.replace(
        day=_monthly_day(now.year, now.month),
        hour=REPORT_HOUR, minute=0, second=0, microsecond=0,
    )
    if candidate > now:
        first_day = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        previous = first_day - timedelta(days=1)
        candidate = previous.replace(
            day=_monthly_day(previous.year, previous.month),
            hour=REPORT_HOUR, minute=0, second=0, microsecond=0,
        )
    return candidate


def _next_monthly_time(dt):
    if dt.month == 12:
        year, month = dt.year + 1, 1
    else:
        year, month = dt.year, dt.month + 1
    return datetime(year, month, _monthly_day(year, month), REPORT_HOUR, 0, 0)


def _aggregate_finance_period(state, start, end, currency):
    result = {
        "deposit": {"amount": 0.0, "cost": 0.0, "matched_amount": 0.0, "count": 0, "matched": 0},
        "withdrawal": {"amount": 0.0, "cost": 0.0, "matched_amount": 0.0, "count": 0, "matched": 0},
        "withdrawal_csfloat": {"amount": 0.0, "cost": 0.0, "matched_amount": 0.0, "count": 0, "matched": 0},
    }
    for entry in state.get("finance_ledger", []):
        if not isinstance(entry, dict):
            continue
        event_time = _parse_iso_datetime(entry.get("time"))
        if event_time is None or not (start <= event_time < end):
            continue
        entry_type = entry.get("type")
        if entry_type == "deposit":
            bucket_key = "deposit"
        elif entry_type == "withdrawal":
            source = (entry.get("source") or "steam").lower()
            bucket_key = "withdrawal_csfloat" if source == "csfloat" else "withdrawal"
        else:
            continue
        if (entry.get("currency") or "").upper() != currency:
            continue
        try:
            amount = float(entry.get("amount") or 0)
        except (TypeError, ValueError):
            continue
        bucket = result[bucket_key]
        bucket["count"] += 1
        bucket["amount"] += amount
        cost = entry.get("cost")
        if cost is None or (entry.get("cost_currency") or "").upper() != currency:
            continue
        try:
            cost = float(cost)
        except (TypeError, ValueError):
            continue
        if cost <= 0:
            continue
        bucket["cost"] += cost
        bucket["matched_amount"] += amount
        bucket["matched"] += 1
    for bucket in result.values():
        bucket["percent"] = (
            (bucket["matched_amount"] / bucket["cost"] - 1) * 100
            if bucket["cost"] > 0 else None
        )
    return result


def _format_period_report(title, start, end, aggregates, currency):
    currency = (currency or "USD").upper()
    header = (
        f"📊 <b>{_tg_escape(title)}</b>\n"
        f"📅 {start:%d.%m.%Y %H:%M} — {end:%d.%m.%Y %H:%M}"
    )

    def build_section(emoji, label, data):
        lines = [f"{emoji} <b>{label}</b>"]
        if data["cost"] > 0:
            lines.append(f"Bought: {data['cost']:.2f} {currency}")
        else:
            lines.append("Bought: n/a")
        lines.append(f"Sold: {data['amount']:.2f} {currency}")
        if data["cost"] > 0:
            if data["matched"] < data["count"]:
                lines.append(f"Matched sold: {data['matched_amount']:.2f} {currency}")
            profit = data["matched_amount"] - data["cost"]
            lines.append(f"Profit: {profit:+.2f} {currency}")
        if data["percent"] is not None:
            lines.append(f"Percent: {data['percent']:+.1f}%")
        else:
            lines.append("Percent: n/a")
        lines.append(f"Transactions : {data['count']}")
        if data["count"] > data["matched"]:
            lines.append(f"Unmatched : {data['count'] - data['matched']}")
        return "\n".join(lines)

    total_cost = sum(bucket["cost"] for bucket in aggregates.values())
    total_matched = sum(bucket["matched_amount"] for bucket in aggregates.values())
    total_matched_count = sum(bucket["matched"] for bucket in aggregates.values())

    def build_total():
        lines = ["📈 <b>Overall ROI</b>"]
        if total_cost > 0:
            profit = total_matched - total_cost
            percent = (total_matched / total_cost - 1) * 100
            lines.append(f"Bought: {total_cost:.2f} {currency}")
            lines.append(f"Matched sold: {total_matched:.2f} {currency}")
            lines.append(f"Profit: {profit:+.2f} {currency}")
            lines.append(f"ROI: {percent:+.1f}%")
            lines.append(f"Matched transactions : {total_matched_count}")
        else:
            lines.append("ROI: n/a")
        return "\n".join(lines)

    return "\n\n\n".join([
        header,
        build_section("💰", "CSFloat -> Steam", aggregates["deposit"]),
        build_section("💸", "Steam -> CSFloat", aggregates["withdrawal"]),
        build_section("💰", "CSFloat -> CSFloat", aggregates["withdrawal_csfloat"]),
        build_total(),
    ])


async def send_period_report(kind, start, end, state, title_prefix=""):
    currency = (state.get("wallet_currency") or "USD").upper()
    title = "Weekly report" if kind == "weekly" else "Monthly report"
    if title_prefix:
        title = f"{title_prefix} {title}"
    aggregates = _aggregate_finance_period(state, start, end, currency)
    text = _format_period_report(title, start, end, aggregates, currency)
    logger.info(
        f"Sending {kind} report {start:%Y-%m-%d %H:%M} — {end:%Y-%m-%d %H:%M} "
        f"(currency={currency})"
    )
    return await send_telegram_notification(text, parse_mode="HTML")


async def maybe_send_scheduled_reports():
    state = _load_steam_finance_state()
    now = datetime.now()
    weekly_target = _scheduled_weekly_time(now)
    monthly_target = _scheduled_monthly_time(now)
    last_weekly = _parse_iso_datetime(state.get("last_weekly_report_end"))
    last_monthly = _parse_iso_datetime(state.get("last_monthly_report_end"))

    initialized = False
    if last_weekly is None:
        last_weekly = weekly_target - timedelta(days=7)
        state["last_weekly_report_end"] = last_weekly.isoformat(timespec="seconds")
        initialized = True
    if last_monthly is None:
        last_monthly = monthly_target
        state["last_monthly_report_end"] = last_monthly.isoformat(timespec="seconds")
        initialized = True
    if initialized:
        _save_steam_finance_state(state)
        logger.info("Report baselines initialized; missed weekly report will be sent now.")

    weekly_due = weekly_target > last_weekly
    monthly_due = monthly_target > last_monthly
    if not weekly_due and not monthly_due:
        return

    if weekly_due:
        schedule = last_weekly + timedelta(days=7)
        while schedule <= weekly_target:
            ok = await send_period_report(
                "weekly", schedule - timedelta(days=7), schedule, state
            )
            if not ok:
                return
            state["last_weekly_report_end"] = schedule.isoformat(timespec="seconds")
            _save_steam_finance_state(state)
            schedule += timedelta(days=7)

    if monthly_due:
        schedule = _next_monthly_time(last_monthly)
        while schedule <= monthly_target:
            ok = await send_period_report("monthly", last_monthly, schedule, state)
            if not ok:
                return
            state["last_monthly_report_end"] = schedule.isoformat(timespec="seconds")
            _save_steam_finance_state(state)
            last_monthly = schedule
            schedule = _next_monthly_time(schedule)


def _mark_withdrawal_reported(state, trade_id, item_name, sale_price_text, asset_id, sale_time=None,
                              cost_amount=None, cost_currency=None, cost_source=None, purchase_key=None):
    reported = state.setdefault("reported_withdrawals", {})
    reported[str(trade_id)] = {
        "item_name": item_name,
        "sale_price": sale_price_text,
        "asset_id": str(asset_id) if asset_id is not None else None,
        "purchase_key": str(purchase_key) if purchase_key is not None else None,
        "reported_at": datetime.now().isoformat(timespec="seconds"),
    }
    _record_withdrawal_ledger(
        state, trade_id, item_name, sale_price_text, asset_id, sale_time,
        cost_amount=cost_amount, cost_currency=cost_currency, cost_source=cost_source,
    )
    _save_steam_finance_state(state)


def _mark_withdrawal_skipped(trade_id, item_name, sale_price_text, asset_id, reason) -> bool:
    state = _load_steam_finance_state()
    reported = state.setdefault("reported_withdrawals", {})
    trade_key = str(trade_id)
    existing = reported.get(trade_key)
    if isinstance(existing, dict) and existing.get("skipped"):
        return False
    reported[trade_key] = {
        "item_name": item_name,
        "sale_price": sale_price_text,
        "asset_id": str(asset_id) if asset_id is not None else None,
        "skipped": reason,
        "reported_at": datetime.now().isoformat(timespec="seconds"),
    }
    ledger = state.get("finance_ledger") or []
    state["finance_ledger"] = [
        e for e in ledger
        if not (
            isinstance(e, dict)
            and e.get("type") == "withdrawal"
            and str(e.get("reference")) == trade_key
        )
    ]
    _save_steam_finance_state(state)
    return True


async def report_csfloat_withdrawal(trade_id, item_name, sale_price_text, asset_id, sale_time=None,
                                    listing_time=None):
    state = _load_steam_finance_state()
    trade_key = str(trade_id)
    reported = state.setdefault("reported_withdrawals", {})
    existing = reported.get(trade_key)
    if existing is not None:
        if isinstance(existing, dict) and existing.get("pending"):
            _record_withdrawal_ledger(
                state, trade_id,
                item_name or existing.get("item_name"),
                sale_price_text or existing.get("sale_price"),
                asset_id if asset_id is not None else existing.get("asset_id"),
                sale_time or _parse_iso_datetime(existing.get("sale_time")),
                cost_amount=existing.get("cost_amount"),
                cost_currency=existing.get("cost_currency"),
                cost_source=existing.get("cost_source"),
            )
            existing.pop("pending", None)
            existing["finalized_at"] = datetime.now().isoformat(timespec="seconds")
            _save_steam_finance_state(state)
        return

    baseline = _parse_iso_datetime(state.get("reporting_since"))
    if sale_time is not None and baseline is not None and sale_time < baseline:
        reported[trade_key] = {
            "item_name": item_name,
            "sale_price": sale_price_text,
            "asset_id": str(asset_id) if asset_id is not None else None,
            "skipped": "older than reporting baseline",
            "reported_at": datetime.now().isoformat(timespec="seconds"),
        }
        _save_steam_finance_state(state)
        return

    purchase_key, purchase = _find_steam_purchase_for_withdrawal(
        state, asset_id, item_name=item_name, sale_time=sale_time,
    )
    matched_buyer = None
    cost_amount = None
    cost_currency = None
    amount, sale_currency = _parse_price_text(sale_price_text)
    lines = [
        "💸 <b>CSFloat sale</b>",
        "",
        _tg_field("📦 Item", item_name),
        _tg_field("🔗 Trade", trade_id, mono=True),
    ]
    on_sale_text = _listing_on_sale_text(listing_time, sale_time)
    if on_sale_text:
        lines.append(_tg_field("⏳ Time on sale", on_sale_text))

    if purchase:
        purchase["csfloat_sale_trade_id"] = str(trade_id)
        steam_paid = int(purchase.get("paid") or 0) / 100
        steam_currency = (purchase.get("currency") or "USD").upper()
        cost_amount = steam_paid
        cost_currency = steam_currency
        lines.append(_tg_field("🛒 Steam purchase", f"{steam_paid:.2f} {steam_currency}"))
        if amount is not None:
            net = amount * (1 - CSFLOAT_SELL_FEE_PERCENT / 100)
            fee_currency = sale_currency or steam_currency
            lines.append(_tg_field("🏷️ Price", f"{amount:.2f} {fee_currency}"))
            lines.append(
                _tg_field(
                    f"💰 After {CSFLOAT_SELL_FEE_PERCENT:g}% fee",
                    f"{net:.2f} {fee_currency}",
                )
            )
            if (sale_currency or steam_currency) == steam_currency and steam_paid > 0:
                percent = (net / steam_paid - 1) * 100
                lines.append(_tg_field("📉 Withdrawal from Steam", f"{percent:+.1f}%"))
            else:
                lines.append(_tg_field("📉 Withdrawal from Steam", "n/a (currency mismatch)"))
        else:
            lines.append(_tg_field("🏷️ Price", sale_price_text))
    else:
        matched_buyer = _find_csfloat_purchase_for_withdrawal(asset_id, item_name=item_name)
        if matched_buyer:
            cost_amount, cost_currency = _parse_price_text(matched_buyer.get("sale_price"))
            cost_currency = (cost_currency or "").upper() or None
            cost_line = (
                f"{cost_amount:.2f} {cost_currency or ''}".rstrip()
                if cost_amount is not None else str(matched_buyer.get("sale_price") or "unknown price")
            )
            lines.append(_tg_field("🛍️ Bought on CSFloat", cost_line))
            if amount is not None:
                net = amount * (1 - CSFLOAT_SELL_FEE_PERCENT / 100)
                fee_currency = sale_currency or cost_currency or "USD"
                lines.append(_tg_field("🏷️ Price", f"{amount:.2f} {fee_currency}"))
                lines.append(
                    _tg_field(
                        f"💰 After {CSFLOAT_SELL_FEE_PERCENT:g}% fee",
                        f"{net:.2f} {fee_currency}",
                    )
                )
                if (
                    cost_amount is not None
                    and cost_amount > 0
                    and cost_currency
                    and (sale_currency or cost_currency) == cost_currency
                ):
                    percent = (net / cost_amount - 1) * 100
                    lines.append(_tg_field("📉 Profit vs CSFloat purchase", f"{percent:+.1f}%"))
                else:
                    lines.append(_tg_field("📉 Profit vs CSFloat purchase", "n/a (currency mismatch)"))
            else:
                lines.append(_tg_field("🏷️ Price", sale_price_text))
        else:
            lines.append(_tg_field("🏷️ Price", sale_price_text))
            lines.append("❓ <i>Purchase price not found in Steam market history or CSFloat purchase log</i>")

    await send_telegram_notification("\n".join(lines), parse_mode="HTML")
    reported[trade_key] = {
        "item_name": item_name,
        "sale_price": sale_price_text,
        "asset_id": str(asset_id) if asset_id is not None else None,
        "purchase_key": str(purchase_key) if purchase_key is not None else None,
        "reported_at": datetime.now().isoformat(timespec="seconds"),
    }
    _record_withdrawal_ledger(
        state, trade_id, item_name, sale_price_text, asset_id, sale_time,
        cost_amount=cost_amount, cost_currency=cost_currency,
        cost_source="csfloat" if matched_buyer else ("steam" if purchase else None),
    )
    if matched_buyer:
        _mark_csfloat_purchase_sold(matched_buyer, trade_id)
    _save_steam_finance_state(state)


async def _fetch_raw_market_history_page(client, start, count):
    try:
        response = await client.session.get(
            STEAM_URL.MARKET / "actions",
            params={
                "q": "QueryMyHistory",
                "qp": json.dumps([start, count], separators=(",", ":")),
            },
            headers={
                "x-valve-request-type": "queryAction",
                "Referer": str(STEAM_URL.MARKET / "history"),
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Accept-Language": "en-US,en;q=0.9",
                "X-Requested-With": "XMLHttpRequest",
                "Sec-Fetch-Dest": "empty",
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Site": "same-origin",
            },
        )
    except aiohttp.ClientResponseError as exc:
        if exc.status == 400:
            raise SessionExpired("Steam session expired") from exc
        raise
    payload = (await response.json()).get("data") or {}
    if payload.get("eResult") != 1:
        raise RuntimeError(f"Steam market history query failed (eResult={payload.get('eResult')})")
    return payload


def _legacy_market_asset(assets, appid, contextid, assetid):
    try:
        return assets[str(appid)][str(contextid)][str(assetid)] or {}
    except (KeyError, TypeError):
        return {}


def _convert_legacy_market_history(payload, start):
    if not isinstance(payload, dict) or payload.get("success") is not True:
        raise RuntimeError("Steam legacy market history returned unsuccessful response.")
    assets = payload.get("assets") or {}
    listings = payload.get("listings") or {}
    purchases = payload.get("purchases") or {}
    raw_events = []
    for event in payload.get("events") or ():
        if not isinstance(event, dict):
            continue
        try:
            event_type = int(event.get("event_type") or 0)
            time_event = int(event.get("time_event") or 0)
        except (TypeError, ValueError):
            continue
        listing_id = str(event.get("listingid") or "")
        purchase_id = str(event.get("purchaseid") or "")
        listing = listings.get(listing_id) or {}
        purchase = (
            purchases.get(f"{listing_id}_{purchase_id}")
            or purchases.get(purchase_id)
            or {}
        )
        listing_asset = listing.get("asset") or {}
        purchase_asset = purchase.get("asset") or {}
        appid = listing_asset.get("appid") or purchase_asset.get("appid")
        contextid = (
            listing_asset.get("contextid")
            or purchase_asset.get("contextid")
            or "2"
        )
        asset_id = listing_asset.get("id")
        new_asset_id = purchase_asset.get("new_id") or purchase_asset.get("id")
        description = _legacy_market_asset(assets, appid, contextid, asset_id)
        if not description.get("market_hash_name"):
            description = _legacy_market_asset(assets, appid, contextid, new_asset_id)
        name = (
            description.get("market_hash_name")
            or description.get("market_name")
            or "unknown item"
        )
        asset = {"appid": appid, "contextid": contextid}
        if event_type == MarketHistoryEventType.LISTING_PURCHASED.value:
            asset["id"] = new_asset_id if new_asset_id is not None else asset_id
            if asset_id is not None:
                asset["unowned_id"] = asset_id
        else:
            asset["id"] = asset_id
        raw_events.append({
            "event_type": event_type,
            "time_event": time_event,
            "listing": {
                "listingid": listing_id,
                "asset": asset,
                "original_price": listing.get("original_price"),
                "price": listing.get("price"),
                "currencyid": listing.get("currencyid"),
            },
            "description": {
                "appid": appid,
                "market_hash_name": name,
            },
            "purchase": {
                "purchaseid": purchase.get("purchaseid") or purchase_id or None,
                "paid_amount": purchase.get("paid_amount"),
                "paid_fee": purchase.get("paid_fee"),
                "added_tax": purchase.get("added_tax"),
                "received_amount": purchase.get("received_amount"),
                "currencyid": purchase.get("currencyid"),
                "received_currencyid": purchase.get("received_currencyid"),
            },
        })
    try:
        total = int(payload.get("total_count") or 0)
    except (TypeError, ValueError):
        total = 0
    return {
        "rgEvents": raw_events,
        "bMore": bool(total and start + len(raw_events) < total),
    }


async def _fetch_legacy_market_history_page(client, start, count):
    response = await client.session.get(
        STEAM_URL.MARKET / "myhistory",
        params={"norender": "1", "start": str(start), "count": str(count)},
        headers={
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Accept-Language": "en-US,en;q=0.9",
            "X-Requested-With": "XMLHttpRequest",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
            "Referer": str(STEAM_URL.MARKET / "history"),
        },
    )
    payload = await response.json(content_type=None)
    return _convert_legacy_market_history(payload, start)


async def _fetch_steam_history_page(client, start, count):
    if getattr(client, "_use_legacy_history", False):
        try:
            return await _fetch_legacy_market_history_page(client, start, count)
        except Exception as legacy_exc:
            logger.warning(f"Steam legacy /market/myhistory failed: {legacy_exc}")
            client._use_legacy_history = False
    try:
        return await _fetch_raw_market_history_page(client, start, count)
    except aiohttp.ClientResponseError as exc:
        if exc.status != 429:
            raise
        try:
            payload = await _fetch_legacy_market_history_page(client, start, count)
        except Exception as legacy_exc:
            logger.warning(
                f"Steam 429 on /market/actions; legacy /market/myhistory failed: {legacy_exc}"
            )
            raise exc
        client._use_legacy_history = True
        logger.info("Steam market history switched to legacy /market/myhistory endpoint")
        return payload


def _history_time(value):
    try:
        timestamp = int(value)
    except (TypeError, ValueError):
        return None
    if timestamp > 10_000_000_000:
        timestamp //= 1000
    return datetime.fromtimestamp(timestamp)


def _history_time_seconds(value):
    try:
        timestamp = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return timestamp // 1000 if timestamp > 10_000_000_000 else timestamp


def _raw_history_event_key(event):
    listing = event.get("listing") or {}
    listing_id = str(listing.get("listingid"))
    time_event = _history_time_seconds(event.get("time_event"))
    if int(event.get("event_type") or 0) == MarketHistoryEventType.LISTING_PURCHASED.value:
        new_id = (listing.get("asset") or {}).get("id")
        if new_id is not None:
            return f"p:{new_id}:{time_event}"
    return f"s:{listing_id}:{time_event}"


def _currency_from_id(value):
    try:
        return Currency(int(value) - 2000)
    except (TypeError, ValueError):
        return None


def _parse_raw_history_events(raw_events):
    events = []
    for raw_event in raw_events or ():
        try:
            event_type = MarketHistoryEventType(int(raw_event.get("event_type")))
        except (TypeError, ValueError):
            continue
        time_event = _history_time(raw_event.get("time_event"))
        if time_event is None:
            continue

        listing_data = raw_event.get("listing") or {}
        asset = listing_data.get("asset") or {}
        description = raw_event.get("description") or {}
        purchase = raw_event.get("purchase") or {}

        name = description.get("market_hash_name") or description.get("name") or "unknown item"
        asset_id = int(asset["id"]) if asset.get("id") is not None else None
        new_asset_id = None
        if event_type == MarketHistoryEventType.LISTING_PURCHASED:
            new_asset_id = asset_id
            if asset.get("unowned_id") is not None:
                asset_id = int(asset["unowned_id"])

        item = SimpleNamespace(
            description=SimpleNamespace(market_hash_name=name),
            new_asset_id=new_asset_id,
            asset_id=asset_id,
        )
        paid_amount = (
            int(purchase["paid_amount"])
            if purchase.get("paid_amount") is not None else None
        )
        paid_fee = (
            int(purchase["paid_fee"])
            if purchase.get("paid_fee") is not None else None
        )
        if paid_fee is not None:
            paid_fee += int(purchase.get("added_tax") or 0)
        received_amount = (
            int(purchase["received_amount"])
            if purchase.get("received_amount") is not None else None
        )
        listing = SimpleNamespace(
            id=int(listing_data["listingid"]) if listing_data.get("listingid") else None,
            item=item,
            currency=_currency_from_id(purchase.get("currencyid")),
            received_currency=_currency_from_id(purchase.get("received_currencyid")),
            paid_amount=paid_amount,
            paid_fee=paid_fee,
            received_amount=received_amount,
            time_sold=time_event,
            price=None,
            fee=None,
            original_price=None,
        )
        events.append(SimpleNamespace(type=event_type, time_event=time_event, listing=listing))

    return events


def _unpack_history_page(payload, start):
    if "rgItems" in payload:
        entries = payload.get("rgItems") or []
        try:
            total = int(payload.get("cTotal") or 0)
        except (TypeError, ValueError):
            total = 0
        more = start + len(entries) < total
    else:
        entries = payload.get("rgEvents") or []
        more = bool(payload.get("bMore"))
    entries = [entry for entry in entries if isinstance(entry, dict)]
    return entries, more and bool(entries)


async def _load_market_history_events(client, max_pages, state, last_sync, stop_before):
    original_seen_order = [str(key) for key in state.get("seen_event_keys", [])]
    seen_order = list(original_seen_order)
    seen = set(seen_order)
    raw_events = []
    history_complete = False
    start = 0
    count = STEAM_MARKET_HISTORY_PAGE_SIZE

    for page in range(max_pages):
        try:
            data = await steam_api_call(
                lambda s=start, c=count: _fetch_steam_history_page(client, s, c),
                client=client,
            )
        except Exception as e:
            if getattr(e, "status", None) == 404:
                logger.info(
                    f"Steam finance: market history page {page} unavailable (404); will retry on next sync"
                )
            else:
                logger.warning(f"Steam finance: market history page {page} failed: {e}")
            break

        page_events, has_more = _unpack_history_page(data, start)
        if not page_events:
            history_complete = True
            break
        raw_events.extend(page_events)

        page_keys = [_raw_history_event_key(event) for event in page_events]
        page_has_new = any(key not in seen for key in page_keys)
        for key in page_keys:
            if key not in seen:
                seen.add(key)
                seen_order.append(key)

        if not has_more or len(page_events) < count:
            history_complete = True
            break
        if last_sync is not None and not page_has_new:
            history_complete = True
            break
        page_oldest = min(
            (
                event_time
                for event_time in (_history_time(event.get("time_event")) for event in page_events)
                if event_time is not None
            ),
            default=None,
        )
        if page_oldest is not None and page_oldest < stop_before:
            history_complete = True
            break

        start += count
        count = STEAM_MARKET_HISTORY_FOLLOWUP_PAGE_SIZE
    else:
        history_complete = True

    if not history_complete:
        seen_order = original_seen_order
    if not raw_events:
        return seen_order, [], history_complete

    events = _parse_raw_history_events(raw_events)
    return seen_order, events, history_complete


async def sync_steam_finance(client: SteamClient) -> bool:
    state = _load_steam_finance_state()
    _migrate_steam_finance_state(state)
    try:
        wallet = await steam_api_call(lambda: client.get_wallet_info(), client=client)
    except Exception as e:
        logger.warning(f"Steam finance: wallet info unavailable: {e}")
        return False
    try:
        balance = int(wallet.get("wallet_balance"))
        delayed_balance = int(wallet.get("wallet_delayed_balance") or 0)
        wallet_currency = Currency(int(wallet.get("wallet_currency"))).name
    except (TypeError, ValueError, KeyError):
        logger.warning("Steam finance: unexpected wallet info format")
        return False

    old_balance = state.get("wallet_balance")
    old_delayed_balance = state.get("wallet_delayed_balance")
    try:
        total_balance = balance + delayed_balance
        old_total_balance = (
            int(old_balance) + (int(old_delayed_balance) if old_delayed_balance is not None else 0)
            if old_balance is not None else None
        )
        balance_changed = old_total_balance is not None and total_balance != old_total_balance
    except (TypeError, ValueError):
        balance_changed = False

    try:
        last_sync = datetime.fromisoformat(state.get("last_sync_at", ""))
    except (TypeError, ValueError):
        last_sync = None

    resync_required = (
        int(state.get("finance_resync_version") or 0) < STEAM_FINANCE_RESYNC_VERSION
    )
    if resync_required:
        last_sync = None
        state.pop("last_sync_at", None)

    now = datetime.now()
    # Историю рынка запрашиваем только при первой синхронизации или когда
    # изменился баланс. Так мы не дёргаем Steam без необходимости и не упираемся
    # в лимиты/404, когда новых покупок или продаж заведомо не было.
    pending_history = bool(state.get("history_pending"))
    need_history = last_sync is None or balance_changed or pending_history
    if need_history:
        max_pages = (
            STEAM_MARKET_HISTORY_INITIAL_MAX_PAGES if last_sync is None
            else STEAM_MARKET_HISTORY_INCREMENTAL_MAX_PAGES
        )
        stop_before = now - timedelta(days=STEAM_HISTORY_LOOKBACK_DAYS)
        if last_sync is not None:
            stop_before = max(stop_before, last_sync - timedelta(days=1))

        seen_order, events, history_ok = await _load_market_history_events(
            client, max_pages, state, last_sync, stop_before
        )
    else:
        seen_order = [str(key) for key in state.get("seen_event_keys", [])]
        events = []
        history_ok = True

    purchases = state.get("purchases", {})
    sale_cache = state.get("sale_events", {})
    if not isinstance(sale_cache, dict):
        sale_cache = {}
    for event in events:
        listing = event.listing
        description = getattr(listing.item, "description", None)
        item_name = getattr(description, "market_hash_name", None) or "unknown item"
        if event.type == MarketHistoryEventType.LISTING_PURCHASED:
            new_asset_id = getattr(listing.item, "new_asset_id", None)
            if new_asset_id is None:
                continue
            paid = int(listing.paid_amount or 0) + int(listing.paid_fee or 0)
            if paid <= 0:
                paid = int(listing.original_price or listing.price or 0)
            purchase_entry = {
                "name": item_name,
                "paid": paid,
                "currency": listing.currency.name if listing.currency else wallet_currency,
                "time": (listing.time_sold or event.time_event).isoformat(timespec="seconds"),
            }
            existing_purchase = purchases.get(str(new_asset_id))
            if isinstance(existing_purchase, dict) and existing_purchase.get("csfloat_sale_trade_id"):
                purchase_entry["csfloat_sale_trade_id"] = existing_purchase["csfloat_sale_trade_id"]
            purchases[str(new_asset_id)] = purchase_entry
        elif event.type == MarketHistoryEventType.LISTING_SOLD:
            buyer_paid = int(listing.paid_amount or 0) + int(listing.paid_fee or 0)
            buyer_currency = listing.currency.name if listing.currency else wallet_currency
            if listing.received_amount is not None:
                net = int(listing.received_amount)
                net_currency = (
                    listing.received_currency.name if listing.received_currency else buyer_currency
                )
            else:
                net = int(listing.original_price or 0)
                net_currency = buyer_currency
            sale_cache[_steam_sale_event_key(event)] = {
                "item_name": item_name,
                "buyer_paid": buyer_paid,
                "buyer_currency": buyer_currency,
                "net": net,
                "net_currency": net_currency,
                "time": event.time_event.isoformat(timespec="seconds"),
            }

    prune_before = now - timedelta(days=STEAM_SALE_REPORT_WINDOW_DAYS * 2)
    for key in list(sale_cache):
        try:
            event_time = datetime.fromisoformat(sale_cache[key].get("time", ""))
        except (TypeError, ValueError):
            del sale_cache[key]
            continue
        if event_time < prune_before:
            del sale_cache[key]

    processed_order = [str(key) for key in state.get("processed_steam_sales", [])]
    processed = set(processed_order)

    def mark_sale_processed(key):
        if key in processed:
            return
        processed.add(key)
        processed_order.append(key)

    if (balance_changed or pending_history) and history_ok:
        purchases_log = load_buyer_purchases_log()
        cutoff = now - timedelta(days=STEAM_SALE_REPORT_WINDOW_DAYS)
        baseline = _parse_iso_datetime(state.get("reporting_since"))
        pending_sales = []
        for key, sale in sale_cache.items():
            if key in processed:
                continue
            try:
                event_time = datetime.fromisoformat(sale.get("time", ""))
            except (TypeError, ValueError):
                mark_sale_processed(key)
                continue
            if event_time < cutoff or (baseline is not None and event_time < baseline):
                mark_sale_processed(key)
                continue
            pending_sales.append((event_time, key, sale))

        for _, key, sale in sorted(pending_sales):
            item_name = sale.get("item_name") or "unknown item"
            buyer_paid = int(sale.get("buyer_paid") or 0)
            buyer_currency = sale.get("buyer_currency") or wallet_currency
            net = int(sale.get("net") or 0)
            net_currency = sale.get("net_currency") or wallet_currency
            matched = _find_csfloat_purchase_for_sale(purchases_log, item_name)
            cost_amount = None
            cost_currency = None
            lines = [
                "📈 <b>Steam market sale</b>",
                "",
                _tg_field("📦 Item", item_name),
            ]
            if buyer_paid > 0 and buyer_currency == net_currency:
                lines.append(_tg_field("🛒 Buyer paid", f"{buyer_paid / 100:.2f} {buyer_currency}"))
            lines.append(_tg_field("💰 Steam net", f"{net / 100:.2f} {net_currency}"))
            update = None
            if matched:
                cost_amount, cost_currency = _parse_price_text(matched.get("sale_price"))
                if cost_amount is not None:
                    cost_line = f"{cost_amount:.2f} {cost_currency or ''}".rstrip()
                    lines.append(_tg_field("🛍️ Bought on CSFloat", cost_line))
                    if (cost_currency or net_currency) == net_currency and cost_amount > 0:
                        percent = ((net / 100) / cost_amount - 1) * 100
                        lines.append(_tg_field("📈 Deposit into Steam", f"{percent:+.1f}% net"))
                    else:
                        lines.append(_tg_field("📈 Deposit into Steam", "n/a (currency mismatch)"))
                else:
                    lines.append(_tg_field("🛍️ Bought on CSFloat", matched.get("sale_price")))
                update = {
                    "steam_sale_reported_at": now.isoformat(timespec="seconds"),
                    "steam_sale_net": net,
                    "steam_sale_currency": net_currency,
                }
            else:
                lines.append(_tg_field("🛍️ Bought on CSFloat", "not found in purchase log"))
            await send_telegram_notification("\n".join(lines), parse_mode="HTML")
            deposit_reference = f"deposit:{key}"
            _record_deposit_ledger(
                state,
                deposit_reference,
                item_name,
                net / 100,
                net_currency,
                cost_amount,
                cost_currency,
                _parse_iso_datetime(sale.get("time")) or now,
            )
            if update and matched:
                matched.update(update)
                upsert_buyer_purchase(matched)
            mark_sale_processed(key)

    state["wallet_balance"] = balance
    state["wallet_delayed_balance"] = delayed_balance
    state["wallet_currency"] = wallet_currency
    state["purchases"] = purchases
    state["sale_events"] = sale_cache
    state["processed_steam_sales"] = processed_order[-STEAM_FINANCE_STATE_MAX_PROCESSED:]
    state["seen_event_keys"] = seen_order[-STEAM_FINANCE_STATE_MAX_EVENT_KEYS:]
    _prune_finance_ledger(state, now)
    if history_ok:
        state["last_sync_at"] = now.isoformat(timespec="seconds")
        if resync_required:
            state["finance_resync_version"] = STEAM_FINANCE_RESYNC_VERSION
    if need_history and not history_ok:
        state["history_pending"] = True
    elif history_ok:
        state.pop("history_pending", None)
    _save_steam_finance_state(state)
    logger.info(
        f"Steam finance synced: balance={balance / 100:.2f} {wallet_currency}, "
        f"delayed={delayed_balance / 100:.2f} {wallet_currency}, "
        f"total={total_balance / 100:.2f} {wallet_currency}, "
        f"indexed purchases={len(purchases)}, wallet_changed={balance_changed}"
    )
    return not state.get("history_pending")



# =============================================================================
# ПОИСК УЖЕ ОТПРАВЛЕННЫХ STEAM-ОФФЕРОВ
# =============================================================================

class SteamOfferCache:
    """Кэш sent-офферов на один проход, чтобы не дёргать Steam Web API на каждый трейд."""

    def __init__(self, client: SteamClient):
        self.client = client
        self._active = None
        self._historical = None

    async def active_sent(self):
        if self._active is None:
            sent, _, _ = await steam_api_call(
                lambda: self.client.get_trade_offers(active_only=True, sent=True, received=False),
                client=self.client,
            )
            self._active = sent
        return self._active

    async def historical_sent(self):
        if self._historical is None:
            offers = []
            cursor = 0
            for _ in range(2):
                sent, _, next_cursor = await steam_api_call(
                    lambda c=cursor: self.client.get_trade_offers(
                        historical_only=True, sent=True, received=False, cursor=c
                    ),
                    client=self.client,
                )
                offers.extend(sent)
                if not next_cursor:
                    break
                cursor = next_cursor
            self._historical = offers
        return self._historical

    def invalidate(self):
        self._active = None
        self._historical = None


async def _find_active_sent_offer_giving_asset(cache: SteamOfferCache, partner_steam_id64: int, asset_id_int: int):
    sent = await cache.active_sent()
    for off in sent:
        if not getattr(off, "is_our_offer", True):
            continue
        if off.partner_id64 != partner_steam_id64:
            continue
        for it in off.items_to_give or ():
            if getattr(it, "asset_id", None) == asset_id_int:
                return off.trade_offer_id
    return None


async def _find_recent_historical_sent_accepted_for_asset(cache: SteamOfferCache, partner_steam_id64: int, asset_id_int: int):
    sent = await cache.historical_sent()
    for off in sent:
        if off.partner_id64 != partner_steam_id64:
            continue
        if off.status not in (TradeOfferStatus.ACCEPTED, TradeOfferStatus.STATE_IN_ESCROW):
            continue
        for it in off.items_to_give or ():
            if getattr(it, "asset_id", None) == asset_id_int:
                return off.trade_offer_id, off.status
    return None, None


async def detect_existing_sent_offer_for_trade(client: SteamClient, buyer_id: int, asset_id: int, cache: SteamOfferCache = None):
    cache = cache or SteamOfferCache(client)
    active_id = await _find_active_sent_offer_giving_asset(cache, buyer_id, asset_id)
    if active_id is not None:
        return active_id, TradeOfferStatus.ACTIVE
    hist_id, hist_status = await _find_recent_historical_sent_accepted_for_asset(cache, buyer_id, asset_id)
    if hist_id is not None:
        return hist_id, hist_status or TradeOfferStatus.ACCEPTED
    return None, None


# =============================================================================
# СИНХРОНИЗАЦИЯ PENDING-VERIFIED С STEAM
# =============================================================================

def _synthetic_trade_from_pending_entry(entry: dict) -> dict:
    return {
        "id": entry.get("trade_id"),
        "buyer_id": entry.get("buyer_id"),
        "state": entry.get("csfloat_state") or "unknown",
        "contract": {
            "item": {
                "asset_id": entry.get("asset_id"),
                "market_hash_name": entry.get("item_name"),
            }
        },
    }


async def refresh_all_seller_pending_verification_from_steam(
    client: SteamClient,
    cache: SteamOfferCache = None,
    session=None,
    csfloat_api_key=None,
):
    cache = cache or SteamOfferCache(client)
    entries = load_seller_pending_verification_log()
    now = datetime.now()
    due_entries = []
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("trade_id"):
            continue
        try:
            last_checked = datetime.fromisoformat(entry.get("last_checked_at", ""))
            if last_checked.tzinfo is not None:
                last_checked = last_checked.astimezone().replace(tzinfo=None)
        except (TypeError, ValueError):
            last_checked = None
        sent_at = _parse_iso_datetime(entry.get("sent_at"))
        if sent_at is not None and (now - sent_at).total_seconds() > SELLER_SYNC_LOOKBACK_DAYS * 86400:
            continue
        status_name = str(entry.get("steam_offer_status") or "")
        if entry.get("csfloat_withdrawal_handled_at") or entry.get("csfloat_trade_failed_notified_at"):
            continue
        retry_after = 30 * 60 if entry.get("steam_offer_id") else SELLER_SYNC_INTERVAL_SEC
        if entry.get("sync_error"):
            retry_after = (SELLER_SYNC_TRANSIENT_RETRY_SEC
                           if entry.get("sync_error_transient")
                           else SELLER_SYNC_ERROR_RETRY_SEC)
        if last_checked is None or (now - last_checked).total_seconds() >= retry_after:
            due_entries.append((last_checked or datetime.min, entry))

    due_entries.sort(key=lambda pair: pair[0])
    for _, entry in due_entries[:SELLER_SYNC_BATCH_SIZE]:
        if not isinstance(entry, dict) or not entry.get("trade_id"):
            continue
        try:
            should_hold = await seller_pending_should_hold_without_resend(
                client, _synthetic_trade_from_pending_entry(entry), entry, cache,
                session=session, csfloat_api_key=csfloat_api_key,
            )
            if not should_hold:
                logger.info(
                    f"seller_sent_pending_verification {entry.get('trade_id')}: "
                    "Steam offer finalized; resend only if CSFloat still shows the trade as actionable"
                )
        except Exception as e:
            logger.warning(f"seller_sent_pending_verification sync deferred for {entry.get('trade_id')}: {e}")
            upsert_seller_pending_verification({
                **entry,
                "sync_error": str(e),
                "sync_error_transient": _is_transient_error(e),
                "last_checked_at": now.isoformat(timespec="seconds"),
            })


async def seller_pending_should_hold_without_resend(
    client: SteamClient,
    trade: dict,
    entry: dict,
    cache: SteamOfferCache = None,
    session=None,
    csfloat_api_key=None,
) -> bool:
    cache = cache or SteamOfferCache(client)
    trade_id = str(trade.get("id"))
    trade_state = trade.get("state")
    item_name, sale_price = _extract_item_name_and_price(trade)
    if item_name == "unknown item" and entry.get("item_name"):
        item_name = entry["item_name"]
    if sale_price == "unknown price" and entry.get("sale_price"):
        sale_price = entry["sale_price"]
    try:
        buyer_id = int(trade.get("buyer_id"))
        asset_id_int = int(trade.get("contract", {}).get("item", {}).get("asset_id"))
    except (TypeError, ValueError):
        return False

    now_iso = datetime.now().isoformat(timespec="seconds")
    base_update = {
        "trade_id": trade_id,
        "item_name": item_name,
        "sale_price": sale_price,
        "asset_id": str(asset_id_int),
        "buyer_id": str(buyer_id),
        "listing_time": entry.get("listing_time") or (trade.get("contract") or {}).get("created_at"),
        "csfloat_state": trade_state or "unknown",
        "last_checked_at": now_iso,
    }

    steam_oid = entry.get("steam_offer_id")
    if steam_oid is not None:
        try:
            steam_oid = int(steam_oid)
        except (TypeError, ValueError):
            steam_oid = None

    if steam_oid is None:
        active_id = await _find_active_sent_offer_giving_asset(cache, buyer_id, asset_id_int)
        if active_id is not None:
            upsert_seller_pending_verification({**base_update, "steam_offer_id": active_id, "steam_offer_status": "ACTIVE", "note": "Оффер в Steam активен"})
            await report_pending_entry_to_csfloat(
                session, csfloat_api_key,
                {**entry, **base_update, "steam_offer_id": active_id, "steam_offer_status": "ACTIVE"},
            )
            return True
        hist_id, hist_status = await _find_recent_historical_sent_accepted_for_asset(cache, buyer_id, asset_id_int)
        if hist_id is not None:
            hist_status_name = hist_status.name if hist_status else "ACCEPTED"
            upsert_seller_pending_verification({**base_update, "steam_offer_id": hist_id, "steam_offer_status": hist_status_name, "note": "Покупатель принял (или эскроу)"})
            updated_entry = {**entry, **base_update, "steam_offer_id": hist_id, "steam_offer_status": hist_status_name}
            await report_pending_entry_to_csfloat(session, csfloat_api_key, updated_entry)
            await handle_accepted_seller_offer(
                session, csfloat_api_key, trade_id, item_name, sale_price, asset_id_int, updated_entry,
            )
            return True
        upsert_seller_pending_verification({**base_update, "sync_error": None, "sync_error_transient": None, "note": "Оффер не найден"})
        return True

    try:
        offer = await steam_api_call(lambda: client.get_trade_offer(steam_oid), client=client)
    except Exception as e:
        upsert_seller_pending_verification({**base_update, **entry, "last_checked_at": now_iso, "sync_error": str(e), "sync_error_transient": _is_transient_error(e)})
        return True

    st = offer.status
    base_update["sync_error"] = None
    base_update["sync_error_transient"] = None
    if st in (TradeOfferStatus.ACTIVE, TradeOfferStatus.CONFIRMATION_NEED):
        upsert_seller_pending_verification({**base_update, "steam_offer_id": steam_oid, "steam_offer_status": st.name, "note": "Активен / ждёт подтверждения"})
        await report_pending_entry_to_csfloat(
            session, csfloat_api_key,
            {**entry, **base_update, "steam_offer_id": steam_oid, "steam_offer_status": st.name},
        )
        return True
    if st in (TradeOfferStatus.ACCEPTED, TradeOfferStatus.STATE_IN_ESCROW):
        upsert_seller_pending_verification({**base_update, "steam_offer_id": steam_oid, "steam_offer_status": st.name, "note": "Принят / эскроу"})
        updated_entry = {**entry, **base_update, "steam_offer_id": steam_oid, "steam_offer_status": st.name}
        await report_pending_entry_to_csfloat(session, csfloat_api_key, updated_entry)
        await handle_accepted_seller_offer(
            session, csfloat_api_key, trade_id, item_name, sale_price, asset_id_int, updated_entry,
        )
        return True
    if st in (TradeOfferStatus.DECLINED, TradeOfferStatus.CANCELED, TradeOfferStatus.EXPIRED, TradeOfferStatus.INVALID, TradeOfferStatus.INVALID_ITEMS, TradeOfferStatus.CANCELED_BY_SECONDARY_FACTOR):
        was_terminal = entry.get("steam_offer_status") == st.name
        upsert_seller_pending_verification({**base_update, "steam_offer_id": None, "steam_offer_status": st.name, "note": f"Завершён: {st.name}"})
        if not was_terminal:
            logger.warning(
                f"Trade {trade_id}: Steam offer {steam_oid} closed with {st.name}; "
                "resend only if CSFloat still shows the trade as actionable"
            )
            message_lines = [
                "⚠️ <b>Seller Steam offer closed</b>",
                "",
                _tg_field("🔗 Trade", trade_id, mono=True),
                _tg_field("📦 Item", item_name),
                _tg_field("🏷️ Price", sale_price),
                _tg_field("🛒 Steam offer", steam_oid, mono=True),
                _tg_field("📄 Status", st.name),
            ]
            await send_telegram_notification("\n".join(message_lines), parse_mode="HTML")
        return False
    upsert_seller_pending_verification({**base_update, "steam_offer_id": steam_oid, "steam_offer_status": st.name, "note": f"Статус: {st.name}"})
    return True


# =============================================================================
# ИЗВЛЕЧЕНИЕ ДАННЫХ ИЗ ТРЕЙДА
# =============================================================================

def _extract_item_name_and_price(trade: dict) -> tuple[str, str]:
    contract = trade.get("contract", {}) if isinstance(trade, dict) else {}
    item = contract.get("item", {}) if isinstance(contract, dict) else {}
    item_name = (
        item.get("market_hash_name")
        or item.get("name")
        or item.get("item_name")
        or trade.get("item_name")
        or "unknown item"
    )
    raw_price = next(
        (p for p in (
            trade.get("price"),
            trade.get("sale_price"),
            trade.get("listed_price"),
            trade.get("total_price"),
            contract.get("price"),
            item.get("price"),
        ) if p is not None),
        None,
    )
    currency = trade.get("currency") or "USD"
    if raw_price is None:
        price_text = "unknown price"
    elif isinstance(raw_price, (int, float)):
        price_text = f"{float(raw_price) / 100:.2f} {currency}"
    else:
        try:
            cents = float(str(raw_price).strip())
            price_text = f"{cents / 100:.2f} {currency}"
        except ValueError:
            price_text = str(raw_price)
    return item_name, price_text


# =============================================================================
# CSFloat API
# =============================================================================

def _retry_after_seconds(response, default):
    """Задержка из заголовка Retry-After (секунды) либо default."""
    value = response.headers.get("Retry-After")
    if value:
        try:
            return max(0.0, float(value))
        except (TypeError, ValueError):
            pass
    return default


async def get_user_info(session, csfloat_api_key):
    headers = {'Authorization': csfloat_api_key}
    for attempt in range(1, 3):
        try:
            async with session.get(API_USER_INFO, headers=headers) as response:
                if response.status == 429:
                    delay = _retry_after_seconds(response, CSFLOAT_429_RETRY_DELAY_SEC)
                    logger.warning(f"get_user_info: CSFloat 429, повтор через {delay:.0f} сек")
                    if attempt < 2:
                        await asyncio.sleep(with_jitter(delay))
                        continue
                    return None
                response.raise_for_status()
                return await response.json()
        except Exception as e:
            logger.warning(f"get_user_info error: {e}")
            if attempt < 2:
                await asyncio.sleep(with_jitter(2 * attempt))
                continue
    return None


async def get_trades(session, csfloat_api_key):
    headers = {'Authorization': csfloat_api_key}
    for attempt in range(1, 3):
        try:
            async with session.get(API_TRADES, headers=headers) as response:
                if response.status == 429:
                    delay = _retry_after_seconds(response, CSFLOAT_429_RETRY_DELAY_SEC)
                    logger.warning(f"get_trades: CSFloat 429, повтор через {delay:.0f} сек")
                    if attempt < 2:
                        await asyncio.sleep(with_jitter(delay))
                        continue
                    return None
                response.raise_for_status()
                return await response.json()
        except Exception as e:
            logger.warning(f"get_trades error: {e}")
            if attempt < 2:
                await asyncio.sleep(with_jitter(2 * attempt))
                continue
    return None


async def get_csfloat_trade(session, csfloat_api_key, trade_id):
    url = API_TRADE.format(trade_id=trade_id)
    headers = {'Authorization': csfloat_api_key}
    for attempt in range(1, 3):
        try:
            async with session.get(url, headers=headers) as response:
                if response.status == 429:
                    delay = _retry_after_seconds(response, CSFLOAT_429_RETRY_DELAY_SEC)
                    logger.warning(f"CSFloat get_trade {trade_id}: 429, повтор через {delay:.0f} сек")
                    if attempt < 2:
                        await asyncio.sleep(with_jitter(delay))
                        continue
                    return None
                if response.status != 200:
                    logger.warning(f"CSFloat get_trade {trade_id} failed: {response.status} {await response.text()}")
                    return None
                return await response.json()
        except Exception as e:
            logger.warning(f"CSFloat get_trade {trade_id} error: {e}")
            if attempt < 2:
                await asyncio.sleep(with_jitter(2 * attempt))
    return None


async def accept_trade(session, csfloat_api_key, trade_id, trade_token):
    url = API_ACCEPT_TRADE.format(trade_id=trade_id)
    headers = {'Authorization': csfloat_api_key, 'Content-Type': 'application/json'}
    for attempt in range(1, 3):
        try:
            async with session.post(url, headers=headers, json={'trade_token': trade_token}) as response:
                if response.status == 429:
                    delay = _retry_after_seconds(response, CSFLOAT_429_RETRY_DELAY_SEC)
                    logger.warning(f"CSFloat accept rate limited {trade_id}; повтор через {delay:.0f} сек")
                    if attempt < 2:
                        await asyncio.sleep(with_jitter(delay))
                        continue
                    return False
                if response.status != 200:
                    logger.warning(f"CSFloat accept failed {trade_id}: {response.status} {await response.text()}")
                    return False
                return True
        except Exception as e:
            logger.warning(f"CSFloat accept error {trade_id}: {e}")
            return False
    return False


async def _csfloat_post_json(session, url, csfloat_api_key, payload, *, label):
    headers = {'Authorization': csfloat_api_key, 'Content-Type': 'application/json'}
    for attempt in range(1, 3):
        try:
            async with session.post(url, headers=headers, json=payload) as response:
                if response.status == 429:
                    delay = _retry_after_seconds(response, CSFLOAT_429_RETRY_DELAY_SEC)
                    logger.warning(f"CSFloat {label}: 429, повтор через {delay:.0f} сек")
                    if attempt < 2:
                        await asyncio.sleep(with_jitter(delay))
                        continue
                    return False
                if response.status != 200:
                    body = await response.text()
                    logger.warning(f"CSFloat {label} failed: {response.status} {body[:300]}")
                    return False
                return True
        except Exception as e:
            logger.warning(f"CSFloat {label} error: {e}")
            if attempt < 2:
                await asyncio.sleep(with_jitter(2 * attempt))
    return False


async def report_csfloat_new_offer(session, csfloat_api_key, offer_id, asset_ids, other_steam_id64):
    payload = {
        "offer_id": str(offer_id),
        "given_asset_ids": [str(a) for a in asset_ids if a is not None],
        "received_asset_ids": [],
    }
    if other_steam_id64:
        payload["other_steam_id64"] = str(other_steam_id64)
    ok = await _csfloat_post_json(
        session, API_STEAM_STATUS_NEW_OFFER, csfloat_api_key, payload,
        label=f"new-offer {offer_id}",
    )
    if ok:
        logger.info(f"CSFloat linked Steam offer {offer_id}")
    return ok


async def report_csfloat_offer_state(session, csfloat_api_key, entry):
    status_name = str(entry.get("steam_offer_status") or "")
    state_code = STEAM_OFFER_STATE_CODES.get(status_name)
    offer_id = entry.get("steam_offer_id")
    asset_id = entry.get("asset_id")
    if not (state_code and offer_id and asset_id):
        return False
    sent_at = _parse_iso_datetime(entry.get("sent_at")) or datetime.now()
    now_epoch = int(time.time())
    offer = {
        "offer_id": str(offer_id),
        "state": state_code,
        "given_asset_ids": [str(asset_id)],
        "received_asset_ids": [],
        "time_created": int(sent_at.timestamp()),
        "time_updated": now_epoch,
    }
    if entry.get("buyer_id"):
        offer["other_steam_id64"] = str(entry.get("buyer_id"))
    payload = {"sent_offers": [offer], "type": 1}
    ok = await _csfloat_post_json(
        session, API_STEAM_STATUS_OFFER, csfloat_api_key, payload,
        label=f"offer-state {offer_id} {status_name}",
    )
    if ok:
        logger.info(f"CSFloat offer {offer_id} state reported: {status_name}")
    return ok


async def report_pending_entry_to_csfloat(session, csfloat_api_key, entry):
    if session is None or not csfloat_api_key or not isinstance(entry, dict):
        return
    trade_id = entry.get("trade_id")
    offer_id = entry.get("steam_offer_id")
    status_name = str(entry.get("steam_offer_status") or "")
    asset_id = entry.get("asset_id")
    if not (trade_id and offer_id and asset_id):
        return
    if status_name not in CSFLOAT_REPORTABLE_OFFER_STATUSES:
        return
    if entry.get("csfloat_trade_failed_notified_at"):
        return
    sent_at = _parse_iso_datetime(entry.get("sent_at"))
    if sent_at is not None and (datetime.now() - sent_at).total_seconds() > CSFLOAT_OFFER_REPORT_MAX_AGE_SEC:
        return

    linked = bool(entry.get("csfloat_offer_linked"))
    if not linked:
        linked = await report_csfloat_new_offer(
            session, csfloat_api_key, offer_id, [asset_id], entry.get("buyer_id")
        )
        if linked:
            linked_at = datetime.now().isoformat(timespec="seconds")
            entry = {**entry, "csfloat_offer_linked": True, "csfloat_offer_linked_at": linked_at}
            upsert_seller_pending_verification({
                "trade_id": str(trade_id),
                "csfloat_offer_linked": True,
                "csfloat_offer_linked_at": linked_at,
            })
    if not linked:
        return
    if entry.get("csfloat_reported_offer_status") == status_name:
        return
    if await report_csfloat_offer_state(session, csfloat_api_key, entry):
        upsert_seller_pending_verification({
            "trade_id": str(trade_id),
            "csfloat_reported_offer_status": status_name,
            "csfloat_offer_state_reported_at": datetime.now().isoformat(timespec="seconds"),
        })


async def handle_accepted_seller_offer(session, csfloat_api_key, trade_id, item_name,
                                       sale_price_text, asset_id, entry):
    trade_id_str = str(trade_id)
    now_iso = datetime.now().isoformat(timespec="seconds")
    if entry.get("csfloat_trade_failed_notified_at"):
        return
    if session is None or not csfloat_api_key:
        try:
            await report_csfloat_withdrawal(
                trade_id, item_name, sale_price_text, asset_id,
                sale_time=_parse_iso_datetime(entry.get("sent_at")),
                listing_time=_parse_iso_datetime(entry.get("listing_time")),
            )
        except Exception as e:
            logger.warning(f"Withdrawal report failed for trade {trade_id}: {e}")
        return

    csfloat_trade = await get_csfloat_trade(session, csfloat_api_key, trade_id_str)
    if csfloat_trade is None:
        upsert_seller_pending_verification({
            "trade_id": trade_id_str,
            "withdrawal_report_pending": True,
            "note": "Не удалось проверить статус трейда на CSFloat",
        })
        return

    trade_state = str(csfloat_trade.get("state") or "unknown")
    contract = csfloat_trade.get("contract") or {}
    contract_state = str(contract.get("state") or "unknown")
    if (trade_state.lower() in CSFLOAT_FAILED_TRADE_STATES
            or contract_state.lower() in CSFLOAT_FAILED_TRADE_STATES):
        logger.warning(
            f"Trade {trade_id_str}: Steam offer accepted, but CSFloat trade is "
            f"{trade_state}/{contract_state}"
        )
        first_skip = _mark_withdrawal_skipped(
            trade_id_str, item_name, sale_price_text, asset_id,
            f"csfloat trade {trade_state}/{contract_state}",
        )
        if first_skip or not entry.get("csfloat_trade_failed_notified_at"):
            lines = [
                "⚠️ <b>CSFloat trade failed, but Steam offer accepted</b>",
                "",
                _tg_field("📦 Item", item_name),
                _tg_field("🔗 Trade", trade_id_str, mono=True),
                _tg_field("🛒 Steam offer", entry.get("steam_offer_id") or "unknown", mono=True),
                _tg_field("🏷️ Price", sale_price_text),
                _tg_field("📄 CSFloat", f"{trade_state} / {contract_state}"),
                "",
                "Item was delivered in Steam, but CSFloat marked the trade failed. "
                "Probably the offer wasn't linked in time — check with CSFloat support.",
            ]
            await send_telegram_notification("\n".join(lines), parse_mode="HTML")
        upsert_seller_pending_verification({
            "trade_id": trade_id_str,
            "csfloat_trade_state": trade_state,
            "csfloat_trade_failed_notified_at": now_iso,
            "csfloat_withdrawal_handled_at": now_iso,
            "withdrawal_report_pending": False,
            "note": f"CSFloat трейд {trade_state}/{contract_state}, но Steam-оффер принят",
        })
        return

    try:
        await report_csfloat_withdrawal(
            trade_id, item_name, sale_price_text, asset_id,
            sale_time=_parse_iso_datetime(entry.get("sent_at")),
            listing_time=_parse_iso_datetime(entry.get("listing_time")),
        )
    except Exception as e:
        logger.warning(f"Withdrawal report failed for trade {trade_id}: {e}")
        upsert_seller_pending_verification({
            "trade_id": trade_id_str,
            "csfloat_trade_state": trade_state,
            "withdrawal_report_pending": True,
            "note": "Ошибка отчёта о продаже; повтор при следующем синке",
        })
        return
    upsert_seller_pending_verification({
        "trade_id": trade_id_str,
        "csfloat_trade_state": trade_state,
        "csfloat_withdrawal_handled_at": now_iso,
        "withdrawal_report_pending": False,
    })


def load_buyer_purchases_log():
    if not BUYER_PURCHASES_LOG_FILE.is_file():
        return []
    try:
        with BUYER_PURCHASES_LOG_FILE.open("r", encoding="utf-8") as f:
            entries = json.load(f)
        return entries if isinstance(entries, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def upsert_buyer_purchase(entry: dict):
    entries = load_buyer_purchases_log()
    trade_id = str(entry.get("trade_id"))
    for index, old in enumerate(entries):
        if isinstance(old, dict) and str(old.get("trade_id")) == trade_id:
            entries[index] = {**old, **entry}
            break
    else:
        entries.append(entry)
    _atomic_write_json(BUYER_PURCHASES_LOG_FILE, entries, ensure_ascii=False)


# =============================================================================
# STEAM TRADE OFFER — ОТПРАВКА (БЕЗ ПОДТВЕРЖДЕНИЯ)
# =============================================================================

def csfloat_steam_offer_message(csfloat_trade_id) -> str:
    return f"CSFloat Trade Offer Ref #{csfloat_trade_id}"


def install_steam_mobileconf_throttle(client: SteamGuardMixin):
    """Только соблюдает минимальный интервал между вызовами, без повторов при 429."""
    lock = asyncio.Lock()
    last_call = 0.0
    orig = client.get_confirmations

    async def throttled(*args, **kwargs):
        nonlocal last_call
        async with lock:
            elapsed = time.monotonic() - last_call
            if elapsed < STEAM_MOBILECONF_MIN_INTERVAL_SEC:
                await asyncio.sleep(with_jitter(STEAM_MOBILECONF_MIN_INTERVAL_SEC - elapsed))
            result = await orig(*args, **kwargs)
            last_call = time.monotonic()
            return result

    client.get_confirmations = throttled


def _parse_trade_url(trade_url: str):
    """Возвращает (partner_id64, token) из trade URL или (None, None)."""
    try:
        parsed = urlparse(trade_url)
        params = parse_qs(parsed.query)
        partner = params.get('partner', [None])[0]
        token = params.get('token', [None])[0]
        if partner:
            return int(partner) + 76561197960265728, token
    except Exception:
        pass
    return None, None


async def send_steam_trade(
    client: SteamClient,
    trade_id,
    buyer_steam_id=None,
    trade_url=None,
    asset_id=None,
    trade_token=None,
):
    """
    Только создаёт Steam trade offer, НЕ подтверждает.
    Возвращает offer_id (int) или False.
    """
    try:
        asset_id_int = int(asset_id)
    except (TypeError, ValueError):
        logger.warning(f"Trade {trade_id}: некорректный asset_id={asset_id}")
        return False

    try:
        inv_result = await steam_api_call(lambda: client.get_inventory(AppContext.CS2), client=client)
        my_inv = inv_result[0] if (isinstance(inv_result, (tuple, list)) and inv_result) else []
    except SteamRateLimited:
        raise
    except Exception as e:
        logger.warning(f"Trade {trade_id}: ошибка загрузки инвентаря: {e}")
        return False

    item_to_give = next((it for it in my_inv if it.asset_id == asset_id_int), None)
    if not item_to_give:
        logger.warning(f"Trade {trade_id}: предмет с asset_id {asset_id} не найден")
        return False

    message = csfloat_steam_offer_message(trade_id)

    if trade_url:
        target_steam_id, final_token = _parse_trade_url(trade_url)
        if not target_steam_id:
            logger.warning(f"Trade {trade_id}: не удалось извлечь partner_id из trade_url")
            return False
    elif buyer_steam_id:
        target_steam_id = int(buyer_steam_id)
        final_token = trade_token
    else:
        logger.warning(f"Trade {trade_id}: нет buyer_steam_id или trade_url")
        return False

    for attempt in range(1, SEND_TRADE_MAX_RETRIES + 1):
        try:
            kwargs = {
                "to_give": [item_to_give],
                "to_receive": [],
                "message": message,
                "confirm": False,
            }
            if final_token:
                kwargs["token"] = final_token

            offer_id = await steam_api_call(lambda: client.make_trade_offer(target_steam_id, **kwargs), client=client)
            if offer_id:
                logger.info(f"Trade {trade_id}: оффер {offer_id} создан")
                return offer_id
            logger.warning(f"Trade {trade_id}: make_trade_offer вернул None/False")
            return False
        except aiohttp.ClientResponseError as http_err:
            if http_err.status == 429:
                _set_steam_backoff()
                logger.warning(f"Trade {trade_id}: Steam rate limited; cooldown {STEAM_RATE_LIMIT_BACKOFF_SEC}s")
                raise SteamRateLimited(f"Steam rate limited on trade {trade_id}") from http_err
            elif http_err.status == 500 and attempt < SEND_TRADE_MAX_RETRIES:
                logger.warning(f"Trade {trade_id}: 500, повтор через {SEND_TRADE_RETRY_DELAY_SEC} сек")
                await asyncio.sleep(with_jitter(SEND_TRADE_RETRY_DELAY_SEC))
                continue
            else:
                logger.warning(f"Trade {trade_id}: HTTP {http_err.status} – {http_err}")
                return False
        except SteamRateLimited:
            raise
        except Exception as e:
            logger.warning(f"Trade {trade_id}: ошибка отправки: {e}")
            if attempt < SEND_TRADE_MAX_RETRIES:
                await asyncio.sleep(with_jitter(SEND_TRADE_RETRY_DELAY_SEC))
                continue
            return False
    return False


async def send_steam_trade_limited(client: SteamClient, *, sends_this_pass: int, **kwargs):
    if sends_this_pass >= MAX_STEAM_SENDS_PER_PASS:
        trade_id = kwargs.get("trade_id", "?")
        logger.info(f"Trade {trade_id}: лимит отправок за проход исчерпан, отложено")
        return None, sends_this_pass, True

    offer_id = await send_steam_trade(client, **kwargs)
    if offer_id:
        sends_this_pass += 1
        await asyncio.sleep(with_jitter(STEAM_SEND_COOLDOWN_SEC))
    return offer_id, sends_this_pass, False


async def confirm_offers_via_asf(expected_count=None, max_retries=3, retry_delay=30):
    bot_name = ASF_BOT_NAME
    if not bot_name:
        async with aiohttp.ClientSession() as session:
            try:
                async with session.get(
                    f"{ASF_API_URL}/Api/Bot/ASF",
                    headers={"Authentication": ASF_PASSWORD}
                ) as response:
                    response.raise_for_status()
                    bots = await response.json()
                    if not bots.get("result"):
                        logger.warning("No active bots found in ASF; set bot_name in asf.json")
                        return False
                    bot_name = next(iter(bots["result"]))
            except Exception as e:
                logger.warning(f"ASF bot lookup failed: {e}")
                return False

    needed = expected_count if expected_count else 1
    for attempt in range(1, max_retries + 1):
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"{ASF_API_URL}/Api/Command",
                    json={"Command": f"2faok {bot_name}", "Bot": bot_name},
                    headers={"Authentication": ASF_PASSWORD}
                ) as response:
                    if response.status == 429 and attempt < max_retries:
                        await asyncio.sleep(with_jitter(retry_delay * 2))
                        continue
                    response.raise_for_status()
                    data = await response.json()
                    if not (data.get("Success") or data.get("success")):
                        raise RuntimeError(data.get("Message") or data.get("message") or "ASF command failed")
                    result = data.get("Result", "")
                    match = re.search(r"Successfully handled (\d+) confirmations", str(result))
                    handled = int(match.group(1)) if match else 0
                    if handled >= 1:
                        logger.info(
                            f"ASF confirmed {handled} confirmation(s) "
                            f"(tracked as CONFIRMATION_NEED: {needed})"
                        )
                        return True
                    if attempt < max_retries:
                        logger.warning(
                            f"ASF handled 0 confirmations (attempt {attempt}/{max_retries}); retrying"
                        )
                        await asyncio.sleep(with_jitter(retry_delay))
                        continue
                    logger.info(
                        f"ASF handled 0 confirmations; nothing left to confirm "
                        f"(tracked as CONFIRMATION_NEED: {needed})"
                    )
                    return True
        except Exception as e:
            logger.warning(f"ASF confirmation failed (attempt {attempt}/{max_retries}): {e}")
        if attempt < max_retries:
            await asyncio.sleep(with_jitter(retry_delay))
    return False


async def confirm_pending_offers_and_sync(client, offer_cache: SteamOfferCache, session, csfloat_api_key):
    """Подтверждает зависшие CONFIRMATION_NEED офферы через ASF и синкает их статус."""
    pending_all = load_seller_pending_verification_log()
    now = datetime.now()
    pending_entries_to_confirm = []
    offers_to_confirm = []
    for entry in pending_all:
        if not isinstance(entry, dict):
            continue
        if entry.get("steam_offer_status") != "CONFIRMATION_NEED" or not entry.get("steam_offer_id"):
            continue
        sent_at = _parse_iso_datetime(entry.get("sent_at"))
        if sent_at is not None and (now - sent_at).total_seconds() > SELLER_SYNC_LOOKBACK_DAYS * 86400:
            continue
        if sent_at is not None and (now - sent_at).total_seconds() > ASF_CONFIRM_MAX_AGE_SEC:
            continue
        oid = entry["steam_offer_id"]
        pending_entries_to_confirm.append(entry)
        if oid not in offers_to_confirm:
            offers_to_confirm.append(oid)

    if not offers_to_confirm:
        return
    logger.info(f"Confirming {len(offers_to_confirm)} Steam offer(s) through ASF...")
    if await confirm_offers_via_asf(expected_count=len(offers_to_confirm)):
        for entry in pending_entries_to_confirm:
            try:
                await seller_pending_should_hold_without_resend(
                    client, _synthetic_trade_from_pending_entry(entry), entry, offer_cache,
                    session=session, csfloat_api_key=csfloat_api_key,
                )
            except Exception as e:
                logger.warning(
                    f"Post-ASF status sync failed for trade {entry.get('trade_id')}: {e}"
                )


# =============================================================================
# ГЛАВНЫЙ ЦИКЛ ПРОВЕРКИ CSFloat ТРЕЙДОВ
# =============================================================================

async def check_actionable_trades(session, csfloat_api_key, client: SteamGuardMixin, processed_trades):
    offer_cache = SteamOfferCache(client)
    await refresh_all_seller_pending_verification_from_steam(
        client, offer_cache, session=session, csfloat_api_key=csfloat_api_key
    )
    await confirm_pending_offers_and_sync(client, offer_cache, session, csfloat_api_key)

    user_info = await get_user_info(session, csfloat_api_key)
    if not user_info:
        logger.warning(
            f"CSFloat user info unavailable; skipping trade pass, retry in {CHECK_INTERVAL_MINUTES} min."
        )
        return
    if user_info.get('actionable_trades', 0) == 0:
        logger.info(f"No actionable trades. Waiting {CHECK_INTERVAL_MINUTES} min.")
        return

    logger.info("Actionable trades found, fetching trade details...")
    trades_info = await get_trades(session, csfloat_api_key)
    if not isinstance(trades_info, dict):
        return
    trades_list = trades_info.get('trades', [])
    if not isinstance(trades_list, list):
        return

    seller_pending_by_id = load_seller_pending_by_trade_id()
    seller_pending_csfloat_ids = set(seller_pending_by_id.keys())

    stats = {"total": 0, "seller_sent": 0, "seller_waiting_verified": 0, "failed": 0, "deferred": 0, "skipped_429": 0}
    sends_this_pass = 0
    consecutive_429_errors = 0
    my_steam_id64 = int(client.steam_id)


    for trade in trades_list:
        if not isinstance(trade, dict):
            continue
        if consecutive_429_errors >= MAX_429_ERRORS_PER_PASS:
            stats["skipped_429"] += 1
            continue

        stats["total"] += 1
        trade_id = trade.get('id')
        seller_id = trade.get('seller_id')
        buyer_id = trade.get('buyer_id')
        asset_id = trade.get('contract', {}).get('item', {}).get('asset_id')
        item_name, sale_price = _extract_item_name_and_price(trade)
        trade_token = trade.get('trade_token')
        trade_url = trade.get('trade_url')
        trade_state = trade.get('state')

        if trade_state == "verified":
            try:
                is_our_sale = int(seller_id) == my_steam_id64 and int(buyer_id) != my_steam_id64
            except (TypeError, ValueError):
                is_our_sale = False
            if is_our_sale:
                try:
                    sale_time = _parse_iso_datetime(
                        trade.get("accepted_at") or trade.get("created_at")
                    )
                    await report_csfloat_withdrawal(
                        trade_id, item_name, sale_price, asset_id, sale_time=sale_time,
                        listing_time=_trade_listing_time(trade),
                    )
                except Exception as e:
                    logger.warning(f"Withdrawal report failed for trade {trade_id}: {e}")
            _mark_processed(processed_trades, trade_id)
            remove_seller_pending_verification(trade_id)
            continue

        if not (trade_id and seller_id and buyer_id and asset_id):
            continue

        try:
            sid = int(seller_id)
            bid = int(buyer_id)
        except (TypeError, ValueError):
            continue

        pending_entry = seller_pending_by_id.get(str(trade_id))
        resend_attempts = 0
        if pending_entry and my_steam_id64 == sid and my_steam_id64 != bid:
            pending_status = str(pending_entry.get("steam_offer_status") or "")
            offer_alive = bool(pending_entry.get("steam_offer_id")) and pending_status not in TERMINAL_STEAM_OFFER_STATUSES
            if offer_alive:
                _mark_processed(processed_trades, trade_id)
                stats["seller_waiting_verified"] += 1
                continue
            resend_attempts = int(pending_entry.get("resend_attempts") or 0)
            if resend_attempts >= MAX_SELLER_RESEND_ATTEMPTS:
                logger.warning(
                    f"Trade {trade_id}: Steam offer {pending_entry.get('steam_offer_id')} "
                    f"is {pending_status or 'unknown'}; resend limit reached"
                )
                _mark_processed(processed_trades, trade_id)
                stats["seller_waiting_verified"] += 1
                continue
            resend_attempts += 1
            logger.warning(
                f"Trade {trade_id}: Steam offer {pending_entry.get('steam_offer_id')} "
                f"is {pending_status or 'unknown'}; resending ({resend_attempts}/{MAX_SELLER_RESEND_ATTEMPTS})"
            )
            processed_trades.pop(str(trade_id), None)

        if str(trade_id) in processed_trades:
            if my_steam_id64 == bid and my_steam_id64 != sid:
                processed_trades.pop(str(trade_id), None)
            if str(trade_id) not in seller_pending_csfloat_ids:
                continue
            processed_trades.pop(str(trade_id), None)

        if my_steam_id64 == bid and my_steam_id64 != sid:
            previous = next(
                (entry for entry in load_buyer_purchases_log()
                 if isinstance(entry, dict) and str(entry.get("trade_id")) == str(trade_id)),
                None,
            )
            previous_state = previous.get("csfloat_state") if previous else None
            if previous_state != trade_state:
                if previous_state is None:
                    logger.info(f"Purchased item: {item_name} ({sale_price}), trade {trade_id}, state={trade_state}")
                else:
                    logger.info(f"Buyer trade {trade_id} status changed: {previous_state} -> {trade_state}")
            upsert_buyer_purchase({
                "trade_id": str(trade_id),
                "item_name": item_name,
                "sale_price": sale_price,
                "asset_id": str(asset_id),
                "seller_id": str(seller_id),
                "csfloat_state": trade_state or "unknown",
                "last_checked_at": datetime.now().isoformat(timespec="seconds"),
            })
            processed_trades.pop(str(trade_id), None)
            continue

        if my_steam_id64 != sid:
            continue

        # Мы продавец
        send_success = False
        sent_offer_id = None
        sent_offer_status = "CONFIRMATION_NEED"

        if not trade.get("accepted_at"):
            logger.info(f"Accepting CSFloat trade {trade_id} ({item_name}, {sale_price})...")
            if not await accept_trade(session, csfloat_api_key, str(trade_id), trade_token):
                stats["failed"] += 1
                continue

        try:
            existing_offer_id, existing_offer_status = await detect_existing_sent_offer_for_trade(client, bid, int(asset_id), offer_cache)
        except Exception:
            existing_offer_id, existing_offer_status = None, None

        if existing_offer_id:
            send_success = True
            sent_offer_id = int(existing_offer_id)
            sent_offer_status = (
                existing_offer_status.name if existing_offer_status else "CONFIRMATION_NEED"
            )
        else:
            logger.info(f"Trade {trade_id} уже принято. Отправка '{item_name}' за {sale_price}.")
            try:
                offer_id, sends_this_pass, deferred = await send_steam_trade_limited(
                    client, sends_this_pass=sends_this_pass,
                    trade_id=str(trade_id), buyer_steam_id=bid,
                    asset_id=int(asset_id), trade_token=trade_token, trade_url=trade_url
                )
            except SteamRateLimited as e:
                consecutive_429_errors += 1
                logger.warning(f"Trade {trade_id}: Steam 429 ({e}); пропускаем оставшиеся трейды прохода")
                continue
            except aiohttp.ClientResponseError as e:
                if e.status == 429:
                    consecutive_429_errors += 1
                continue

            if deferred:
                stats["deferred"] += 1
                continue

            if offer_id:
                send_success = True
                sent_offer_id = int(offer_id)
                logger.info(f"Trade {trade_id}: отправка подтверждена для '{item_name}' за {sale_price}.")
                finance_state = _load_steam_finance_state()
                already_reported = str(trade_id) in (finance_state.get("reported_withdrawals") or {})
                if not already_reported:
                    listing_time = _trade_listing_time(trade)
                    sold_at = _parse_iso_datetime(trade.get("created_at") or trade.get("accepted_at"))
                    message_lines = [
                        "💸 <b>CSFloat sale sent</b>",
                        "",
                        _tg_field("🔗 Trade", trade_id, mono=True),
                        _tg_field("📦 Item", item_name),
                        _tg_field("🏷️ Price", sale_price),
                    ]
                    on_sale_text = _listing_on_sale_text(listing_time, sold_at)
                    if on_sale_text:
                        message_lines.append(_tg_field("⏳ Time on sale", on_sale_text))
                    details, finance_state, matched_buyer, purchase_key = _steam_purchase_report_lines(
                        sale_price, asset_id, item_name=item_name, sale_time=sold_at,
                        trade_id=trade_id,
                    )
                    if details:
                        message_lines.extend(details)
                    await send_telegram_notification("\n".join(message_lines), parse_mode="HTML")
                    sale_time = _parse_iso_datetime(
                        trade.get("accepted_at") or trade.get("created_at")
                    )
                    cost_amount = None
                    cost_currency = None
                    cost_source = None
                    if matched_buyer:
                        cost_amount, cost_currency = _parse_price_text(matched_buyer.get("sale_price"))
                        cost_currency = (cost_currency or "").upper() or None
                        cost_source = "csfloat"
                    elif purchase_key:
                        purchase = (finance_state.get("purchases") or {}).get(purchase_key) or {}
                        steam_paid = int(purchase.get("paid") or 0) / 100
                        if steam_paid > 0:
                            cost_amount = steam_paid
                            cost_currency = (purchase.get("currency") or "USD").upper()
                            cost_source = "steam"
                    _mark_withdrawal_reported(
                        finance_state, trade_id, item_name, sale_price, asset_id, sale_time,
                        cost_amount=cost_amount, cost_currency=cost_currency,
                        cost_source=cost_source, purchase_key=purchase_key,
                    )
                    if matched_buyer:
                        _mark_csfloat_purchase_sold(matched_buyer, trade_id)
            else:
                try:
                    existing_offer_id, existing_offer_status = await detect_existing_sent_offer_for_trade(
                        client, bid, int(asset_id)
                    )
                except Exception:
                    existing_offer_id, existing_offer_status = None, None
                if existing_offer_id:
                    send_success = True
                    sent_offer_id = int(existing_offer_id)
                    sent_offer_status = (
                        existing_offer_status.name if existing_offer_status else "CONFIRMATION_NEED"
                    )
        if send_success:
            _mark_processed(processed_trades, trade_id)
            stats["seller_sent"] += 1
            now_iso = datetime.now().isoformat(timespec="seconds")
            pending_entry = {
                "trade_id": str(trade_id), "item_name": item_name, "sale_price": sale_price,
                "asset_id": str(asset_id), "buyer_id": str(buyer_id),
                "steam_offer_id": sent_offer_id,
                "sent_at": now_iso,
                "listing_time": trade.get("contract", {}).get("created_at"),
                "csfloat_state": trade_state or "unknown",
                "steam_offer_status": sent_offer_status,
                "resend_attempts": resend_attempts,
                "last_checked_at": now_iso,
                "csfloat_offer_linked": False,
                "csfloat_offer_linked_at": None,
                "csfloat_reported_offer_status": None,
                "csfloat_offer_state_reported_at": None,
                "csfloat_trade_state": None,
                "csfloat_trade_failed_notified_at": None,
                "csfloat_withdrawal_handled_at": None,
                "withdrawal_report_pending": False,
                "note": "Оффер создан, требуется подтверждение через ASF",
            }
            upsert_seller_pending_verification(pending_entry)
            await report_pending_entry_to_csfloat(session, csfloat_api_key, pending_entry)
            if sent_offer_status in ("ACCEPTED", "STATE_IN_ESCROW"):
                await handle_accepted_seller_offer(
                    session, csfloat_api_key, trade_id, item_name, sale_price, asset_id, pending_entry,
                )
        else:
            logger.warning(f"Trade {trade_id} не помечен как обработанный — повторная попытка при следующей проверке.")
            if resend_attempts:
                upsert_seller_pending_verification({
                    "trade_id": str(trade_id),
                    "resend_attempts": resend_attempts,
                    "last_checked_at": datetime.now().isoformat(timespec="seconds"),
                })
            stats["failed"] += 1

    await confirm_pending_offers_and_sync(client, offer_cache, session, csfloat_api_key)

    logger.info(
        f"Trade pass summary: total={stats['total']}, sent={stats['seller_sent']}, "
        f"waiting_verified={stats['seller_waiting_verified']}, "
        f"deferred={stats['deferred']}, skipped_429={stats['skipped_429']}, "
        f"failed={stats['failed']}"
    )


# =============================================================================
# MAIN
# =============================================================================

async def _startup_login(client) -> bool:
    """Авторизация на старте с ретраями, чтобы временный сбой не ронял бота."""
    delay = 60
    failures = 0
    while True:
        try:
            if COOKIE_FILE.is_file():
                try:
                    with COOKIE_FILE.open("r", encoding="utf-8") as f:
                        cookies = json.load(f)
                    await restore_from_cookies(cookies, client)
                except (OSError, ValueError, json.JSONDecodeError):
                    await client.login()
            else:
                await client.login()
            logger.info("Steam login OK.")
            return True
        except Exception as e:
            failures += 1
            logger.warning(f"Steam login failed ({failures}): {e}. Повтор через {int(delay)} сек.")
            if failures == 3:
                await send_telegram_notification(
                    "🚨 <b>Steam login failed 3 times</b>\n"
                    "Check credentials / cookies. Bot keeps retrying.",
                    parse_mode="HTML",
                )
            await asyncio.sleep(with_jitter(delay))
            delay = min(delay * 2, 30 * 60)


async def main():
    try:
        config = load_steam_config()
        csfloat_api_key = config['csfloat_api_key']
        steam_api_key = config['steam_api_key']
        steam_id = int(config['steam_id64'])
        steam_login = config['steam_login']
        steam_password = config['steam_password']
        shared_secret = config['shared_secret']
        identity_secret = config['identity_secret']
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as e:
        logger.error(f"Не удалось загрузить steam.json: {e}. Проверь файл конфигурации.")
        return

    class MySteamClient(SteamClient, SteamWebApiMixin, SteamGuardMixin):
        pass

    client = MySteamClient(
        steam_id=steam_id,
        username=steam_login,
        password=steam_password,
        shared_secret=shared_secret,
        identity_secret=identity_secret,
        api_key=steam_api_key,
        user_agent=USER_AGENT,
    )

    # install_steam_mobileconf_throttle(client)  # больше не нужно, т.к. подтверждения идут через ASF

    await _startup_login(client)

    processed_trades = load_processed_trades()

    ensure_reporting_baseline()

    await send_telegram_notification("🚀 <b>Auto-Trade bot started</b>", parse_mode="HTML")

    try:
        finance_sync_pending = not await sync_steam_finance(client)
    except Exception as e:
        finance_sync_pending = True
        logger.warning(f"Initial Steam finance sync failed: {e}")

    ensure_finance_ledger()

    try:
        await maybe_send_scheduled_reports()
    except Exception as e:
        logger.warning(f"Scheduled reports check failed: {e}")

    async with aiohttp.ClientSession() as session:
        cycle = 0
        try:
            while True:
                cycle += 1
                try:
                    await check_actionable_trades(session, csfloat_api_key, client, processed_trades)
                    save_processed_trades(processed_trades)
                except Exception as e:
                    logger.error(f"Trade pass failed; bot will retry after {CHECK_INTERVAL_MINUTES} min: {e}")
                if cycle % STEAM_FINANCE_SYNC_EVERY_N_CYCLES == 0 or finance_sync_pending:
                    try:
                        finance_sync_pending = not await sync_steam_finance(client)
                    except Exception as e:
                        finance_sync_pending = True
                        logger.warning(f"Steam finance sync failed: {e}")
                try:
                    await maybe_send_scheduled_reports()
                except Exception as e:
                    logger.warning(f"Scheduled reports check failed: {e}")
                try:
                    prune_old_logs()
                except Exception as e:
                    logger.warning(f"Log cleanup failed: {e}")
                await asyncio.sleep(max(
                    0,
                    CHECK_INTERVAL_MINUTES * 60
                    + random.uniform(-CHECK_INTERVAL_JITTER_SEC, CHECK_INTERVAL_JITTER_SEC),
                ))
        finally:
            _save_steam_cookies(client)
            await client.session.close()


if __name__ == "__main__":
    asyncio.run(main())
