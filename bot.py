"""Основной файл Telegram бота для поиска и загрузки фильмов."""
import asyncio
import logging
import re
import signal
from functools import partial
from io import BytesIO
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, urlsplit
from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.filters import Command
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
    TelegramObject, Update, InlineQuery,
    InlineQueryResultArticle, InputTextMessageContent
)
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.utils.chat_action import ChatActionSender

from config import (
    TELEGRAM_BOT_TOKEN, validate_config, ALLOWED_USER_IDS, WEBHOOK_URL,
    PROXY_URL, LOG_LEVEL,
    DOWNLOAD_STATION_FOLDER_1080, DOWNLOAD_STATION_FOLDER_2160,
    DOWNLOAD_STATION_FOLDER_SERIAL,
)
from orchestrator_client import OrchestratorClient, OrchestratorError
from rutracker_mcp_client import RutrackerMCPClient, RutrackerMCPError
from kinopub_client import KinopubSearchClient
from synology_client import SynologyDownloadClient
from utils import extract_resolution

# Настройка логирования
logging.basicConfig(
    level=LOG_LEVEL,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
# aiogram шлёт chat action каждые 5 секунд во время долгого ожидания —
# при DEBUG эти строки забивают лог, держим её на WARNING.
logging.getLogger('aiogram.utils.chat_action').setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


class AccessControlMiddleware(BaseMiddleware):
    """Middleware для проверки доступа пользователей."""
    
    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any]
    ) -> Any:
        # Если список разрешенных пользователей пуст, разрешаем всем
        if not ALLOWED_USER_IDS:
            return await handler(event, data)
        
        # Получаем user_id из события
        user_id = None
        if isinstance(event, Message):
            user_id = event.from_user.id if event.from_user else None
        elif isinstance(event, CallbackQuery):
            user_id = event.from_user.id if event.from_user else None
        
        # Если user_id не найден или пользователь не в списке разрешенных
        if user_id is None or user_id not in ALLOWED_USER_IDS:
            if isinstance(event, Message):
                await event.answer("❌ У вас нет доступа к этому боту.")
            elif isinstance(event, CallbackQuery):
                await event.answer("❌ У вас нет доступа к этому боту.", show_alert=True)
            return
        
        # Разрешаем обработку
        return await handler(event, data)


# Инициализация бота и диспетчера
_session = AiohttpSession(proxy=PROXY_URL) if PROXY_URL else None
bot = Bot(token=TELEGRAM_BOT_TOKEN, session=_session) if _session else Bot(token=TELEGRAM_BOT_TOKEN)
storage = MemoryStorage()
dp = Dispatcher(storage=storage)

# Регистрируем middleware для проверки доступа
dp.message.middleware(AccessControlMiddleware())
dp.callback_query.middleware(AccessControlMiddleware())

# Инициализация клиентов
orchestrator_client = OrchestratorClient()
rutracker_mcp_client = RutrackerMCPClient()
kinopub_client = KinopubSearchClient()
synology_client = SynologyDownloadClient()

# Инициализация монитора задач (будет создан после инициализации bot)
task_monitor = None

# Сильные ссылки на фоновые задачи обработки webhook-апдейтов,
# чтобы их не собрал сборщик мусора до завершения.
_background_tasks: set[asyncio.Task] = set()

# Кэш типа контента (movie/serial/documovie) по нормализованному тексту запроса
# (normalized_query -> type)
content_type_cache = {}

# Кэш ID кинопаба по нормализованному тексту запроса (normalized_query -> kinopub_id)
kinopub_id_cache = {}

# Кэш года из Kinopub по нормализованному тексту запроса (normalized_query -> year)
kinopub_year_cache = {}

# Контекст активного уточняющего диалога (user_id -> {session_id, options, kinopub_id})
clarify_cache = {}

# Подтверждение загрузки: ждём, пока пользователь нажмёт «Скачать»
# (user_id -> {"picks": list[dict]})
confirm_cache = {}

# Торрент/magnet, присланный пользователем напрямую: ждём, пока он выберет папку
# (user_id -> {"kind": "file"|"magnet", "name": str, "data": bytes | "magnet": str})
pending_torrent_cache = {}

# Хранилище для мониторинга задач загрузки
# (task_id -> {'user_id': int, 'title': str, 'size': str, 'message_id': int})
task_monitor_storage = {}


class TaskMonitor:
    """Класс для мониторинга статуса задач загрузки."""
    
    def __init__(self, bot: Bot, synology_client: SynologyDownloadClient):
        self.bot = bot
        self.synology_client = synology_client
        self.monitoring_tasks = {}  # task_id -> asyncio.Task

    async def _edit_message_safe(
        self, chat_id: int, message_id: int, text: str, reply_markup=None, *, has_photo: bool = False
    ):
        try:
            if has_photo:
                await self.bot.edit_message_caption(
                    chat_id=chat_id, message_id=message_id, caption=text, reply_markup=reply_markup
                )
            else:
                await self.bot.edit_message_text(
                    chat_id=chat_id, message_id=message_id, text=text, reply_markup=reply_markup
                )
        except Exception as e:
            logger.warning(f"Ошибка при редактировании сообщения {message_id}: {e}")
            try:
                await self.bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup)
            except Exception:
                pass

    async def start_monitoring(
        self,
        task_id: str,
        user_id: int,
        title: str,
        size: str,
        message_id: int,
        has_photo: bool = False,
    ):
        """
        Начинает мониторинг задачи загрузки.
        
        Args:
            task_id: ID задачи в Download Station
            user_id: ID пользователя Telegram
            title: Название фильма/торрента
            size: Размер файла
            message_id: ID сообщения для редактирования
            has_photo: True, если сообщение с постером (редактировать caption)
        """
        # Сохраняем информацию о задаче
        task_monitor_storage[task_id] = {
            'user_id': user_id,
            'title': title,
            'size': size,
            'message_id': message_id,
            'has_photo': has_photo,
        }
        
        # Запускаем задачу мониторинга
        if task_id not in self.monitoring_tasks:
            self.monitoring_tasks[task_id] = asyncio.create_task(
                self._monitor_task(task_id)
            )
            logger.info(f"Начат мониторинг задачи {task_id} для пользователя {user_id}")
    
    async def _monitor_task(self, task_id: str):
        """Внутренний метод для мониторинга задачи."""
        task_info = task_monitor_storage.get(task_id)
        if not task_info:
            logger.warning(f"Информация о задаче {task_id} не найдена")
            return
        
        user_id = task_info['user_id']
        title = task_info['title']
        size = task_info['size']
        message_id = task_info['message_id']
        has_photo = task_info.get('has_photo', False)
        
        check_interval = 1 * 60  # По умолчанию 1 минута
        
        logger.info(f"Начало мониторинга задачи {task_id}, первая проверка через 10 секунд")
        
        # Небольшая задержка перед первой проверкой, чтобы задача успела появиться в системе
        await asyncio.sleep(10)  # 10 секунд задержка перед первой проверкой
        
        iteration = 0
        while task_id in task_monitor_storage:
            iteration += 1
            try:
                logger.info(f"Проверка #{iteration} статуса задачи {task_id}")
                # Получаем статус задачи через to_thread, чтобы блокирующий
                # HTTP-запрос к Synology не тормозил event loop aiogram
                status_info = await asyncio.to_thread(
                    self.synology_client.get_task_status, task_id
                )
                
                if not status_info:
                    # Если не удалось получить статус, возможно задача удалена из Download Station
                    # Удаляем из мониторинга и прекращаем следить
                    logger.warning(f"Задача {task_id} не найдена в Download Station (проверка #{iteration}), удаляем из мониторинга")
                    
                    # Удаляем задачу из мониторинга
                    if task_id in task_monitor_storage:
                        del task_monitor_storage[task_id]
                    if task_id in self.monitoring_tasks:
                        del self.monitoring_tasks[task_id]
                    
                    logger.info(f"Мониторинг задачи {task_id} прекращен, задача не найдена в Download Station")
                    break
                
                status = status_info.get('status')
                error = status_info.get('error')
                
                if status == 'finished':
                    # Задача завершена - отправляем уведомление
                    try:
                        # Создаем клавиатуру с кнопкой нового поиска
                        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                            InlineKeyboardButton(
                                text="🔍 Начать новый поиск",
                                switch_inline_query_current_chat=""
                            )
                        ]])
                        
                        success_text = (
                            f"✅ Загрузка завершена!\n\n"
                            f"📽️ {title}\n"
                            f"💾 Размер: {size}\n\n"
                            f"🎉 Фильм готов к просмотру!"
                        )
                        
                        await self._edit_message_safe(
                            chat_id=user_id,
                            message_id=message_id,
                            text=success_text,
                            reply_markup=keyboard,
                            has_photo=has_photo,
                        )
                        logger.info(f"Задача {task_id} завершена, уведомление отправлено пользователю {user_id}")
                    except Exception as e:
                        logger.error(f"Ошибка при отправке уведомления о завершении: {e}")
                    
                    # Удаляем задачу из мониторинга
                    if task_id in task_monitor_storage:
                        del task_monitor_storage[task_id]
                    if task_id in self.monitoring_tasks:
                        del self.monitoring_tasks[task_id]
                    break
                
                elif status == 'error':
                    # Ошибка загрузки
                    error_msg = error or "Неизвестная ошибка"
                    try:
                        await self._edit_message_safe(
                            chat_id=user_id,
                            message_id=message_id,
                            text=(
                                f"❌ Ошибка при загрузке\n\n"
                                f"📽️ {title}\n"
                                f"💾 Размер: {size}\n\n"
                                f"⚠️ {error_msg}"
                            ),
                            has_photo=has_photo,
                        )
                        logger.warning(f"Задача {task_id} завершилась с ошибкой: {error_msg}")
                    except Exception as e:
                        logger.error(f"Ошибка при отправке уведомления об ошибке: {e}")
                    
                    # Удаляем задачу из мониторинга
                    if task_id in task_monitor_storage:
                        del task_monitor_storage[task_id]
                    if task_id in self.monitoring_tasks:
                        del self.monitoring_tasks[task_id]
                    break
                
                else:
                    # Все остальные статусы (downloading, waiting, paused и т.д.)
                    # Проверяем через 1 минуту
                    logger.info(f"Задача {task_id} в статусе {status}, проверка через 1 минуту")
                    await asyncio.sleep(check_interval)
                    
            except asyncio.CancelledError:
                logger.info(f"Мониторинг задачи {task_id} отменен")
                break
            except Exception as e:
                logger.error(f"Ошибка при мониторинге задачи {task_id}: {e}", exc_info=True)
                # При ошибке проверяем через 1 минуту
                await asyncio.sleep(check_interval)
        
        logger.info(f"Мониторинг задачи {task_id} завершен")
    
    def stop_monitoring(self, task_id: str):
        """Останавливает мониторинг задачи."""
        if task_id in self.monitoring_tasks:
            self.monitoring_tasks[task_id].cancel()
            del self.monitoring_tasks[task_id]
        if task_id in task_monitor_storage:
            del task_monitor_storage[task_id]

    async def shutdown(self):
        """Отменяет все активные задачи мониторинга и дожидается их завершения."""
        tasks = list(self.monitoring_tasks.values())
        if not tasks:
            return
        logger.info(f"Отмена {len(tasks)} активных задач мониторинга...")
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.monitoring_tasks.clear()
        task_monitor_storage.clear()


class SearchStates(StatesGroup):
    """Состояния FSM для поиска."""
    waiting_for_query = State()


@dp.message(Command("start"))
async def cmd_start(message: Message):
    """Обработчик команды /start."""
    # Создаем клавиатуру с кнопкой для inline поиска
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="🔍 Начать поиск на Kinopub",
            switch_inline_query_current_chat=""
        )
    ]])
    
    await message.answer(
        "Привет! Я бот для поиска и загрузки фильмов.\n\n"
        "Для поиска на Kinopub используйте inline режим:\n"
        "Нажмите кнопку ниже или начните вводить @ваш_бот название фильма\n\n"
        "Или просто отправь название фильма — лучшую раздачу подберёт AI.\n\n"
        "Также можно прислать .torrent файлом или magnet-ссылкой — "
        "спрошу папку и поставлю в очередь Download Station.",
        reply_markup=keyboard
    )


def _normalize(text: str) -> str:
    """Нормализует текст для поиска в кэшах Kinopub."""
    return ' '.join(text.lower().split())


def _clean_title(text: str) -> str:
    """Убирает суффикс типа (' — фильм/сериал') и хвостовой год из текста запроса.

    Год и тип передаются оркестратору отдельными подсказками, поэтому в названии они не
    нужны (и для сериалов год вообще не должен попадать в поиск).
    """
    cleaned = re.sub(
        r'\s*[—\-]\s*(фильм|сериал|документальный)\b.*$', '', text, flags=re.IGNORECASE
    ).strip()
    cleaned = re.sub(r'\s*[\(\[]?(?:19|20)\d{2}[\)\]]?\s*$', '', cleaned).strip()
    return cleaned or text


# Тип Kinopub -> тип для оркестратора (skill различает только фильм/сериал).
_KIND_BY_CONTENT_TYPE = {"movie": "movie", "serial": "series", "documovie": "movie"}


@dp.message(SearchStates.waiting_for_query)
async def process_search_query(message: Message, state: FSMContext):
    """Обработка поискового запроса: подбор лучшей раздачи через AI-оркестратор."""
    raw = (message.text or "").strip()
    await state.clear()

    if not raw:
        await message.answer("Пожалуйста, введите название фильма.")
        return

    normalized = _normalize(raw)
    content_type = content_type_cache.get(normalized)
    kinopub_id = kinopub_id_cache.get(normalized)
    year = kinopub_year_cache.get(normalized)

    kind = _KIND_BY_CONTENT_TYPE.get(content_type) if content_type else None
    title_query = _clean_title(raw)
    # Если года из Kinopub нет — пробуем достать его из текста (для фильмов помогает).
    if year is None:
        m = re.search(r'\b(19|20)\d{2}\b', raw)
        year = int(m.group(0)) if m else None

    search_msg = await message.answer(f"🔎 Ищу лучшую раздачу: {title_query}...")
    await _select_and_present(
        search_msg,
        user_id=message.from_user.id,
        kinopub_id=kinopub_id,
        query=title_query,
        kind=kind,
        year=year,
    )


# --- AI-подбор раздачи: оркестрация ответа и загрузка -----------------------

async def _select_and_present(
    base_message: Message,
    *,
    user_id: int,
    kinopub_id,
    query: str | None = None,
    kind: str | None = None,
    year: int | None = None,
    session_id: str | None = None,
    answer: str | None = None,
):
    """Вызывает оркестратор и показывает результат (ok / clarify / not_found)."""
    try:
        async with ChatActionSender.typing(bot=bot, chat_id=base_message.chat.id):
            res = await orchestrator_client.select(
                query=query, kind=kind, year=year, session_id=session_id, answer=answer
            )
    except OrchestratorError as e:
        clarify_cache.pop(user_id, None)
        if e.session_expired:
            await edit_message_safe(
                base_message, "⚠️ Уточняющий диалог устарел. Отправьте название ещё раз."
            )
        else:
            logger.error("Ошибка оркестратора: %s", e)
            await edit_message_safe(base_message, f"❌ Не удалось подобрать раздачу: {e.detail}")
        return
    await _present_result(base_message, res, user_id=user_id, kinopub_id=kinopub_id)


async def _present_result(base_message: Message, res: dict, *, user_id: int, kinopub_id):
    """Разбирает ответ оркестратора и реагирует на статус."""
    status = res.get("status")

    if status == "clarify":
        options = res.get("options") or []
        if not options or not res.get("session_id"):
            await edit_message_safe(
                base_message, "🤔 Нужно уточнение, но варианты не получены. Попробуйте ещё раз."
            )
            return
        clarify_cache[user_id] = {
            "session_id": res["session_id"],
            "options": options,
            "kinopub_id": kinopub_id,
        }
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=opt[:64], callback_data=f"clarify_{i}")]
                for i, opt in enumerate(options)
            ]
        )
        question = res.get("question") or "Уточните, что именно нужно:"
        await edit_message_safe(base_message, f"❓ {question}", reply_markup=keyboard)
        return

    clarify_cache.pop(user_id, None)

    if status == "not_found":
        await edit_message_safe(
            base_message, f"❌ {res.get('reason') or 'Подходящих раздач не найдено.'}"
        )
        return

    result = res.get("result") or {}
    picks = _extract_picks(result)
    if not picks:
        await edit_message_safe(base_message, "❌ Не удалось определить раздачу для скачивания.")
        return
    await _show_summary_and_confirm(
        base_message, result, picks, user_id=user_id, kinopub_id=kinopub_id
    )


def _extract_picks(result: dict) -> list[dict]:
    """Превращает ответ скилла в список раздач для скачивания."""
    type_ = result.get("type")
    title = result.get("title") or "Раздача"

    if type_ == "series" and result.get("coverage") == "per_season":
        picks = []
        for season_item in result.get("seasons", []):
            sid = season_item.get("id")
            if not sid:
                continue
            season = season_item.get("season")
            picks.append({
                "id": str(sid),
                "title": f"{title} — сезон {season}" if season else title,
                "quality": season_item.get("quality", ""),
                "is_series": True,
            })
        return picks

    pid = result.get("id")
    if not pid:
        return []
    return [{
        "id": str(pid),
        "title": title,
        "quality": result.get("quality", ""),
        "is_series": type_ == "series",
    }]


def _folder_for(pick: dict) -> str:
    """Папка Download Station: сериалы — отдельно, фильмы — по разрешению."""
    if pick["is_series"]:
        return DOWNLOAD_STATION_FOLDER_SERIAL
    if extract_resolution(pick["quality"]) == 2160:
        return DOWNLOAD_STATION_FOLDER_2160
    return DOWNLOAD_STATION_FOLDER_1080


def _format_summary(result: dict, picks: list[dict]) -> str:
    """Человекочитаемое описание выбора AI."""
    reason = result.get("reason") or ""
    if result.get("type") == "series" and result.get("coverage") == "per_season":
        lines = ["✅ Подобрано по сезонам:"]
        for pick in picks:
            quality = f" [{pick['quality']}]" if pick["quality"] else ""
            lines.append(f"• {pick['title']}{quality}")
        if reason:
            lines.append(f"\nℹ️ {reason}")
        return "\n".join(lines)

    pick = picks[0]
    parts = [f"✅ Выбрана раздача:\n📽️ {result.get('title') or pick['title']}"]
    if pick["quality"]:
        parts.append(f"🎞️ {pick['quality']}")
    if result.get("audio"):
        parts.append(f"🔊 {result['audio']}")
    if result.get("size"):
        parts.append(f"💾 {result['size']}")
    if reason:
        parts.append(f"\nℹ️ {reason}")
    return "\n".join(parts)


async def _show_summary_and_confirm(
    base_message: Message, result: dict, picks: list[dict], *, user_id: int, kinopub_id
):
    """Показывает итог выбора (с постером) и просит подтвердить загрузку.

    Сама загрузка стартует только после нажатия «✅ Скачать» (см.
    handle_confirm_download). Так пользователь успевает отменить, если ошибся
    с названием.
    """
    chat_id = base_message.chat.id
    summary = _format_summary(result, picks)
    confirm_cache[user_id] = {"picks": picks}

    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Скачать", callback_data="confirm_dl"),
        InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_dl"),
    ]])

    poster_url = (
        kinopub_client.get_poster_url(kinopub_id, big=True) if kinopub_id else None
    ) or result.get("img")
    if poster_url:
        try:
            await base_message.delete()
        except Exception:
            pass
        try:
            await bot.send_photo(
                chat_id=chat_id, photo=poster_url, caption=summary, reply_markup=keyboard
            )
        except Exception as e:
            logger.warning(f"Не удалось отправить постер: {e}")
            await bot.send_message(chat_id=chat_id, text=summary, reply_markup=keyboard)
    else:
        await edit_message_safe(base_message, summary, reply_markup=keyboard)


async def _enqueue_and_monitor(
    status_msg: Message,
    *,
    title: str,
    folder: str,
    user_id: int,
    adder: Callable[[], Any],
    size: str = "",
    display_title: str | None = None,
):
    """Ставит задачу в Download Station и запускает мониторинг.

    Args:
        status_msg: сообщение бота, которое редактируем под статус.
        title: название для уведомлений мониторинга.
        folder: целевая папка Download Station.
        user_id: ID пользователя Telegram.
        adder: блокирующий вызов, возвращающий task_id (запускается в to_thread).
        size: строка размера/качества для уведомлений (может быть пустой).
        display_title: что показать в сообщении (по умолчанию = title).
    """
    display_title = display_title or title
    try:
        task_id = await asyncio.to_thread(adder)
    except Exception as e:
        logger.error(f"Ошибка добавления в Download Station: {e}", exc_info=True)
        await status_msg.edit_text(f"❌ Ошибка при добавлении в Download Station: {e}")
        return

    if not task_id:
        await status_msg.edit_text(f"❌ Не удалось добавить в Download Station: {display_title}")
        return

    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔍 Начать новый поиск", switch_inline_query_current_chat="")
    ]])
    await status_msg.edit_text(
        f"✅ Добавлено в Download Station:\n"
        f"📽️ {display_title}\n"
        f"📁 {folder}\n\n"
        f"⏳ Слежу за загрузкой...",
        reply_markup=keyboard,
    )

    if task_monitor:
        await task_monitor.start_monitoring(
            task_id=task_id,
            user_id=user_id,
            title=title,
            size=size,
            message_id=status_msg.message_id,
            has_photo=False,
        )
    else:
        logger.warning("TaskMonitor не инициализирован, мониторинг не запущен")


async def _download_one(chat_id: int, pick: dict, user_id: int):
    """Скачивает .torrent через rutracker-mcp и добавляет в Download Station."""
    quality = f" [{pick['quality']}]" if pick["quality"] else ""
    status_msg = await bot.send_message(
        chat_id=chat_id, text=f"⏳ Добавляю в Download Station: {pick['title']}{quality}"
    )

    try:
        torrent_data = await rutracker_mcp_client.download_torrent(pick["id"])
    except RutrackerMCPError as e:
        await status_msg.edit_text(f"❌ Не удалось скачать .torrent: {e}")
        return

    folder = _folder_for(pick)
    await _enqueue_and_monitor(
        status_msg,
        title=pick["title"],
        display_title=f"{pick['title']}{quality}",
        folder=folder,
        user_id=user_id,
        size=pick["quality"],
        adder=partial(synology_client.add_torrent_file, torrent_data, folder, "high"),
    )


@dp.callback_query(F.data.startswith("clarify_"))
async def handle_clarify_choice(callback: CallbackQuery, state: FSMContext):
    """Ответ пользователя на уточняющий вопрос AI — продолжаем тот же диалог."""
    try:
        await callback.answer()
    except Exception as e:
        logger.debug(f"Не удалось ответить на callback: {e}")

    user_id = callback.from_user.id
    ctx = clarify_cache.get(user_id)
    if not ctx:
        await edit_message_safe(callback.message, "⚠️ Уточнение устарело. Отправьте название ещё раз.")
        return

    try:
        idx = int(callback.data.split("_", 1)[1])
    except (ValueError, IndexError):
        return

    options = ctx.get("options") or []
    if idx >= len(options):
        await edit_message_safe(callback.message, "⚠️ Вариант не найден. Отправьте название ещё раз.")
        return

    answer = options[idx]
    await edit_message_safe(callback.message, f"🔎 Уточняю: {answer}...")
    await _select_and_present(
        callback.message,
        user_id=user_id,
        kinopub_id=ctx.get("kinopub_id"),
        session_id=ctx.get("session_id"),
        answer=answer,
    )


@dp.callback_query(F.data == "confirm_dl")
async def handle_confirm_download(callback: CallbackQuery):
    """Пользователь подтвердил выбор AI — запускаем загрузку всех раздач."""
    try:
        await callback.answer()
    except Exception as e:
        logger.debug(f"Не удалось ответить на callback: {e}")

    user_id = callback.from_user.id
    # pop защищает от повторного нажатия: во второй раз ctx уже не будет
    ctx = confirm_cache.pop(user_id, None)
    if not ctx:
        await edit_message_safe(callback.message, "⚠️ Запрос устарел. Отправьте название ещё раз.")
        return

    # Убираем кнопки у итогового сообщения, чтобы не нажали повторно
    await edit_message_safe(callback.message, "⏳ Запускаю загрузку...")

    chat_id = callback.message.chat.id
    for pick in ctx["picks"]:
        await _download_one(chat_id, pick, user_id)


@dp.callback_query(F.data == "cancel_dl")
async def handle_cancel_download(callback: CallbackQuery):
    """Пользователь отменил загрузку (например, ошибся с названием)."""
    try:
        await callback.answer()
    except Exception as e:
        logger.debug(f"Не удалось ответить на callback: {e}")

    confirm_cache.pop(callback.from_user.id, None)
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔍 Начать новый поиск", switch_inline_query_current_chat="")
    ]])
    await edit_message_safe(
        callback.message, "❌ Отменено. Можно начать новый поиск.", reply_markup=keyboard
    )


# --- Приём .torrent файлов и magnet-ссылок напрямую от пользователя ----------

# Суффикс callback_data выбора папки -> константа папки Download Station.
_FOLDER_BY_SUFFIX = {
    "1080": DOWNLOAD_STATION_FOLDER_1080,
    "2160": DOWNLOAD_STATION_FOLDER_2160,
    "serial": DOWNLOAD_STATION_FOLDER_SERIAL,
}


def _folder_choice_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура выбора папки для присланного торрента/magnet."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🎬 1080p", callback_data="tfolder_1080"),
            InlineKeyboardButton(text="📺 2160p", callback_data="tfolder_2160"),
        ],
        [InlineKeyboardButton(text="📺 Сериалы", callback_data="tfolder_serial")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="tcancel")],
    ])


@dp.message(F.document)
async def handle_torrent_document(message: Message):
    """Принимает .torrent файлом и предлагает выбрать папку для постановки в очередь."""
    document = message.document
    file_name = document.file_name or ""
    is_torrent = (
        file_name.lower().endswith(".torrent")
        or document.mime_type == "application/x-bittorrent"
    )
    if not is_torrent:
        await message.answer("❌ Поддерживаются только .torrent файлы.")
        return

    # Лимит Bot API на скачивание файла ботом — 20 МБ; реальные .torrent куда меньше.
    if document.file_size and document.file_size > 20 * 1024 * 1024:
        await message.answer("❌ Файл слишком большой (> 20 МБ).")
        return

    try:
        buf = BytesIO()
        await bot.download(document, destination=buf)
        data = buf.getvalue()
    except Exception as e:
        logger.error(f"Не удалось скачать .torrent из Telegram: {e}", exc_info=True)
        await message.answer("❌ Не удалось получить файл. Попробуйте ещё раз.")
        return

    if not data:
        await message.answer("❌ Пустой .torrent файл.")
        return

    name = re.sub(r"\.torrent$", "", file_name, flags=re.IGNORECASE).strip() or "Торрент"
    pending_torrent_cache[message.from_user.id] = {
        "kind": "file", "name": name, "data": data,
    }
    await message.answer(
        f"📥 Получен торрент: {name}\n\nКуда поставить в очередь?",
        reply_markup=_folder_choice_keyboard(),
    )


@dp.message(F.text.startswith("magnet:"))
async def handle_magnet_link(message: Message):
    """Принимает magnet-ссылку текстом и предлагает выбрать папку."""
    magnet = (message.text or "").strip()
    # display name (dn) из magnet — для заголовка; иначе общий фолбэк.
    name = "Magnet-ссылка"
    try:
        dn = parse_qs(urlsplit(magnet).query).get("dn")
        if dn and dn[0].strip():
            name = dn[0].strip()
    except Exception:
        pass
    pending_torrent_cache[message.from_user.id] = {
        "kind": "magnet", "name": name, "magnet": magnet,
    }
    await message.answer(
        f"🧲 Получена magnet-ссылка: {name}\n\nКуда поставить в очередь?",
        reply_markup=_folder_choice_keyboard(),
    )


@dp.callback_query(F.data.startswith("tfolder_"))
async def handle_torrent_folder_choice(callback: CallbackQuery):
    """Пользователь выбрал папку для присланного торрента/magnet — ставим в очередь."""
    try:
        await callback.answer()
    except Exception as e:
        logger.debug(f"Не удалось ответить на callback: {e}")

    user_id = callback.from_user.id
    # pop защищает от повторного нажатия: во второй раз ctx уже не будет
    ctx = pending_torrent_cache.pop(user_id, None)
    if not ctx:
        await edit_message_safe(
            callback.message, "⚠️ Запрос устарел. Пришлите файл или ссылку ещё раз."
        )
        return

    suffix = callback.data.split("_", 1)[1]
    folder = _FOLDER_BY_SUFFIX.get(suffix)
    if folder is None:
        await edit_message_safe(callback.message, "⚠️ Неизвестная папка.")
        return

    await edit_message_safe(callback.message, "⏳ Добавляю в Download Station...")

    if ctx["kind"] == "magnet":
        adder = partial(synology_client.add_torrent_url, ctx["magnet"], folder, "high")
    else:
        adder = partial(synology_client.add_torrent_file, ctx["data"], folder, "high")

    await _enqueue_and_monitor(
        callback.message,
        title=ctx["name"],
        folder=folder,
        user_id=user_id,
        adder=adder,
    )


@dp.callback_query(F.data == "tcancel")
async def handle_torrent_cancel(callback: CallbackQuery):
    """Отмена постановки присланного торрента/magnet."""
    try:
        await callback.answer()
    except Exception as e:
        logger.debug(f"Не удалось ответить на callback: {e}")
    pending_torrent_cache.pop(callback.from_user.id, None)
    await edit_message_safe(callback.message, "❌ Отменено.")


async def _answer_inline_safe(inline_query: InlineQuery, **kwargs):
    """Отвечает на inline-запрос, тихо проглатывая протухший/невалидный query_id.

    Если запрос был вытеснен новым (пока шёл поиск), Telegram отвечает
    "query is too old / invalid" — делать тут уже нечего, поэтому логируем на debug.
    """
    try:
        await inline_query.answer(**kwargs)
    except TelegramBadRequest as e:
        logger.debug(f"Не удалось ответить на inline-запрос (устарел): {e}")


@dp.inline_query()
async def handle_inline_query(inline_query: InlineQuery):
    """Обработчик inline запросов для поиска на Kinopub."""
    query = inline_query.query.strip()

    # Если запрос пустой или слишком короткий, не ищем
    if not query or len(query) < 2:
        await _answer_inline_safe(
            inline_query,
            results=[],
            switch_pm_text="Введите название фильма для поиска",
            switch_pm_parameter="help"
        )
        return
    
    try:
        # Выполняем поиск на Kinopub
        results = await kinopub_client.search(query, limit=20)
        
        if not results:
            await _answer_inline_safe(
                inline_query,
                results=[],
                cache_time=1
            )
            return
        
        # Формируем результаты для inline режима
        inline_results = []
        seen_ids = set()  # Для предотвращения дублирования
        
        for item in results[:20]:  # Telegram позволяет до 50 результатов
            item_id = item.get('id')
            
            # Пропускаем дубликаты
            if item_id in seen_ids:
                continue
            seen_ids.add(item_id)
            
            title = item.get('title', 'Без названия')
            item_type = item.get('type', 'movie')
            poster_url = item.get('poster_url')
            
            # Формируем текст с типом контента
            type_emoji = "🎬" if item_type == "movie" else "📺" if item_type == "serial" else "📽️"
            type_text = "Фильм" if item_type == "movie" else "Сериал" if item_type == "serial" else "Документальный"
            
            # Извлекаем название и год из формата Kinopub (например: "Такси / Taxi (1998)")
            # Берем часть до "/" (русское название) и год из скобок
            movie_name = title.split(' / ')[0].strip() if ' / ' in title else title.split('/')[0].strip()
            # Ищем год в скобках
            year_match = re.search(r'\((\d{4})\)', title)
            year = year_match.group(1) if year_match else None
            
            # Текст сообщения, который отправится в чат при выборе результата.
            # Добавляем тип (а для фильмов — и год): так AI реже переспрашивает.
            # Для сериалов год НЕ вставляем (сезоны выходят в разные годы).
            if item_type == "serial":
                message_text = f"{movie_name} — сериал"
            elif item_type == "documovie":
                message_text = f"{movie_name} ({year}) — документальный" if year else f"{movie_name} — документальный"
            elif year:
                message_text = f"{movie_name} ({year}) — фильм"
            else:
                message_text = f"{movie_name} — фильм"

            # Кэшируем тип/ID/год по нормализованному тексту сообщения (это ключ при поиске).
            normalized_query = ' '.join(message_text.lower().split())
            content_type_cache[normalized_query] = item_type
            kinopub_id_cache[normalized_query] = item_id
            if year:
                kinopub_year_cache[normalized_query] = int(year)
            
            # Используем InlineQueryResultArticle с миниатюрой для отображения постера слева и текста справа
            # Кнопка не нужна - при выборе результата сообщение автоматически отправится и выполнится поиск
            inline_results.append(
                InlineQueryResultArticle(
                    id=str(item_id),  # Уникальный ID
                    title=title,  # Отображается справа от миниатюры
                    description=f"{type_emoji} {type_text}",  # Описание под названием
                    thumbnail_url=poster_url if poster_url else None,  # Постер слева
                    input_message_content=InputTextMessageContent(
                        message_text=message_text
                    )
                )
            )
        
        await _answer_inline_safe(
            inline_query,
            results=inline_results,
            cache_time=60  # Кэшируем результаты на 60 секунд
        )

    except Exception as e:
        logger.error(f"Ошибка при inline поиске на Kinopub: {e}", exc_info=True)
        await _answer_inline_safe(
            inline_query,
            results=[],
            cache_time=1
        )


@dp.message(F.text)
async def handle_text_message(message: Message, state: FSMContext):
    """Обработчик текстовых сообщений (поиск по умолчанию)."""
    # Обрабатываем как поиск, если это не команда
    current_state = await state.get_state()
    if current_state != SearchStates.waiting_for_query:
        # Если не в состоянии ожидания, устанавливаем состояние и обрабатываем
        await state.set_state(SearchStates.waiting_for_query)
    await process_search_query(message, state)


async def edit_message_safe(message: Message, text: str, reply_markup=None):
    """
    Безопасное редактирование сообщения - проверяет тип сообщения и использует соответствующий метод.
    
    Args:
        message: Сообщение для редактирования
        text: Текст для отображения
        reply_markup: Клавиатура (опционально)
    """
    try:
        if message.photo:
            # Если сообщение содержит фото, редактируем caption
            await message.edit_caption(
                caption=text,
                reply_markup=reply_markup
            )
        else:
            # Если сообщение текстовое, редактируем текст
            await message.edit_text(
                text,
                reply_markup=reply_markup
            )
    except Exception as e:
        logger.warning(f"Ошибка при редактировании сообщения: {e}")
        # Если не удалось отредактировать, пытаемся отправить новое сообщение
        try:
            await message.answer(text, reply_markup=reply_markup)
        except Exception:
            pass


async def on_startup():
    """Выполняется при запуске бота."""
    if PROXY_URL:
        logger.info("Прокси включён для Telegram API")
    logger.info("Бот запущен")
    validate_config()


async def on_shutdown():
    """Выполняется при остановке бота: отменяет фоновые задачи и закрывает ресурсы."""
    logger.info("Завершение работы бота...")

    # Сначала останавливаем фоновый мониторинг загрузок,
    # чтобы он не обращался к уже закрытым сессиям.
    if task_monitor:
        await task_monitor.shutdown()

    # Закрываем все клиентские сессии. Каждую — отдельно, чтобы ошибка одной
    # не помешала закрыть остальные.
    cleanups = (
        ("Telegram", bot.session.close()),
        ("orchestrator", orchestrator_client.close()),
        ("rutracker-mcp", rutracker_mcp_client.close()),
        ("kinopub", kinopub_client.close()),
        ("synology", asyncio.to_thread(synology_client.close)),
    )
    for name, coro in cleanups:
        try:
            await coro
        except Exception as e:
            logger.warning(f"Ошибка при закрытии {name}: {e}")

    logger.info("Бот остановлен")


def _setup_signal_handlers(stop_event: asyncio.Event) -> None:
    """Ставит обработчики SIGINT (Ctrl+C) и SIGTERM (docker stop), взводящие stop_event."""
    loop = asyncio.get_running_loop()

    def _request_stop(sig: signal.Signals) -> None:
        logger.info("Получен сигнал %s — начинаю корректное завершение...", sig.name)
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_stop, sig)
        except NotImplementedError:
            # add_signal_handler недоступен (например, Windows) — используем signal.signal.
            signal.signal(sig, lambda s, _f: stop_event.set())


async def main():
    """Главная функция."""
    global task_monitor
    # Инициализируем монитор задач
    task_monitor = TaskMonitor(bot, synology_client)

    # Регистрируем обработчики событий
    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)

    # Событие остановки, взводимое по SIGINT/SIGTERM.
    stop_event = asyncio.Event()
    _setup_signal_handlers(stop_event)

    # Если задан WEBHOOK_URL, используем webhook, иначе polling
    if WEBHOOK_URL:
        from urllib.parse import urlparse
        
        # Парсим URL для извлечения пути
        parsed_url = urlparse(WEBHOOK_URL)
        webhook_path = parsed_url.path or '/webhook'
        
        # Устанавливаем webhook
        await bot.set_webhook(WEBHOOK_URL)
        logger.info(f"Бот запущен в режиме webhook: {WEBHOOK_URL}")
        
        # Вызываем startup обработчики
        await on_startup()
        
        # Запускаем webhook сервер
        # Для webhook нужен запуск через aiohttp или другой ASGI сервер
        # Используем упрощенный вариант с aiogram
        from aiohttp import web
        
        async def _process_update(update: Update):
            """Фоновая обработка апдейта: исключения логируем, а не теряем."""
            try:
                await dp.feed_update(bot, update)
            except Exception as e:
                logger.error(f"Ошибка при обработке webhook: {e}", exc_info=True)

        async def webhook_handler(request):
            """Обработчик webhook запросов.

            Сразу возвращаем 200 и обрабатываем апдейт в фоне, чтобы Telegram не
            переотправлял тот же апдейт (иначе один и тот же inline-поиск дублируется
            и ответ падает с "query is too old").
            """
            if request.path == webhook_path:
                try:
                    data = await request.json()
                    update = Update(**data)
                except Exception as e:
                    logger.error(f"Ошибка при разборе webhook: {e}", exc_info=True)
                    return web.Response()
                # Запускаем обработку без ожидания и держим сильную ссылку на задачу,
                # чтобы её не собрал сборщик мусора до завершения.
                task = asyncio.create_task(_process_update(update))
                _background_tasks.add(task)
                task.add_done_callback(_background_tasks.discard)
                return web.Response()
            return web.Response(status=404)
        
        app = web.Application()
        app.router.add_post(webhook_path, webhook_handler)
        
        # Определяем host и port для локального сервера
        # Если URL внешний (https://), используем дефолтные значения для локального сервера
        # Если нужен другой порт, можно добавить переменную WEBHOOK_PORT
        host = '0.0.0.0'  # Слушаем на всех интерфейсах
        port = 8000  # Дефолтный порт
        
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, host, port)
        await site.start()
        logger.info(f"Webhook сервер запущен на {host}:{port}{webhook_path}")

        # Ждём сигнала остановки (SIGINT/SIGTERM), затем корректно гасим сервер.
        await stop_event.wait()
        logger.info("Останавливаю webhook сервер...")
        await runner.cleanup()
        await bot.delete_webhook()
        await on_shutdown()
    else:
        # Запускаем бота в режиме polling
        # Сначала удаляем webhook, если он был установлен ранее
        try:
            await bot.delete_webhook(drop_pending_updates=True)
            logger.info("Webhook удален, переходим в режим polling")
        except Exception as e:
            logger.warning(f"Ошибка при удалении webhook (возможно, он не был установлен): {e}")

        logger.info("Бот запущен в режиме polling")
        # Отключаем встроенную обработку сигналов aiogram — управляем ею сами,
        # чтобы единообразно гасить оба режима. on_shutdown вызовется автоматически
        # через dp.shutdown при остановке polling.
        polling_task = asyncio.create_task(
            dp.start_polling(bot, handle_signals=False)
        )
        stop_wait = asyncio.create_task(stop_event.wait())
        done, _ = await asyncio.wait(
            {polling_task, stop_wait}, return_when=asyncio.FIRST_COMPLETED
        )

        # Если остановка пришла по сигналу — корректно прекращаем polling.
        if stop_wait in done:
            logger.info("Останавливаю polling...")
            await dp.stop_polling()
        else:
            stop_wait.cancel()
        await polling_task


if __name__ == "__main__":
    asyncio.run(main())

