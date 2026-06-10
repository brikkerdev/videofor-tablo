from datetime import datetime
from functools import cached_property
from zoneinfo import ZoneInfo

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str = "postgresql://app@db:5432/tablo"
    app_timezone: str = ""
    api_key: str = ""

    # Базовый адрес ESP32-шлюза табло, например http://192.0.2.10
    tablo_url: str = ""
    tablo_token: str = ""

    # Подключение шлюза к матрице (выполняется один раз при старте, опционально)
    tablo_matrix_ip: str = ""
    tablo_matrix_pass: str = ""

    push_retry_seconds: int = 10
    log_level: str = "INFO"

    @cached_property
    def tz(self):
        if self.app_timezone:
            return ZoneInfo(self.app_timezone)
        return datetime.now().astimezone().tzinfo


settings = Settings()
