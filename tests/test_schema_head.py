"""Installed entry points locate deployment migrations independently of package files."""

from pathlib import Path

import pytest
from alembic.util.exc import CommandError

from app.infra.db import schema_head


def deployment(directory: Path, revisions: tuple[str, ...] = ("deployed_head",)) -> None:
    directory.mkdir()
    (directory / "alembic.ini").write_text("[alembic]\nscript_location = migrations\n")
    versions = directory / "migrations" / "versions"
    versions.mkdir(parents=True)
    for revision in revisions:
        (versions / f"{revision}.py").write_text(f'revision = "{revision}"\ndown_revision = None\n')


def test_installed_package_uses_actual_deployment_alembic_configuration(tmp_path, monkeypatch):
    root = tmp_path / "deployment"
    deployment(root)
    installed_file = tmp_path / "venv/lib/python3.14/site-packages/app/infra/db/schema_head.py"
    monkeypatch.setattr(schema_head, "__file__", str(installed_file))
    monkeypatch.chdir(root)
    assert schema_head.expected_revision() == "deployed_head"


@pytest.mark.parametrize(
    "condition", ["missing_config", "missing_scripts", "empty", "multiple_heads"]
)
def test_unknown_deployment_schema_fails_closed(tmp_path, monkeypatch, condition):
    root = tmp_path / "deployment"
    if condition == "missing_config":
        root.mkdir()
    else:
        revisions = (
            ()
            if condition == "empty"
            else ("first", "second")
            if condition == "multiple_heads"
            else ("first",)
        )
        deployment(root, revisions)
        if condition == "missing_scripts":
            (root / "alembic.ini").write_text("[alembic]\nscript_location = absent\n")
    monkeypatch.chdir(root)
    with pytest.raises((RuntimeError, CommandError)):
        schema_head.expected_revision()


def test_head_does_not_remain_cached_across_deployment_configuration_changes(tmp_path, monkeypatch):
    root = tmp_path / "deployment"
    deployment(root)
    monkeypatch.chdir(root)
    assert schema_head.expected_revision() == "deployed_head"
    (root / "migrations/versions/other.py").write_text('revision = "other"\ndown_revision = None\n')
    with pytest.raises(CommandError):
        schema_head.expected_revision()
