"""Integration tests: setup, buttons, sensors, services, Apply and Repairs issues."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_mock_service,
)

from custom_components.git_config.const import (
    CONF_AUTHOR_EMAIL,
    CONF_AUTHOR_NAME,
    CONF_BRANCH,
    CONF_PRIVATE_KEY,
    CONF_PUBLIC_KEY,
    CONF_REMOTE_URL,
    DOMAIN,
    ISSUE_AUTH_FAILED,
    ISSUE_CONFIG_INVALID,
    ISSUE_PENDING_CHANGES,
    ISSUE_PENDING_COMMITS,
    ISSUE_PULL_REFUSED,
    ISSUE_RESTART_REQUIRED,
)
from custom_components.git_config.errors import AUTH_FAILED, GitConfigError
from custom_components.git_config.git_ops import GitRepo
from custom_components.git_config.ssh import generate_keypair

from .helpers import BRANCH, make_repo, other_clone, other_commit, remote_files

CHECK = "custom_components.git_config.coordinator.async_check_ha_config_file"
VALID = SimpleNamespace(errors=[], error_str="")


async def setup_entry(
    hass: HomeAssistant, config_dir: Path, remote: Path
) -> MockConfigEntry:
    hass.config.config_dir = str(config_dir)
    await hass.async_add_executor_job(make_repo(config_dir, remote).adopt)
    private, public = generate_keypair()
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_REMOTE_URL: str(remote),
            CONF_BRANCH: BRANCH,
            CONF_PRIVATE_KEY: private,
            CONF_PUBLIC_KEY: public,
        },
        options={CONF_AUTHOR_NAME: "Tester", CONF_AUTHOR_EMAIL: "t@example.com"},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


def entity_id(
    hass: HomeAssistant, entry: MockConfigEntry, platform: str, key: str
) -> str:
    found = er.async_get(hass).async_get_entity_id(
        platform, DOMAIN, f"{entry.entry_id}_{key}"
    )
    assert found
    return found


async def press(hass: HomeAssistant, entry: MockConfigEntry, key: str) -> None:
    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": entity_id(hass, entry, "button", key)},
        blocking=True,
    )


def sensor(hass: HomeAssistant, entry: MockConfigEntry, key: str) -> str:
    state = hass.states.get(entity_id(hass, entry, "sensor", key))
    assert state is not None
    return state.state


def issue(hass: HomeAssistant, issue_id: str) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id)


async def test_startup_fetch_and_sensors(
    hass: HomeAssistant, config_dir: Path, remote: Path
) -> None:
    entry = await setup_entry(hass, config_dir, remote)

    assert sensor(hass, entry, "pending") == "0"
    assert sensor(hass, entry, "behind") == "0"
    assert sensor(hass, entry, "ahead") == "0"
    assert sensor(hass, entry, "last_fetch") != "unknown"


async def test_commit_push_button(
    hass: HomeAssistant, config_dir: Path, remote: Path
) -> None:
    entry = await setup_entry(hass, config_dir, remote)
    (config_dir / "new.yaml").write_text("n\n")

    await press(hass, entry, "commit_push")

    assert "new.yaml" in remote_files(remote)
    assert sensor(hass, entry, "pending") == "0"


async def test_commit_push_service(
    hass: HomeAssistant, config_dir: Path, remote: Path
) -> None:
    await setup_entry(hass, config_dir, remote)
    (config_dir / "svc.yaml").write_text("s\n")

    await hass.services.async_call(
        DOMAIN, "commit_push", {"message": "hello"}, blocking=True
    )

    assert "svc.yaml" in remote_files(remote)


async def test_fetch_button_only_updates_behind(
    hass: HomeAssistant, tmp_path: Path, config_dir: Path, remote: Path
) -> None:
    entry = await setup_entry(hass, config_dir, remote)
    other_commit(other_clone(tmp_path, remote), {"theirs.yaml": "t\n"})

    await press(hass, entry, "fetch")

    assert sensor(hass, entry, "behind") == "1"
    assert not (config_dir / "theirs.yaml").exists()


async def test_pull_reloads_included_domain(
    hass: HomeAssistant, tmp_path: Path, config_dir: Path, remote: Path
) -> None:
    (config_dir / "configuration.yaml").write_text(
        "automation: !include automations.yaml\n"
    )
    (config_dir / "automations.yaml").write_text("[]\n")
    entry = await setup_entry(hass, config_dir, remote)
    other_commit(other_clone(tmp_path, remote), {"automations.yaml": "[]\n# changed\n"})
    reloads = async_mock_service(hass, "automation", "reload")
    activity = async_capture_events(hass, "logbook_entry")

    with patch(CHECK, new=AsyncMock(return_value=VALID)):
        await press(hass, entry, "pull")
    await hass.async_block_till_done()

    assert len(reloads) == 1
    assert [e.data["message"] for e in activity] == ["Reloaded YAML: automation"]
    assert issue(hass, ISSUE_RESTART_REQUIRED) is None
    assert sensor(hass, entry, "behind") == "0"
    assert "changed" in (config_dir / "automations.yaml").read_text()


async def test_pull_requiring_restart_raises_fixable_issue(
    hass: HomeAssistant, tmp_path: Path, config_dir: Path, remote: Path
) -> None:
    (config_dir / "configuration.yaml").write_text("logger:\n")
    entry = await setup_entry(hass, config_dir, remote)
    other_commit(
        other_clone(tmp_path, remote),
        {"configuration.yaml": "logger:\n  default: debug\n"},
    )
    activity = async_capture_events(hass, "logbook_entry")

    with patch(CHECK, new=AsyncMock(return_value=VALID)):
        await press(hass, entry, "pull")
    await hass.async_block_till_done()

    restart = issue(hass, ISSUE_RESTART_REQUIRED)
    assert restart and restart.is_fixable
    assert "restart required" in activity[0].data["message"]


async def test_pull_with_invalid_config_neither_reloads_nor_restarts(
    hass: HomeAssistant, tmp_path: Path, config_dir: Path, remote: Path
) -> None:
    (config_dir / "configuration.yaml").write_text(
        "automation: !include automations.yaml\n"
    )
    (config_dir / "automations.yaml").write_text("[]\n")
    entry = await setup_entry(hass, config_dir, remote)
    other_commit(other_clone(tmp_path, remote), {"automations.yaml": "broken\n"})
    reloads = async_mock_service(hass, "automation", "reload")
    bad = SimpleNamespace(errors=["x"], error_str="automation: invalid")
    activity = async_capture_events(hass, "logbook_entry")

    with patch(CHECK, new=AsyncMock(return_value=bad)):
        await press(hass, entry, "pull")
    await hass.async_block_till_done()

    assert not reloads
    assert "not reloaded" in activity[0].data["message"]
    assert issue(hass, ISSUE_CONFIG_INVALID)
    assert issue(hass, ISSUE_RESTART_REQUIRED) is None
    assert (config_dir / "automations.yaml").read_text() == "broken\n"


async def test_refused_pull_raises_issue_and_clears_after_success(
    hass: HomeAssistant, tmp_path: Path, config_dir: Path, remote: Path
) -> None:
    entry = await setup_entry(hass, config_dir, remote)
    (config_dir / "dirty.yaml").write_text("d\n")

    with pytest.raises(HomeAssistantError):
        await press(hass, entry, "pull")
    assert issue(hass, ISSUE_PULL_REFUSED)
    assert sensor(hass, entry, "last_error") != "unknown"

    await press(hass, entry, "commit_push")
    with patch(CHECK, new=AsyncMock(return_value=VALID)):
        await press(hass, entry, "pull")
    assert issue(hass, ISSUE_PULL_REFUSED) is None


async def test_auth_failure_raises_fixable_issue(
    hass: HomeAssistant, config_dir: Path, remote: Path
) -> None:
    entry = await setup_entry(hass, config_dir, remote)

    with (
        patch.object(
            GitRepo, "fetch", side_effect=GitConfigError(AUTH_FAILED, "denied")
        ),
        pytest.raises(HomeAssistantError),
    ):
        await press(hass, entry, "fetch")

    auth = issue(hass, ISSUE_AUTH_FAILED)
    assert auth and auth.is_fixable


async def test_service_without_entry_fails(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, DOMAIN, {})
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "fetch", {}, blocking=True)


async def repair_manager(hass: HomeAssistant):
    assert await async_setup_component(hass, "repairs", {})
    return hass.data["repairs"]["flow_manager"]


async def test_pending_changes_repair_lists_files_and_commits(
    hass: HomeAssistant, config_dir: Path, remote: Path
) -> None:
    entry = await setup_entry(hass, config_dir, remote)
    (config_dir / "one.yaml").write_text("one\n")
    (config_dir / "two.yaml").write_text("two\n")
    await entry.runtime_data.async_refresh()

    pending = issue(hass, ISSUE_PENDING_CHANGES)
    assert pending and pending.is_fixable
    manager = await repair_manager(hass)
    form = await manager.async_init(DOMAIN, context={"issue_id": ISSUE_PENDING_CHANGES})
    assert form["type"] is FlowResultType.FORM
    assert "one.yaml" in form["description_placeholders"]["items"]
    assert "two.yaml" in form["description_placeholders"]["items"]
    assert "one.yaml" not in remote_files(remote)

    result = await manager.async_configure(form["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert {"one.yaml", "two.yaml"} <= remote_files(remote)
    assert issue(hass, ISSUE_PENDING_CHANGES) is None


async def test_pending_commits_repair_lists_and_pulls(
    hass: HomeAssistant, tmp_path: Path, config_dir: Path, remote: Path
) -> None:
    entry = await setup_entry(hass, config_dir, remote)
    other_commit(other_clone(tmp_path, remote), {"new.txt": "new\n"}, "remote change")
    await entry.runtime_data.async_fetch()

    pending = issue(hass, ISSUE_PENDING_COMMITS)
    assert pending and pending.is_fixable
    manager = await repair_manager(hass)
    form = await manager.async_init(DOMAIN, context={"issue_id": ISSUE_PENDING_COMMITS})
    assert "remote change" in form["description_placeholders"]["items"]
    assert not (config_dir / "new.txt").exists()
    with patch(CHECK, new=AsyncMock(return_value=VALID)):
        result = await manager.async_configure(form["flow_id"], {})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert (config_dir / "new.txt").read_text() == "new\n"
    assert issue(hass, ISSUE_PENDING_COMMITS) is None


async def test_repairs_keep_issues_on_conflicting_local_and_remote_changes(
    hass: HomeAssistant, tmp_path: Path, config_dir: Path, remote: Path
) -> None:
    entry = await setup_entry(hass, config_dir, remote)
    other_commit(other_clone(tmp_path, remote), {"remote.txt": "remote\n"})
    (config_dir / "local.txt").write_text("local\n")
    await entry.runtime_data.async_fetch()
    manager = await repair_manager(hass)

    for issue_id in (ISSUE_PENDING_CHANGES, ISSUE_PENDING_COMMITS):
        form = await manager.async_init(DOMAIN, context={"issue_id": issue_id})
        result = await manager.async_configure(form["flow_id"], {})
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": "action_failed"}
        assert result["description_placeholders"]["error"]
        assert issue(hass, issue_id)

    assert (config_dir / "local.txt").read_text() == "local\n"
    assert not (config_dir / "remote.txt").exists()
    assert "local.txt" not in remote_files(remote)


async def test_pending_issues_update_and_clear_on_refresh(
    hass: HomeAssistant, config_dir: Path, remote: Path
) -> None:
    entry = await setup_entry(hass, config_dir, remote)
    path = config_dir / "temporary.txt"
    path.write_text("test\n")
    await entry.runtime_data.async_refresh()
    pending = issue(hass, ISSUE_PENDING_CHANGES)
    assert pending and pending.translation_placeholders
    assert "temporary.txt" in pending.translation_placeholders["items"]

    second = config_dir / "second.txt"
    second.write_text("test\n")
    await entry.runtime_data.async_refresh()
    pending = issue(hass, ISSUE_PENDING_CHANGES)
    assert pending and pending.translation_placeholders
    assert pending.translation_placeholders["count"] == "2"
    assert "second.txt" in pending.translation_placeholders["items"]

    path.unlink()
    second.unlink()
    await entry.runtime_data.async_refresh()
    assert issue(hass, ISSUE_PENDING_CHANGES) is None


async def test_pending_changes_repair_limits_display(
    hass: HomeAssistant, config_dir: Path, remote: Path
) -> None:
    entry = await setup_entry(hass, config_dir, remote)
    for index in range(21):
        (config_dir / f"change-{index:02}.txt").write_text("test\n")
    await entry.runtime_data.async_refresh()

    pending = issue(hass, ISSUE_PENDING_CHANGES)
    assert pending and pending.translation_placeholders
    assert pending.translation_placeholders["count"] == "21"
    assert "change-19.txt" in pending.translation_placeholders["items"]
    assert "change-20.txt" not in pending.translation_placeholders["items"]
    assert "(+1)" in pending.translation_placeholders["items"]
