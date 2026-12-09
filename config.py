"""Конфигурация проекта с поддержкой переменных окружения."""
import os
from pathlib import Path
from dotenv import load_dotenv

# Загружаем .env файл если он существует
env_path = Path(__file__).parent / '.env'
if env_path.exists():
    load_dotenv(env_path)

# Telegram Bot
TELEGRAM_BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '')
# Опционально: URL для webhook (если не задан, используется polling)
WEBHOOK_URL = os.getenv('WEBHOOK_URL', '')
# Опционально: HTTP/SOCKS-прокси для Telegram API
PROXY_URL = os.getenv('PROXY_URL', '')

# Оркестратор подбора раздач (AI поверх Cursor SDK)
ORCHESTRATOR_URL = os.getenv('ORCHESTRATOR_URL', 'http://127.0.0.1:8000')
# Таймаут запроса к оркестратору, сек (агент может работать долго на сложных запросах)
ORCHESTRATOR_TIMEOUT = int(os.getenv('ORCHESTRATOR_TIMEOUT', '300'))

# rutracker-mcp — сервис поиска и отдачи .torrent (GET /torrent/{id})
RUTRACKER_MCP_URL = os.getenv('RUTRACKER_MCP_URL', 'http://127.0.0.1:8080/mcp')
RUTRACKER_MCP_BEARER = os.getenv('RUTRACKER_MCP_BEARER', '')

# Kinopub (не требует авторизации для поиска)

# Synology NAS
SYNOLOGY_HOST = os.getenv('SYNOLOGY_HOST', '')
SYNOLOGY_PORT = int(os.getenv('SYNOLOGY_PORT', '5000'))
SYNOLOGY_USERNAME = os.getenv('SYNOLOGY_USERNAME', '')
SYNOLOGY_PASSWORD = os.getenv('SYNOLOGY_PASSWORD', '')
SYNOLOGY_USE_HTTPS = os.getenv('SYNOLOGY_USE_HTTPS', 'False').lower() == 'true'

# Download Station папки
DOWNLOAD_STATION_FOLDER_1080 = os.getenv('DOWNLOAD_STATION_FOLDER_1080', '/downloads/1080p')
DOWNLOAD_STATION_FOLDER_2160 = os.getenv('DOWNLOAD_STATION_FOLDER_2160', '/downloads/2160p')
DOWNLOAD_STATION_FOLDER_SERIAL = os.getenv('DOWNLOAD_STATION_FOLDER_SERIAL', '/downloads/serials')

# Разрешенные пользователи (ID через запятую)
ALLOWED_USER_IDS = [
    int(user_id.strip())
    for user_id in os.getenv('ALLOWED_USER_IDS', '').split(',')
    if user_id.strip().isdigit()
]

# Уровень логирования (DEBUG/INFO/WARNING/ERROR), по умолчанию INFO
LOG_LEVEL = os.getenv('LOG_LEVEL', 'INFO').upper()

# Проверка обязательных переменных
REQUIRED_VARS = [
    'TELEGRAM_BOT_TOKEN',
    'ORCHESTRATOR_URL',
    'RUTRACKER_MCP_URL',
    'SYNOLOGY_HOST',
    'SYNOLOGY_USERNAME',
    'SYNOLOGY_PASSWORD',
]


def validate_config():
    """Проверяет наличие всех обязательных переменных окружения."""
    missing_vars = []
    for var in REQUIRED_VARS:
        if not os.getenv(var):
            missing_vars.append(var)

    if missing_vars:
        raise ValueError(
            f"Отсутствуют обязательные переменные окружения: {', '.join(missing_vars)}"
        )

    return True

