import os
import re
from pathlib import Path

from dotenv import load_dotenv
from platformdirs import user_data_path
from pydantic import Field, SecretStr

from kudo_agent.research_core.models import Model


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


class Settings(Model):
    data_dir: Path = Field(default_factory=lambda: user_data_path("kudo-agent"))
    base_url: str = ""
    model: str = ""
    api_key: SecretStr = SecretStr("")
    api_key_env: str = "KUDO_API_KEY"
    model_timeout: float = Field(default=120, gt=0)
    serpapi_api_key: SecretStr = SecretStr("")
    brave_api_key: SecretStr = SecretStr("")
    numverify_api_key: SecretStr = SecretStr("")
    phone_ovh_enabled: bool = False
    browser_fallback: bool = False
    browser_executable: str = ""
    browser_ocr: bool = False

    @classmethod
    def from_env(cls, env_file: Path | None = None, data_dir: Path | None = None):
        if env_file is None and os.environ.get("KUDO_ENV_FILE"):
            env_file = Path(os.environ["KUDO_ENV_FILE"]).expanduser()
        if env_file is not None:
            if not env_file.is_file():
                raise FileNotFoundError(env_file)
            load_dotenv(env_file, override=False, encoding="utf-8")
        key_env = os.environ.get("KUDO_API_KEY_ENV", "KUDO_API_KEY")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key_env):
            raise ValueError("KUDO_API_KEY_ENV 必须是有效的环境变量名称")
        values = {
            "base_url": os.environ.get("KUDO_BASE_URL", ""),
            "model": os.environ.get("KUDO_MODEL", ""),
            "api_key": os.environ.get(key_env, ""),
            "api_key_env": key_env,
            "serpapi_api_key": os.environ.get("SERPAPI_API_KEY", ""),
            "brave_api_key": os.environ.get("BRAVE_SEARCH_API_KEY", ""),
            "numverify_api_key": os.environ.get("NUMVERIFY_API_KEY", ""),
            "phone_ovh_enabled": _env_flag("KUDO_PHONE_OVH"),
            "browser_fallback": _env_flag("KUDO_BROWSER_FALLBACK"),
            "browser_executable": os.environ.get("KUDO_BROWSER_EXECUTABLE", "").strip(),
            "browser_ocr": _env_flag("KUDO_BROWSER_OCR"),
        }
        selected_dir = data_dir or os.environ.get("KUDO_DATA_DIR")
        if selected_dir:
            values["data_dir"] = Path(selected_dir).expanduser().resolve()
        return cls(**values)

    @property
    def has_phone_network_providers(self) -> bool:
        return bool(
            self.serpapi_api_key.get_secret_value()
            or self.brave_api_key.get_secret_value()
            or self.numverify_api_key.get_secret_value()
            or self.phone_ovh_enabled
        )

    def redacted_secrets(self) -> list[str]:
        return [
            value for secret in (self.api_key, self.serpapi_api_key, self.brave_api_key, self.numverify_api_key)
            if (value := secret.get_secret_value())
        ]

    def require_model(self):
        missing = [
            name for name, value in (
                ("KUDO_BASE_URL", self.base_url),
                ("KUDO_MODEL", self.model),
                (self.api_key_env, self.api_key.get_secret_value()),
            ) if not value
        ]
        if missing:
            raise ValueError("缺少模型配置：" + ", ".join(missing))
