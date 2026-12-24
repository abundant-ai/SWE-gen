from __future__ import annotations

import pytest
from typer.testing import CliRunner

from swegen import cli


def test_version_uses_swegen_distribution_name(monkeypatch: pytest.MonkeyPatch) -> None:
    looked_up: list[str] = []

    def fake_version(name: str) -> str:
        looked_up.append(name)
        return "1.2.3"

    monkeypatch.setattr(cli, "_pkg_version", fake_version)

    result = CliRunner().invoke(cli.app, ["--version"])

    assert result.exit_code == 0
    assert "swegen 1.2.3" in result.output
    assert looked_up == ["swegen"]


def test_version_unknown_when_package_is_not_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing_version(name: str) -> str:
        raise cli._PkgNotFound(name)

    monkeypatch.setattr(cli, "_pkg_version", missing_version)

    result = CliRunner().invoke(cli.app, ["--version"])

    assert result.exit_code == 0
    assert "swegen (version unknown)" in result.output
