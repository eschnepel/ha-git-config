"""Tests for mapping changed files to reloads or a restart."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from custom_components.git_config.apply import build_plan
from custom_components.git_config.const import CONFIG_FILE
from custom_components.git_config.git_ops import ChangedFile
from custom_components.git_config.repo_config import (
    build_matcher,
    read_apply_ignore,
    write_apply_ignore,
)

RELOADABLE = {
    "automation",
    "script",
    "scene",
    "template",
    "input_boolean",
    "homeassistant",
}


def has_reload(domain: str) -> bool:
    return domain in RELOADABLE


CONFIG = """\
homeassistant:
  name: Home
  packages: !include_dir_named packages/
automation ui: !include automations.yaml
automation manual: !include_dir_merge_list automations/
template: !include templates.yaml
script: !include_dir_named scripts/
logger:
  default: warning
input_boolean:
  a:
"""


def setup(config_dir: Path, config: str = CONFIG) -> None:
    (config_dir / "configuration.yaml").write_text(config)
    (config_dir / "templates.yaml").write_text("- sensor: []\n")


def plan(config_dir: Path, *changes: ChangedFile):
    return build_plan(config_dir, list(changes), has_reload)


def test_included_file_maps_to_domain(tmp_path: Path) -> None:
    setup(tmp_path)
    result = plan(
        tmp_path, ChangedFile("templates.yaml"), ChangedFile("automations.yaml")
    )
    assert result.reload_domains == {"template", "automation"}
    assert not result.needs_restart


def test_included_directory_maps_to_domain(tmp_path: Path) -> None:
    setup(tmp_path)
    result = plan(
        tmp_path,
        ChangedFile("automations/lights/evening.yaml"),
        ChangedFile("scripts/x.yaml"),
    )
    assert result.reload_domains == {"automation", "script"}


def test_nested_include_follows_domain(tmp_path: Path) -> None:
    setup(tmp_path, "template: !include templates.yaml\n")
    (tmp_path / "templates.yaml").write_text("- !include sensors/a.yaml\n")
    result = plan(tmp_path, ChangedFile("sensors/a.yaml"))
    assert result.reload_domains == {"template"}


def test_configuration_key_diff(tmp_path: Path) -> None:
    old = CONFIG
    new = CONFIG.replace("a:\n", "a:\n  b:\n")
    setup(tmp_path, new)
    result = plan(tmp_path, ChangedFile("configuration.yaml", old, new))
    assert result.reload_domains == {"input_boolean"}
    assert not result.needs_restart


def test_configuration_non_reloadable_key_requires_restart(tmp_path: Path) -> None:
    old = CONFIG
    new = CONFIG.replace("warning", "debug")
    setup(tmp_path, new)
    result = plan(tmp_path, ChangedFile("configuration.yaml", old, new))
    assert result.needs_restart
    assert "logger cannot be reloaded" in result.restart_reasons


def test_configuration_core_key_reloads_core(tmp_path: Path) -> None:
    old = CONFIG.replace("packages: !include_dir_named packages/\n", "")
    new = old.replace("name: Home", "name: House")
    setup(tmp_path, new)
    result = plan(tmp_path, ChangedFile("configuration.yaml", old, new))
    assert result.reload_domains == {"homeassistant"}


def test_core_packages_change_requires_restart(tmp_path: Path) -> None:
    new = CONFIG.replace("packages/", "pkgs/")
    setup(tmp_path, new)
    result = plan(tmp_path, ChangedFile("configuration.yaml", CONFIG, new))
    assert result.needs_restart


def test_package_file_domains(tmp_path: Path) -> None:
    setup(tmp_path)
    result = plan(
        tmp_path,
        ChangedFile(
            "packages/lights.yaml", "scene: []\n", "scene: []\ninput_boolean: {}\n"
        ),
    )
    assert result.reload_domains == {"scene", "input_boolean"}


def test_package_with_non_reloadable_domain(tmp_path: Path) -> None:
    setup(tmp_path)
    result = plan(tmp_path, ChangedFile("packages/log.yaml", None, "logger: {}\n"))
    assert result.needs_restart


def test_custom_components_require_restart(tmp_path: Path) -> None:
    setup(tmp_path)
    result = plan(tmp_path, ChangedFile("custom_components/foo/__init__.py"))
    assert result.restart_reasons == ["custom_components/foo/__init__.py"]


def test_unreferenced_yaml_requires_restart(tmp_path: Path) -> None:
    setup(tmp_path)
    assert plan(tmp_path, ChangedFile("mystery.yaml")).needs_restart


def test_non_yaml_files_need_no_action(tmp_path: Path) -> None:
    setup(tmp_path)
    result = plan(tmp_path, ChangedFile("README.md"), ChangedFile("www/logo.png"))
    assert not result.needs_restart and not result.reload_domains


def test_blueprints_reload_their_domain(tmp_path: Path) -> None:
    setup(tmp_path)
    result = plan(tmp_path, ChangedFile("blueprints/automation/me/motion.yaml"))
    assert result.reload_domains == {"automation"}


def ignore_file(config_dir: Path, *patterns: str) -> None:
    write_apply_ignore(config_dir / CONFIG_FILE, list(patterns))


def test_apply_ignore_skips_matching_yaml(tmp_path: Path) -> None:
    setup(tmp_path)
    ignore_file(tmp_path, "dashboard-parts/**", "notes.yaml")
    result = plan(
        tmp_path,
        ChangedFile("dashboard-parts/price.yaml"),
        ChangedFile("dashboard-parts/deep/chart.yaml"),
        ChangedFile("sub/notes.yaml"),
        ChangedFile("templates.yaml"),
    )
    assert result.reload_domains == {"template"}
    assert not result.needs_restart


def test_apply_ignore_does_not_hide_other_files(tmp_path: Path) -> None:
    setup(tmp_path)
    ignore_file(tmp_path, "dashboard-parts/**")
    assert plan(tmp_path, ChangedFile("mystery.yaml")).needs_restart


def test_settings_file_change_needs_no_action(tmp_path: Path) -> None:
    setup(tmp_path)
    assert not plan(tmp_path, ChangedFile(CONFIG_FILE)).needs_restart


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("dashboard-parts/**", "dashboard-parts/a.yaml", True),
        ("dashboard-parts/**", "other/dashboard-parts/a.yaml", False),
        ("dashboard-parts/", "dashboard-parts/sub/a.yaml", True),
        ("*.md", "docs/readme.md", True),
        ("docs/*.md", "docs/sub/readme.md", False),
        ("**/draft_*.yaml", "a/b/draft_1.yaml", True),
        ("**/draft_*.yaml", "draft_1.yaml", True),
        ("a?.yaml", "ab.yaml", True),
        ("a?.yaml", "a/.yaml", False),
    ],
)
def test_glob_matching(pattern: str, path: str, expected: bool) -> None:
    assert build_matcher([pattern])(path) is expected


def test_settings_file_is_an_implicit_match() -> None:
    matches = build_matcher([])
    assert matches(CONFIG_FILE)
    assert not matches(f"sub/{CONFIG_FILE}")


def test_settings_file_round_trip_keeps_other_keys(tmp_path: Path) -> None:
    file = tmp_path / CONFIG_FILE
    file.write_text("other: 1\napply_ignore:\n  - a/**\n")
    assert read_apply_ignore(file) == ["a/**"]

    write_apply_ignore(file, ["b/**"])
    assert yaml.safe_load(file.read_text()) == {"other": 1, "apply_ignore": ["b/**"]}

    write_apply_ignore(file, [])
    assert yaml.safe_load(file.read_text()) == {"other": 1}


def test_settings_file_removed_when_empty(tmp_path: Path) -> None:
    file = tmp_path / CONFIG_FILE
    write_apply_ignore(file, ["a/**"])
    write_apply_ignore(file, [])
    assert not file.exists()


def test_unusable_settings_file_ignores_nothing(tmp_path: Path) -> None:
    file = tmp_path / CONFIG_FILE
    file.write_text("apply_ignore: [unclosed\n")
    assert read_apply_ignore(file) == []
    with pytest.raises(ValueError):
        write_apply_ignore(file, ["a/**"])
    file.write_text("apply_ignore: not-a-list\n")
    assert read_apply_ignore(file) == []
