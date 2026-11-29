import json
import os
import re
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from .models import StrictModel
from .scope import atomic_json


class AppSettings(StrictModel):
    project_roots: list[str] = Field(default_factory=list)

    @field_validator("project_roots", mode="before")
    @classmethod
    def parse_roots(cls, value):
        if isinstance(value, str):
            if value.lstrip().startswith("["):
                return json.loads(value)
            return [part.strip() for part in re.split(r"[;,\n]", value) if part.strip()]
        return value

    llm_provider: Literal["openai_compat", "twin_vault", "demo"] = "openai_compat"
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: SecretStr = SecretStr("")
    llm_model: str = "deepseek-v4.1-flash"
    llm_timeout: float = Field(default=120, gt=0, le=1800)
    backend_adapter: Literal["codex", "claude_code", "openai_compat_agent", "http_webhook", "cli_command", "mock"] = "mock"
    llm_vault_cli: str = ""
    llm_vault_entry: str = ""
    backend_reuse_host_session: bool = True
    dispatch_policy: Literal["confirm_execute", "align_only", "auto"] = "confirm_execute"
    backend_model: str = ""
    backend_base_url: str = "https://api.openai.com/v1"
    backend_api_key: SecretStr = SecretStr("")
    backend_cli_path: str = ""
    backend_command: list[str] = Field(default_factory=list)
    backend_webhook_url: str = ""
    backend_interrupt_url: str = ""
    backend_token: SecretStr = SecretStr("")
    backend_timeout: float = Field(default=300, gt=0, le=7200)

    def public(self):
        safe = self.model_dump(exclude=SECRETS)
        safe["has_api_key"] = bool(self.llm_api_key.get_secret_value())
        safe["backend_has_api_key"] = bool(self.backend_api_key.get_secret_value())
        safe["backend_has_token"] = bool(self.backend_token.get_secret_value())
        return safe


SECRETS = {"llm_api_key", "backend_api_key", "backend_token"}


def environment():
    values = {}
    file = Path(".env")
    if file.is_file():
        for line in file.read_text(encoding="utf-8-sig").splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and not key.startswith("#"):
                values[key.strip()] = value.strip().strip('"').strip("'")
    return {**values, **os.environ}


class SettingsStore:
    def __init__(self, directory):
        self.path = Path(directory) / "settings.json"
        env = environment()
        self.defaults = {key: env["INTENT_" + key.upper()] for key in AppSettings.model_fields
                         if env.get("INTENT_" + key.upper())}
        self.defaults.setdefault("llm_vault_cli", env.get("INTENT_VAULT_CLI") or env.get("FAMILIAR_TWIN_CLI", ""))
        self.defaults.setdefault("llm_vault_entry", env.get("INTENT_VAULT_ENTRY", ""))
        if "backend_command" in self.defaults:
            self.defaults["backend_command"] = json.loads(self.defaults["backend_command"])
        self.secrets = {}

    def saved(self):
        return json.loads(self.path.read_text("utf8")) if self.path.exists() else {}

    def get(self):
        return AppSettings.model_validate({**self.defaults, **self.saved(), **self.secrets})

    def update(self, changes):
        saved = {k: v for k, v in self.saved().items() if k not in SECRETS}
        overrides = {**saved, **{k: v for k, v in changes.items() if k not in SECRETS}}
        secrets = {**self.secrets, **{k: changes[k] for k in SECRETS if changes.get(k)}}
        result = AppSettings.model_validate({**self.defaults, **overrides, **secrets})
        atomic_json(self.path, overrides)
        self.secrets = secrets
        return result
