"""``${VAR}`` expansion in stdio command/args (portable agent configs)."""

from pathlib import Path

from agora.core.mcp_registry import expand_env_vars, launch_defaults


def test_agora_home_defaults_to_checkout(monkeypatch):
    monkeypatch.delenv("AGORA_PROJECT_ROOT", raising=False)
    monkeypatch.delenv("AGORA_HOME", raising=False)
    home = launch_defaults()["AGORA_HOME"]
    assert (Path(home) / "pyproject.toml").exists()
    out = expand_env_vars(
        "${AGORA_HOME}/.venv/bin/python", strict=False, defaults=launch_defaults()
    )
    assert out == f"{home}/.venv/bin/python"


def test_project_root_env_overrides_default(monkeypatch):
    monkeypatch.setenv("AGORA_PROJECT_ROOT", "/opt/agora")
    assert launch_defaults() == {"AGORA_HOME": "/opt/agora"}


def test_real_env_wins_over_default(monkeypatch):
    monkeypatch.setenv("AGORA_HOME", "/custom")
    out = expand_env_vars(
        "${AGORA_HOME}/x", strict=False, defaults={"AGORA_HOME": "/default"}
    )
    assert out == "/custom/x"


def test_unresolved_left_as_is_when_not_strict(monkeypatch):
    monkeypatch.delenv("NOPE_NOT_SET", raising=False)
    assert expand_env_vars("${NOPE_NOT_SET}", strict=False) == "${NOPE_NOT_SET}"
