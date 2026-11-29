"""Test configuration for the Scene Presets integration."""

from unittest.mock import MagicMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm


@pytest.fixture
def mock_hass() -> HomeAssistant:
    return MagicMock(spec=HomeAssistant)


@pytest.fixture
def llm_context() -> llm.LLMContext:
    return llm.LLMContext(
        platform="test", context=None, language="en", assistant=None, device_id=None
    )
