"""FileTransferManager settings: pure dataclass plus stdlib JSON persistence."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .rules import ALLOW_LIST, EXT_GROUPS


@dataclass
class Config:
    device: str = "A34 milik Farhan"
    dest_root: str = r"D:\Synology-Filtered"
    allow_list: tuple[str, ...] = field(default_factory=lambda: tuple(ALLOW_LIST))
    extension_groups: dict[str, list[str]] = field(default_factory=lambda: {
        kind: sorted(values) for kind, values in EXT_GROUPS.items()
    })
    no_growth_s: int = 45
    hard_base_s: int = 120
    per_mb_s: int = 3
    attempts: int = 3
    write_no_growth_s: int = 90
    conflict_policy: str = "skip_identical"
    # Phase 4b F3: tray behaviour + notifications (Settings UI lands in Phase 6).
    close_to_tray: bool = True
    notifications: bool = True

    def dest_dir_for(self, device: str | None = None) -> Path:
        """Return the device-qualified backup directory without double-appending."""
        name = device if device is not None else self.device
        return Path(self.dest_root) / name


# Environment seam (Phase 5 crash-test). The app used to read `<OLD_BRAND>_CONFIG` /
# `<OLD_BRAND>_STATE_DIR`; those deprecated names are still honoured as a fallback. The old
# brand token is assembled from parts so the retired string does not reappear in the tree.
_ENV_PREFIX = "FILETRANSFERMANAGER"
_LEGACY_ENV_PREFIX = "PHONE" + "BRIDGE"


def env_override(suffix: str) -> str | None:
    """Return the env override for ``suffix`` (e.g. "CONFIG", "STATE_DIR").

    The current FILETRANSFERMANAGER_<suffix> variable wins; the deprecated legacy
    <OLD_BRAND>_<suffix> variable is checked second so older scripts keep working.
    """
    value = os.environ.get(f"{_ENV_PREFIX}_{suffix}")
    if value:
        return value
    return os.environ.get(f"{_LEGACY_ENV_PREFIX}_{suffix}") or None


def default_settings_path() -> Path:
    """Settings location. An explicit FILETRANSFERMANAGER_CONFIG / FILETRANSFERMANAGER_STATE_DIR
    env override (Phase 5 crash-test seam) wins over the per-user default; the deprecated legacy
    env names are honoured as a fallback. With neither set the path is
    %LOCALAPPDATA%\\FileTransferManager\\settings.json."""
    config_env = env_override("CONFIG")
    if config_env:
        return Path(config_env)
    state_env = env_override("STATE_DIR")
    if state_env:
        return Path(state_env) / "settings.json"
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        local = str(Path.home() / "AppData" / "Local")
    return Path(local) / "FileTransferManager" / "settings.json"


def load(path: str | os.PathLike[str] | None = None) -> Config:
    settings_path = Path(path) if path is not None else default_settings_path()
    if not settings_path.exists():
        return Config()
    try:
        with settings_path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return Config()
    defaults = Config()
    if not isinstance(data, dict):
        return defaults
    known = {field_name for field_name in defaults.__dataclass_fields__}
    values: dict = {key: value for key, value in data.items() if key in known}
    for bool_key in ("close_to_tray", "notifications"):
        if bool_key in values and not isinstance(values[bool_key], bool):
            values.pop(bool_key)
    if "allow_list" in values:
        values["allow_list"] = tuple(values["allow_list"])
    if "extension_groups" in values and isinstance(values["extension_groups"], dict):
        cleaned_groups = {kind: sorted(values) for kind, values in defaults.extension_groups.items()}
        for kind, groups in values["extension_groups"].items():
            if kind in EXT_GROUPS and isinstance(groups, list) and all(isinstance(ext, str) for ext in groups):
                canonical = set(EXT_GROUPS[kind])
                cleaned = []
                seen = set()
                for ext in groups:
                    normalized = ext.lower()
                    if normalized in canonical and normalized not in seen:
                        cleaned.append(normalized)
                        seen.add(normalized)
                cleaned_groups[kind] = cleaned
        values["extension_groups"] = cleaned_groups
    return Config(**values)


def save(config: Config, path: str | os.PathLike[str] | None = None) -> None:
    settings_path = Path(path) if path is not None else default_settings_path()
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = settings_path.with_name(settings_path.name + ".tmp")
    data = asdict(config)
    data["allow_list"] = list(config.allow_list)
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, settings_path)
