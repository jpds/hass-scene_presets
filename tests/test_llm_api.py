"""Tests for the Scene Presets LLM API."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import probatio
from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm

from custom_components.scene_presets import llm_api
from custom_components.scene_presets.llm_api import (
    ListScenePresetsTool,
    ScenePresetsAPI,
    SetLightingSceneTool,
    StopDynamicScenesTool,
    _find_preset_by_mood,
    _find_preset_by_name,
    _lookup_preset,
)

SAMPLE_PRESET_DATA = {
    "categories": [
        {"id": "cat-defaults", "name": "Defaults"},
        {"id": "cat-cozy", "name": "Cozy"},
    ],
    "presets": [
        {"id": "uuid-relax", "name": "Relax", "categoryId": "cat-defaults"},
        {"id": "uuid-energize", "name": "Energize", "categoryId": "cat-defaults"},
        {"id": "uuid-cozy", "name": "Cozy Glow", "categoryId": "cat-cozy"},
    ],
}


@pytest.fixture(autouse=True)
def preset_data() -> dict:
    with patch.object(llm_api, "PRESET_DATA", SAMPLE_PRESET_DATA):
        yield SAMPLE_PRESET_DATA


@pytest.fixture
def mock_dynamic_scene_manager() -> MagicMock:
    return MagicMock()


def _tool_input(**kwargs) -> llm.ToolInput:
    return llm.ToolInput(tool_name="test", tool_args=kwargs)


def test_find_preset_by_name_case_insensitive() -> None:
    assert _find_preset_by_name("relax")["id"] == "uuid-relax"
    assert _find_preset_by_name("COZY GLOW")["id"] == "uuid-cozy"


def test_find_preset_by_name_not_found() -> None:
    assert _find_preset_by_name("Nonexistent") is None


def test_find_preset_by_mood_matches_category() -> None:
    preset = _find_preset_by_mood("cozy")
    assert preset["id"] == "uuid-cozy"


def test_find_preset_by_mood_not_found() -> None:
    assert _find_preset_by_mood("Nonexistent") is None


def test_lookup_preset_by_mood_unknown() -> None:
    preset, err = _lookup_preset("Nonexistent", None)
    assert preset is None
    assert "error" in err
    assert err["available_moods"] == ["Cozy", "Defaults"]


def test_lookup_preset_by_name_unknown() -> None:
    preset, err = _lookup_preset(None, "Nonexistent")
    assert preset is None
    assert "Nonexistent" in err["error"]


def test_lookup_preset_by_name_falls_back_to_mood() -> None:
    preset, err = _lookup_preset(None, "Cozy")
    assert err is None
    assert preset["id"] == "uuid-cozy"


async def test_list_presets_returns_all(
    mock_hass: HomeAssistant, llm_context: llm.LLMContext
) -> None:
    tool = ListScenePresetsTool()
    result = await tool.async_call(mock_hass, _tool_input(), llm_context)

    assert result.data["moods"] == ["Cozy", "Defaults"]
    presets = result.data["presets"]
    assert len(presets) == 3
    relax = next(p for p in presets if p["name"] == "Relax")
    assert relax["id"] == "uuid-relax"
    assert relax["mood"] == "Defaults"


async def test_set_scene_no_mood_or_name(
    mock_hass: HomeAssistant,
    llm_context: llm.LLMContext,
    mock_dynamic_scene_manager: MagicMock,
) -> None:
    tool = SetLightingSceneTool(mock_dynamic_scene_manager)
    with pytest.raises(probatio.Invalid, match="at least one"):
        await tool.async_call(
            mock_hass, _tool_input(area_ids=["bedroom"]), llm_context
        )


async def test_set_scene_unknown_preset(
    mock_hass: HomeAssistant,
    llm_context: llm.LLMContext,
    mock_dynamic_scene_manager: MagicMock,
) -> None:
    tool = SetLightingSceneTool(mock_dynamic_scene_manager)
    result = await tool.async_call(
        mock_hass,
        _tool_input(preset_name="Does Not Exist", entity_ids=["light.x"]),
        llm_context,
    )
    assert result.error is True
    assert "Does Not Exist" in result.data["error"]


async def test_set_scene_no_matching_entities(
    mock_hass: HomeAssistant,
    llm_context: llm.LLMContext,
    mock_dynamic_scene_manager: MagicMock,
) -> None:
    tool = SetLightingSceneTool(mock_dynamic_scene_manager)
    with patch.object(llm_api, "resolve_targets", return_value=[]):
        result = await tool.async_call(
            mock_hass,
            _tool_input(preset_name="Relax", area_ids=["nonexistent"]),
            llm_context,
        )
    assert result.error is True
    assert "No matching light entities" in result.data["error"]


async def test_set_scene_apply_one_shot(
    mock_hass: HomeAssistant,
    llm_context: llm.LLMContext,
    mock_dynamic_scene_manager: MagicMock,
) -> None:
    tool = SetLightingSceneTool(mock_dynamic_scene_manager)
    with (
        patch.object(llm_api, "resolve_targets", return_value=["light.bedroom"]),
        patch.object(llm_api, "apply_preset", new=AsyncMock()) as mock_apply,
    ):
        result = await tool.async_call(
            mock_hass,
            _tool_input(preset_name="Relax", area_ids=["bedroom"], brightness=128),
            llm_context,
        )

    assert result.data == {
        "success": True,
        "preset": "Relax",
        "dynamic": False,
        "targets": ["light.bedroom"],
    }
    mock_apply.assert_awaited_once_with(
        mock_hass, "uuid-relax", ["light.bedroom"], 1, False, False, 128
    )
    mock_dynamic_scene_manager.create_new.assert_not_called()


async def test_set_scene_apply_by_mood(
    mock_hass: HomeAssistant,
    llm_context: llm.LLMContext,
    mock_dynamic_scene_manager: MagicMock,
) -> None:
    tool = SetLightingSceneTool(mock_dynamic_scene_manager)
    with (
        patch.object(llm_api, "resolve_targets", return_value=["light.x"]),
        patch.object(llm_api, "apply_preset", new=AsyncMock()),
    ):
        result = await tool.async_call(
            mock_hass, _tool_input(mood="Cozy", entity_ids=["light.x"]), llm_context
        )

    assert result.data["mood"] == "Cozy"
    assert result.data["preset"] == "Cozy Glow"


async def test_set_scene_apply_error(
    mock_hass: HomeAssistant,
    llm_context: llm.LLMContext,
    mock_dynamic_scene_manager: MagicMock,
) -> None:
    tool = SetLightingSceneTool(mock_dynamic_scene_manager)
    with (
        patch.object(llm_api, "resolve_targets", return_value=["light.x"]),
        patch.object(
            llm_api,
            "apply_preset",
            new=AsyncMock(side_effect=Exception("zigbee timeout")),
        ),
    ):
        result = await tool.async_call(
            mock_hass,
            _tool_input(preset_name="Relax", entity_ids=["light.x"]),
            llm_context,
        )

    assert result.error is True
    assert "zigbee timeout" in result.data["error"]


async def test_set_scene_dynamic_stops_existing_and_creates_new(
    mock_hass: HomeAssistant,
    llm_context: llm.LLMContext,
    mock_dynamic_scene_manager: MagicMock,
) -> None:
    tool = SetLightingSceneTool(mock_dynamic_scene_manager)
    with patch.object(
        llm_api, "resolve_targets", return_value=["light.a", "light.b"]
    ):
        result = await tool.async_call(
            mock_hass,
            _tool_input(
                preset_name="Cozy Glow",
                area_ids=["living_room"],
                dynamic=True,
                interval=30,
            ),
            llm_context,
        )

    assert result.data["dynamic"] is True
    assert mock_dynamic_scene_manager.stop_all_for_entity_id.call_args_list == [
        ((("light.a",)),),
        ((("light.b",)),),
    ]
    mock_dynamic_scene_manager.create_new.assert_called_once_with(
        mock_hass,
        {
            "preset_id": "uuid-cozy",
            "light_entity_ids": ["light.a", "light.b"],
            "brightness": None,
            "transition": 1,
            "shuffle": True,
        },
        30,
    )


async def test_set_scene_dynamic_default_interval(
    mock_hass: HomeAssistant,
    llm_context: llm.LLMContext,
    mock_dynamic_scene_manager: MagicMock,
) -> None:
    tool = SetLightingSceneTool(mock_dynamic_scene_manager)
    with patch.object(llm_api, "resolve_targets", return_value=["light.x"]):
        await tool.async_call(
            mock_hass,
            _tool_input(preset_name="Relax", entity_ids=["light.x"], dynamic=True),
            llm_context,
        )

    assert mock_dynamic_scene_manager.create_new.call_args[0][2] == 60


async def test_stop_scenes_no_targets_stops_all(
    mock_hass: HomeAssistant,
    llm_context: llm.LLMContext,
    mock_dynamic_scene_manager: MagicMock,
) -> None:
    tool = StopDynamicScenesTool(mock_dynamic_scene_manager)
    result = await tool.async_call(mock_hass, _tool_input(), llm_context)

    assert result.data == {"success": True, "stopped": "all"}
    mock_dynamic_scene_manager.stop_all.assert_called_once()


async def test_stop_scenes_stop_all_flag(
    mock_hass: HomeAssistant,
    llm_context: llm.LLMContext,
    mock_dynamic_scene_manager: MagicMock,
) -> None:
    tool = StopDynamicScenesTool(mock_dynamic_scene_manager)
    result = await tool.async_call(
        mock_hass,
        _tool_input(entity_ids=["light.x"], stop_all=True),
        llm_context,
    )

    assert result.data == {"success": True, "stopped": "all"}
    mock_dynamic_scene_manager.stop_all.assert_called_once()


async def test_stop_scenes_targeted(
    mock_hass: HomeAssistant,
    llm_context: llm.LLMContext,
    mock_dynamic_scene_manager: MagicMock,
) -> None:
    tool = StopDynamicScenesTool(mock_dynamic_scene_manager)
    with patch.object(
        llm_api, "resolve_targets", return_value=["light.a", "light.b"]
    ):
        result = await tool.async_call(
            mock_hass, _tool_input(area_ids=["bedroom"]), llm_context
        )

    assert result.data == {"success": True, "stopped_for": ["light.a", "light.b"]}
    mock_dynamic_scene_manager.stop_all.assert_not_called()
    assert mock_dynamic_scene_manager.stop_all_for_entity_id.call_count == 2


def test_resolve_light_entity_ids_maps_plural_args(mock_hass: HomeAssistant) -> None:
    """resolve_targets takes singular keys; the tool schema is plural."""
    with patch.object(
        llm_api, "resolve_targets", return_value=["light.x"]
    ) as resolve_targets:
        result = llm_api._resolve_light_entity_ids(
            mock_hass,
            {
                "entity_ids": ["light.a"],
                "area_ids": ["bedroom"],
                "device_ids": ["device-1"],
                "floor_ids": ["ground"],
                "label_ids": ["night"],
            },
        )

    assert result == ["light.x"]
    resolve_targets.assert_called_once_with(
        mock_hass,
        {
            "entity_id": ["light.a"],
            "device_id": ["device-1"],
            "area_id": ["bedroom"],
            "floor_id": ["ground"],
            "label_id": ["night"],
        },
    )


async def test_api_instance_exposes_three_tools(
    mock_hass: HomeAssistant,
    llm_context: llm.LLMContext,
    mock_dynamic_scene_manager: MagicMock,
) -> None:
    api = ScenePresetsAPI(mock_hass, mock_dynamic_scene_manager)
    instance = await api.async_get_api_instance(llm_context)

    assert {t.name for t in instance.tools} == {
        "ListScenePresets",
        "SetLightingScene",
        "StopDynamicScenes",
    }
    assert {t.title for t in instance.tools} == {
        "List scene presets",
        "Set lighting scene",
        "Stop dynamic scenes",
    }
    assert all(t.integration == "scene_presets" for t in instance.tools)
    assert instance.api_prompt == llm_api.API_PROMPT


def _prompt_prefix(instance: llm.APIInstance) -> tuple[str, list[tuple]]:
    return (
        instance.api_prompt,
        [
            (
                tool.name,
                tool.title,
                tool.description,
                json.dumps(probatio.to_openapi(tool.parameters)),
            )
            for tool in instance.tools
        ],
    )


async def test_prompt_prefix_is_independent_of_presets(
    mock_hass: HomeAssistant,
    llm_context: llm.LLMContext,
    mock_dynamic_scene_manager: MagicMock,
) -> None:
    """Cached prefix must not embed preset data or vary between identical calls."""
    api = ScenePresetsAPI(mock_hass, mock_dynamic_scene_manager)
    modified_presets = {
        "categories": [{"id": "cat-party", "name": "Party"}],
        "presets": [
            {"id": "uuid-new", "name": "Brand New Preset", "categoryId": "cat-party"}
        ],
    }

    baseline = _prompt_prefix(await api.async_get_api_instance(llm_context))
    repeated = _prompt_prefix(await api.async_get_api_instance(llm_context))
    with patch.object(llm_api, "PRESET_DATA", modified_presets):
        changed = _prompt_prefix(await api.async_get_api_instance(llm_context))

    assert repeated == baseline
    assert changed == baseline
