from datetime import datetime
from functools import cached_property
from zoneinfo import ZoneInfo

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str = "postgresql://app@db:5432/tablo"
    app_timezone: str = ""
    api_key: str = ""
    videofor_api_key: str = ""
    cors_origins: str = ""

    tablo_simulated: bool = False
    tablo_url: str = ""
    tablo_token: str = ""

    tablo_matrix_ip: str = ""
    tablo_matrix_pass: str = ""

    push_retry_seconds: int = 10
    log_level: str = "INFO"

    @property
    def videofor_enabled(self) -> bool:
        return bool(self.api_key and self.videofor_api_key and self.videofor_api_key != self.api_key)

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @cached_property
    def tz(self):
        if self.app_timezone:
            return ZoneInfo(self.app_timezone)
        return datetime.now().astimezone().tzinfo


settings = Settings()
