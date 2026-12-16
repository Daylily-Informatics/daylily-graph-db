"""Static contract tests for the TAPDB activation script."""

from __future__ import annotations

import builtins
import tomllib
from pathlib import Path

import pytest


def test_pyproject_pins_cli_core_and_sets_a_cognito_minimum() -> None:
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))

    dependencies = data["project"]["dependencies"]
    dev_dependencies = data["project"]["optional-dependencies"]["dev"]
    gui_dependencies = data["project"]["optional-dependencies"]["gui"]

    assert "cli-core-yo==3.0.3" in dependencies
    assert "meridian-euid==2.1.0" in dependencies
    assert "pyyaml" in dependencies
    assert "cli-core-yo==3.0.3" in dev_dependencies
    assert (
        "daylily-auth-cognito[cli]>=4.1.0"
        in data["project"]["optional-dependencies"]["cli"]
    )
    assert "daylily-auth-cognito[web,cli]>=4.1.0" in gui_dependencies
    assert all("daylily-cognito" not in dependency for dependency in gui_dependencies)
    assert "admin" not in data["project"]["optional-dependencies"]


def test_activate_installs_the_project_pins_together() -> None:
    script = Path(__file__).resolve().parents[1] / "activate"
    text = script.read_text(encoding="utf-8")

    assert "Editable project location" in text
    assert "daylily-tapdb" in text
    assert "_tapdb_pinned_dependencies_installed" in text
    assert "_tapdb_module_is_from_repo" not in text
    assert "--smoke" in text
    assert 'python -m pip install -e ".[cli,gui,aurora,dev]"' in text
    assert 'project["dependencies"]' in text
    assert 'project["optional-dependencies"]["gui"]' in text
    assert 'pip install "cli-core-yo' not in text


def test_package_init_has_source_checkout_version_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    package_init = Path(__file__).resolve().parents[1] / "daylily_tapdb" / "__init__.py"
    real_import = builtins.__import__

    def _import_without_generated_version(
        name, globals=None, locals=None, fromlist=(), level=0
    ):
        if name == "daylily_tapdb._version":
            raise ImportError("setuptools-scm version module is absent")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _import_without_generated_version)
    namespace = {
        "__name__": "daylily_tapdb_init_fallback_probe",
        "__package__": "daylily_tapdb",
    }
    exec(
        compile(package_init.read_text(encoding="utf-8"), package_init, "exec"),
        namespace,
    )

    assert namespace["__version__"] == "0.0.0.dev0"
