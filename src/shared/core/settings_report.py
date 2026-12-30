"""Which source wins for every setting, as two log records.

:func:`log_settings` writes one WARNING that names every place where two sources disagree (and which one won),
and one INFO record that lists every setting with where it came from. Secret values are never written.

``config/env_names.yaml`` (optional) maps an environment variable to the setting it is meant for, so a
variable that no config line reads any more can be reported as ignored instead of being dropped silently.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, Iterator, List, NamedTuple, Optional, Set, Tuple

import yaml
from dotenv import dotenv_values, find_dotenv
from omegaconf import OmegaConf

logger = logging.getLogger("shared.settings")

ENV_NAMES_FILE = "env_names.yaml"
HIDDEN = "<hidden>"

_REF_RE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*):([^}]*)\}")
_SECRET_KEY_RE = re.compile(r"password|passwd|secret|token$|credential|api_key", re.IGNORECASE)
_URL_CREDENTIALS_RE = re.compile(r"(\b[a-z][\w+.-]*://)[^\s'\"/]*:[^\s'\"]*@", re.IGNORECASE)

# Credentials: ``ConfigLoader.get_auth_config`` reads these from the environment even over a fixed YAML value.
ENV_FIRST = {
    "auth.maintenance_password": "MAINTENANCE_PASSWORD",
    "auth.admin_password": "ADMIN_PASSWORD",
    "auth.secret_key": "SECRET_KEY",
}
# Read straight from the environment by the code (a logging setup or a library that reads no config).
_PROCESS_ENV = ("TEP_PROJECT_ROOT", "TEP_DEVICE", "LOG_LEVEL", "LOG_LEVEL_CONSOLE", "LOGS_DIR")


class Resolution(NamedTuple):
    """One setting the code asked for through ``ConfigLoader.setting`` or that fell back to a code default."""

    value: Any
    source: str
    conflict: Optional[str] = None


# Process-wide: several ConfigLoader instances may exist, the report covers them all.
RESOLVED: Dict[str, Resolution] = {}


def is_secret(key: str) -> bool:
    return bool(_SECRET_KEY_RE.search(key.rsplit(".", 1)[-1]))


def show(key: str, value: Any) -> str:
    """``value`` as it may be logged."""
    if is_secret(key) and value not in (None, ""):
        return HIDDEN
    if isinstance(value, str):
        return repr(_URL_CREDENTIALS_RE.sub(r"\1***@", value))
    return repr(value)


def env_origin(name: str, dotenv: Dict[str, Optional[str]]) -> str:
    """Where the process's value of ``name`` came from."""
    return ".env" if name in dotenv and dotenv[name] == os.environ.get(name) else "environment"


def same(a: Any, b: Any) -> bool:
    return str("" if a is None else a).strip().lower() == str("" if b is None else b).strip().lower()


def read_dotenv() -> Tuple[str, Dict[str, Optional[str]]]:
    path = find_dotenv()
    return path, dict(dotenv_values(path)) if path else {}


def _leaves(node: Any, prefix: str = "") -> Iterator[Tuple[str, Any]]:
    if isinstance(node, dict) and node:
        for name, child in node.items():
            yield from _leaves(child, f"{prefix}.{name}" if prefix else str(name))
    elif isinstance(node, list) and node:
        for index, child in enumerate(node):
            yield from _leaves(child, f"{prefix}.{index}")
    else:
        yield prefix, node


def raw_lines(config_dir: Path, filenames: Tuple[str, ...]) -> Dict[str, Tuple[str, Any]]:
    """``key -> (file, text before substitution)`` for every leaf of the config files; later files win."""
    lines: Dict[str, Tuple[str, Any]] = {}
    for filename in filenames:
        path = config_dir / filename
        if path.exists():
            for key, value in _leaves(yaml.safe_load(path.read_text(encoding="utf-8")) or {}):
                lines[key] = (filename, value)
    return lines


def references(raw: Any) -> Dict[str, str]:
    """``VAR -> default`` for the ``${VAR:default}`` parts of a raw value."""
    return dict(_REF_RE.findall(raw)) if isinstance(raw, str) else {}


def _env_names(config_dir: Path) -> Dict[str, List[str]]:
    path = config_dir / ENV_NAMES_FILE
    if not path.exists():
        return {}
    loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {name: [keys] if isinstance(keys, str) else list(keys) for name, keys in loaded.items()}


def build_report(loader: Any, filenames: Tuple[str, ...]) -> Tuple[List[str], List[str]]:
    """``(conflicts, listing)`` as lines of text, with secrets already hidden."""
    env_file, dotenv = read_dotenv()
    lines = raw_lines(loader.config_dir, filenames)
    values = dict(_leaves(OmegaConf.to_container(loader.load(), resolve=False)))
    conflicts: List[str] = []
    listing: Dict[str, Tuple[str, str]] = {}

    for name, in_file in sorted(dotenv.items()):
        if name in os.environ and in_file is not None and os.environ[name] != in_file:
            conflicts.append(f"{name}: the process environment and .env differ; the environment wins")

    referenced: Set[str] = set()
    for key, (filename, raw) in lines.items():
        value = values.get(key)
        source = filename
        refs = references(raw)
        referenced.update(refs)
        for name, default in refs.items():
            if name in os.environ:
                source = f"{env_origin(name, dotenv)} {name}"
                # a key the code asked for reports its own conflict below
                if key not in RESOLVED and not same(os.environ[name], default):
                    conflicts.append(
                        f"{key} = {show(key, value)}: {source} wins over the default in {filename}"
                    )
            else:
                source = f"default in {filename}"
        listing[key] = (show(key, value), source)

    for key, name in ENV_FIRST.items():
        if name in os.environ:
            raw = lines.get(key, (None, None))[1]
            if key in lines and name not in references(raw) and not same(os.environ[name], raw):
                conflicts.append(f"{key}: {env_origin(name, dotenv)} {name} wins over {lines[key][0]}")
            listing[key] = (show(key, os.environ[name]), f"{env_origin(name, dotenv)} {name}")

    for key, resolved in sorted(RESOLVED.items()):
        listing[key] = (show(key, resolved.value), resolved.source)
        if resolved.conflict:
            conflicts.append(resolved.conflict)

    names = _env_names(loader.config_dir)
    for name, keys in sorted(names.items()):
        if name not in os.environ:
            continue
        for key in keys:
            if key in ENV_FIRST or key in RESOLVED or name in references(lines.get(key, ("", None))[1]):
                continue
            where = f"{env_origin(name, dotenv)} {name}={show(key, os.environ[name])}"
            if key not in lines:
                conflicts.append(f"{where} is ignored: no line in config/ reads it for {key}")
            elif not same(os.environ[name], values.get(key)):
                conflicts.append(
                    f"{key} = {show(key, values.get(key))}: the fixed value in {lines[key][0]} wins, "
                    f"{where} is ignored"
                )

    text = [f"{key} = {value}  [{source}]" for key, (value, source) in sorted(listing.items())]
    text += [
        f"{name} = {show(name, os.environ[name])}  [{env_origin(name, dotenv)}]"
        for name in _PROCESS_ENV
        if name in os.environ
    ]
    text.append(f".env file: {env_file or 'none found'}")
    unused = sorted(set(dotenv) - referenced - set(names) - set(_PROCESS_ENV) - set(ENV_FIRST.values()))
    if unused:
        text.append(f"In .env but used by no config line: {', '.join(unused)}")
    return conflicts, text


def log_settings(loader: Any, filenames: Tuple[str, ...]) -> None:
    """Log the conflicts (one WARNING, only if there are any) and every setting (one INFO)."""
    # Imported here: importing log_setup resolves the log directory, which importing this module should not.
    from shared.core import log_setup

    try:
        conflicts, listing = build_report(loader, filenames)
        configured = Path(str(loader.get("storage.logs.path", log_setup.LOG_DIR)))
        if not configured.is_absolute():
            configured = loader.root / configured
        if configured.resolve() != log_setup.LOG_DIR.resolve():
            conflicts.append(
                f"logs are written to {log_setup.LOG_DIR}, not storage.logs.path ({configured}): "
                "only an exported LOGS_DIR moves them"
            )
        level = logging.getLevelName(logging.getLogger().getEffectiveLevel())
        listing.append(f"log directory: {log_setup.LOG_DIR}; log level: {level}")
    except Exception:  # a report must never stop a service from starting
        logger.exception("Could not build the settings report")
        return
    if conflicts:
        logger.warning("Settings where one source wins over another:\n  %s", "\n  ".join(conflicts))
    logger.info("Settings in effect (secrets hidden):\n  %s", "\n  ".join(listing))
