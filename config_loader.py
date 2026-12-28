"""Configuration and environment secret loader for Buffet POS."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_SETTINGS_PATH = BASE_DIR / "settings.json"
DEFAULT_ENV_PATH = BASE_DIR / ".env"

REQUIRED_TOP_LEVEL_KEYS = (
    "project_name",
    "currency",
    "tax_rate",
    "printer",
    "admin_notification_email",
    "smtp_config",
    "automation_rules",
    "database",
)


def load_env_file(env_path: Path | str = DEFAULT_ENV_PATH) -> None:
    """Load key=value pairs from a .env file into os.environ without overwriting existing vars."""
    path = Path(env_path)
    if not path.is_file():
        return

    try:
        from dotenv import load_dotenv  # type: ignore

        load_dotenv(dotenv_path=path, override=False)
        return
    except ImportError:
        pass

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def load_settings(
    settings_path: Path | str = DEFAULT_SETTINGS_PATH,
    env_path: Path | str = DEFAULT_ENV_PATH,
) -> dict[str, Any]:
    """Load .env secrets and parse settings.json with structural validation."""
    load_env_file(env_path)
    path = Path(settings_path)
    if not path.is_file():
        raise FileNotFoundError(f"Settings file not found: {path}")

    data = json.loads(path.read_text(encoding="utf-8"))
    missing = [key for key in REQUIRED_TOP_LEVEL_KEYS if key not in data]
    if missing:
        raise ValueError(f"Missing required keys in settings.json: {', '.join(missing)}")
    return data


def save_settings(
    settings: dict[str, Any],
    settings_path: Path | str = DEFAULT_SETTINGS_PATH,
) -> None:
    """Atomically write updated settings back to settings.json."""
    path = Path(settings_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(settings, ensure_ascii=False, indent=2) + "\n"

    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.remove(tmp_name)
        raise


def resolve_secret(env_var_name: str, required: bool = False) -> str:
    """Read a secret from environment variables, optionally enforcing presence."""
    value = os.environ.get(env_var_name, "")
    if required and not value:
        raise RuntimeError(
            f"Required secret environment variable '{env_var_name}' is not set."
        )
    return value


def get_db_config(
    settings: dict[str, Any], require_password: bool = False
) -> dict[str, Any]:
    """Return PostgreSQL connection parameters with password resolved from environment."""
    db_cfg = dict(settings["database"])
    env_var = db_cfg.pop("password_env_var", "DB_PASSWORD")
    db_cfg["password"] = resolve_secret(env_var, required=require_password)
    return db_cfg


def get_smtp_config(
    settings: dict[str, Any], require_password: bool = False
) -> dict[str, Any]:
    """Return SMTP configuration with app password resolved from environment."""
    smtp_cfg = dict(settings["smtp_config"])
    env_var = smtp_cfg.pop("password_env_var", "SMTP_APP_PASSWORD")
    smtp_cfg["sender_app_password"] = resolve_secret(env_var, required=require_password)
    return smtp_cfg
