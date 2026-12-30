"""One precedence rule, and a log that says what won."""

import logging

import pytest

from shared.core import settings_report
from shared.core.config_loader import ConfigLoader


@pytest.fixture
def loader(tmp_path, monkeypatch):
    monkeypatch.setattr(settings_report, "RESOLVED", {})
    monkeypatch.setattr(settings_report, "read_dotenv", lambda: ("", {}))
    for name in ("PLC_TYPE", "PORT_VAR", "OLD_DIR", "SECRET_KEY", "DB_URL", "TOKEN_VAR"):
        monkeypatch.delenv(name, raising=False)
    config = tmp_path / "config"
    config.mkdir()
    (config / "plc.yaml").write_text("plc:\n  type: mock\n")
    (config / "services.yaml").write_text(
        "services:\n  a:\n    port: ${PORT_VAR:80}\n    token: ${TOKEN_VAR:}\n"
        "auth:\n  secret_key: in-yaml\n"
    )
    (config / "database.yaml").write_text("database:\n  url: ${DB_URL:sqlite:///x.db}\n")
    (config / "env_names.yaml").write_text("PLC_TYPE: plc.type\nPORT_VAR: services.a.port\n")

    def _make():
        return ConfigLoader(root=str(tmp_path))

    return _make


def _report(loader):
    from shared.core.config_loader import CONFIG_FILES

    conflicts, listing = settings_report.build_report(loader, CONFIG_FILES)
    return "\n".join(conflicts), "\n".join(listing)


def test_fixed_yaml_value_wins_and_is_reported(loader, monkeypatch):
    monkeypatch.setenv("PLC_TYPE", "modbus")
    conflicts, listing = _report(loader())
    assert "plc.type = 'mock': the fixed value in plc.yaml wins, environment PLC_TYPE='modbus'" in conflicts
    assert "plc.type = 'mock'  [plc.yaml]" in listing


def test_env_over_a_default_is_reported(loader, monkeypatch):
    monkeypatch.setenv("PORT_VAR", "81")
    conflicts, listing = _report(loader())
    assert "services.a.port = 81: environment PORT_VAR wins over the default in services.yaml" in conflicts
    assert "services.a.port = 81  [environment PORT_VAR]" in listing


def test_no_conflict_when_sources_agree(loader, monkeypatch):
    monkeypatch.setenv("PLC_TYPE", "mock")
    monkeypatch.setenv("PORT_VAR", "80")
    assert _report(loader())[0] == ""


def test_secrets_are_hidden(loader, monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "s3cret-value")
    monkeypatch.setenv("TOKEN_VAR", "tok-value")
    monkeypatch.setenv("DB_URL", "postgresql://user:pa55@db/x")
    conflicts, listing = _report(loader())
    for leaked in ("s3cret-value", "in-yaml", "tok-value", "pa55"):
        assert leaked not in conflicts + listing
    assert "auth.secret_key = <hidden>  [environment SECRET_KEY]" in listing
    assert "auth.secret_key: environment SECRET_KEY wins over services.yaml" in conflicts


def test_environment_and_dotenv_disagree(loader, monkeypatch):
    monkeypatch.setattr(settings_report, "read_dotenv", lambda: ("/p/.env", {"PORT_VAR": "90", "TYPO": "1"}))
    monkeypatch.setenv("PORT_VAR", "81")
    conflicts, listing = _report(loader())
    assert "PORT_VAR: the process environment and .env differ; the environment wins" in conflicts
    assert ".env file: /p/.env" in listing
    assert "used by no config line: TYPO" in listing


@pytest.mark.parametrize(
    "key, env, environ, expected, source",
    [
        ("plc.type", "PLC_TYPE", {"PLC_TYPE": "modbus"}, "mock", "plc.yaml"),
        ("services.a.port", "PORT_VAR", {"PORT_VAR": "81"}, "81", "environment PORT_VAR"),
        ("services.a.port", "PORT_VAR", {}, 80, "default in services.yaml"),
        ("services.b.port", "PORT_VAR", {"PORT_VAR": "81"}, "81", "environment PORT_VAR"),
        ("services.b.port", "PORT_VAR", {}, 7, "code default"),
    ],
)
def test_setting(loader, monkeypatch, key, env, environ, expected, source):
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    assert loader().setting(key, default=7, env=env) == expected
    assert settings_report.RESOLVED[key].source == source


def test_legacy_env_still_wins_with_a_warning(loader, monkeypatch):
    monkeypatch.setenv("OLD_DIR", "/old")
    assert loader().setting("plc.type", env="PLC_TYPE", legacy_env="OLD_DIR") == "/old"
    assert "deprecated environment OLD_DIR wins" in _report(loader())[0]


def test_log_settings_writes_one_warning_and_one_listing(loader, monkeypatch, caplog):
    monkeypatch.setenv("PLC_TYPE", "modbus")
    with caplog.at_level(logging.INFO, logger="shared.settings"):
        loader().log_settings()
    records = [r for r in caplog.records if r.name == "shared.settings"]
    assert [r.levelno for r in records] == [logging.WARNING, logging.INFO]


def test_a_setting_read_by_code_is_reported_once(loader, monkeypatch):
    monkeypatch.setenv("PORT_VAR", "81")
    config = loader()
    config.setting("services.a.port", env="PORT_VAR")
    assert _report(config)[0].count("services.a.port") == 1


def test_a_missing_line_is_reported_when_the_code_default_applies(loader):
    config = loader()
    config.setting("services.b.port", default=7)
    assert "services.b.port = 7: no line in config/ sets it" in _report(config)[0]
