"""Expose Scene Presets to Home Assistant's Assist / LLM API."""

import logging
import random

import probatio
from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm

from .const import DOMAIN
from .file_utils import PRESET_DATA
from .presets import apply_preset
from .util import resolve_targets

_LOGGER = logging.getLogger(__name__)

API_ID = "scene_presets"
API_NAME = "Scene Presets"

# Providers cache on the request prefix, which includes tool schemas, so keep
# this prompt and the schemas deterministic; volatile data (entity state, time)
# belongs in tool results.
API_PROMPT = (
    "Scene Presets lets you set a lighting mood or preset on lights, areas, floors, "
    "devices, or labels. Pass the user's mood or preset name directly to "
    "SetLightingScene; call ListScenePresets when you need the available moods or "
    "preset names."
)


def _categories_by_id() -> dict:
    return {c["id"]: c["name"] for c in PRESET_DATA.get("categories", [])}


def _find_preset_by_name(name: str) -> dict | None:
    name_lower = name.lower().strip()
    for preset in PRESET_DATA.get("presets", []):
        if preset.get("name", "").lower() == name_lower:
            return preset
    return None


def _find_preset_by_mood(mood: str) -> dict | None:
    mood_lower = mood.lower().strip()
    categories = _categories_by_id()
    matches = [
        p
        for p in PRESET_DATA.get("presets", [])
        if categories.get(p.get("categoryId", ""), "").lower() == mood_lower
    ]
    return random.choice(matches) if matches else None  # noqa: S311


def _lookup_preset(mood: str | None, preset_name: str | None):
    """Return (preset, error); exactly one of the two is set."""
    if mood:
        preset = _find_preset_by_mood(mood)
        if not preset:
            return None, {
                "error": f"No mood '{mood}' found.",
                "available_moods": sorted(_categories_by_id().values()),
            }
        return preset, None

    preset = _find_preset_by_name(preset_name) or _find_preset_by_mood(preset_name)
    if not preset:
        return None, {
            "error": f"No preset or mood named '{preset_name}' found. Call ListScenePresets to see available options.",
            "available_count": len(PRESET_DATA.get("presets", [])),
        }
    return preset, None


def _resolve_light_entity_ids(hass: HomeAssistant, args: dict) -> list:
    targets = {
        key: args[arg]
        for arg, key in (
            ("entity_ids", "entity_id"),
            ("device_ids", "device_id"),
            ("area_ids", "area_id"),
            ("floor_ids", "floor_id"),
            ("label_ids", "label_id"),
        )
        if args.get(arg)
    }
    return resolve_targets(hass, targets)


_TARGET_PARAMETERS = {
    probatio.Optional("entity_ids", description="Light entity IDs to target"): [str],
    probatio.Optional("area_ids", description="Area IDs to target"): [str],
    probatio.Optional("device_ids", description="Device IDs to target"): [str],
    probatio.Optional("floor_ids", description="Floor IDs to target"): [str],
    probatio.Optional("label_ids", description="Label IDs to target"): [str],
}


class ListScenePresetsTool(llm.Tool):
    """Tool to list available scene presets."""

    name = "ListScenePresets"
    title = "List scene presets"
    description = (
        "List all available scene presets with their names, IDs, and mood categories. "
        "Call this first to discover preset names before applying one."
    )
    annotations = llm.ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    integration = DOMAIN
    parameters = probatio.Schema({})

    async def async_call(self, hass, tool_input, llm_context) -> llm.ToolResult:
        self.parameters(tool_input.tool_args)
        categories = _categories_by_id()
        presets = [
            {
                "name": p["name"],
                "id": p["id"],
                "mood": categories.get(p.get("categoryId", ""), "Defaults"),
                **({"custom": True} if p.get("custom") else {}),
            }
            for p in PRESET_DATA.get("presets", [])
        ]
        return llm.ToolResult(
            data={"moods": sorted(categories.values()), "presets": presets}
        )


class SetLightingSceneTool(llm.Tool):
    """Tool to apply a scene preset to lights."""

    name = "SetLightingScene"
    title = "Set lighting scene"
    description = (
        "Set a lighting scene or mood on lights, areas, floors, devices, or labels. "
        "Provide mood or preset_name along with a target."
    )
    annotations = llm.ToolAnnotations(
        read_only=False, destructive=False, idempotent=False, open_world=False
    )
    integration = DOMAIN
    parameters = probatio.All(
        probatio.Schema(
            {
                probatio.Optional(
                    "mood",
                    description="Mood or ambiance category (e.g. 'Cozy', 'Party vibes'). Use instead of preset_name when the user describes an atmosphere.",
                ): str,
                probatio.Optional(
                    "preset_name",
                    description="Exact preset name (e.g. 'Relax', 'Arctic aurora'). Use instead of mood for a specific preset.",
                ): str,
                **_TARGET_PARAMETERS,
                probatio.Optional(
                    "brightness",
                    description="Override brightness (0-255). Omit to use preset default.",
                ): probatio.All(probatio.Coerce(int), probatio.Range(min=0, max=255)),
                probatio.Optional(
                    "dynamic",
                    description="Start an endlessly looping dynamic scene instead of a one-shot apply. Default false.",
                ): bool,
                probatio.Optional(
                    "interval",
                    description="Seconds between color changes for a dynamic scene (5-300). Default 60.",
                ): probatio.All(probatio.Coerce(int), probatio.Range(min=5, max=300)),
            }
        ),
        probatio.AtLeastOne("mood", "preset_name"),
    )

    def __init__(self, dynamic_scene_manager) -> None:
        super().__init__()
        self._dynamic_scene_manager = dynamic_scene_manager

    async def async_call(self, hass, tool_input, llm_context) -> llm.ToolResult:
        args = self.parameters(tool_input.tool_args)
        mood = args.get("mood")
        preset_name = args.get("preset_name")

        preset, err = _lookup_preset(mood, preset_name)
        if err:
            return llm.ToolResult(data=err, error=True)

        light_entity_ids = _resolve_light_entity_ids(hass, args)
        if not light_entity_ids:
            return llm.ToolResult(
                data={"error": "No matching light entities found for the given target"},
                error=True,
            )

        transition = 1
        brightness_override = args.get("brightness")
        is_dynamic = args.get("dynamic", False)

        if is_dynamic:
            for entity_id in light_entity_ids:
                self._dynamic_scene_manager.stop_all_for_entity_id(entity_id)

            self._dynamic_scene_manager.create_new(
                hass,
                {
                    "preset_id": preset["id"],
                    "light_entity_ids": light_entity_ids,
                    "brightness": brightness_override,
                    "transition": transition,
                    "shuffle": True,
                },
                args.get("interval", 60),
            )
        else:
            try:
                await apply_preset(
                    hass,
                    preset["id"],
                    light_entity_ids,
                    transition,
                    False,
                    False,
                    brightness_override,
                )
            except Exception as e:
                _LOGGER.exception("Error applying scene preset '%s'", preset["name"])
                return llm.ToolResult(data={"error": str(e)}, error=True)

        result = {
            "success": True,
            "preset": preset["name"],
            "dynamic": is_dynamic,
            "targets": light_entity_ids,
        }
        if mood:
            result["mood"] = mood
        return llm.ToolResult(data=result)


class StopDynamicScenesTool(llm.Tool):
    """Tool to stop dynamic scenes."""

    name = "StopDynamicScenes"
    title = "Stop dynamic scenes"
    description = (
        "Stop all active dynamic (looping) scenes on the specified lights, areas, "
        "floors, devices, or labels. Call with no target arguments to stop all "
        "dynamic scenes everywhere."
    )
    annotations = llm.ToolAnnotations(
        read_only=False, destructive=False, idempotent=False, open_world=False
    )
    integration = DOMAIN
    parameters = probatio.Schema(
        {
            **_TARGET_PARAMETERS,
            probatio.Optional(
                "stop_all",
                description="Set true to stop all dynamic scenes regardless of target",
            ): bool,
        }
    )

    def __init__(self, dynamic_scene_manager) -> None:
        super().__init__()
        self._dynamic_scene_manager = dynamic_scene_manager

    async def async_call(self, hass, tool_input, llm_context) -> llm.ToolResult:
        args = self.parameters(tool_input.tool_args)
        stop_all = args.get("stop_all", False)
        has_targets = any(
            args.get(k)
            for k in ("entity_ids", "area_ids", "device_ids", "floor_ids", "label_ids")
        )

        if stop_all or not has_targets:
            self._dynamic_scene_manager.stop_all()
            return llm.ToolResult(data={"success": True, "stopped": "all"})

        light_entity_ids = _resolve_light_entity_ids(hass, args)
        for entity_id in light_entity_ids:
            self._dynamic_scene_manager.stop_all_for_entity_id(entity_id)

        return llm.ToolResult(
            data={"success": True, "stopped_for": light_entity_ids}
        )


class ScenePresetsAPI(llm.API):
    """Scene Presets API for Home Assistant's Assist / LLM system."""

    def __init__(self, hass: HomeAssistant, dynamic_scene_manager) -> None:
        super().__init__(hass=hass, id=API_ID, name=API_NAME)
        self._dynamic_scene_manager = dynamic_scene_manager

    async def async_get_api_instance(self, llm_context: llm.LLMContext) -> llm.APIInstance:
        return llm.APIInstance(
            api=self,
            api_prompt=API_PROMPT,
            llm_context=llm_context,
            tools=[
                ListScenePresetsTool(),
                SetLightingSceneTool(self._dynamic_scene_manager),
                StopDynamicScenesTool(self._dynamic_scene_manager),
            ],
        )
