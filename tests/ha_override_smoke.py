"""Offline smoke test for the vendored Home Assistant override on Python 3.14."""

from importlib.metadata import distribution
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.climate import (
    PRESET_BOOST,
    PRESET_ECO,
    HVACAction,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntries, ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from custom_components import daikin
from custom_components.daikin import climate, sensor, switch
import pydaikin
from pydaikin.daikin_brp084 import DaikinBRP084


class TestOverride(IsolatedAsyncioTestCase):
    """Load real HA entities and the coordinator, without a device or HA server."""

    def test_installed_library_matches_manifest(self):
        """Reject a floating ref or an accidental import from a local checkout."""
        manifest = json.loads(
            Path(daikin.__file__).with_name("manifest.json").read_text(encoding="utf-8")
        )
        (requirement,) = manifest["requirements"]
        revision = requirement.rsplit("@", 1)[-1]
        self.assertRegex(revision, r"^[0-9a-f]{40}$")
        library = distribution("pydaikin")
        source = json.loads(library.read_text("direct_url.json"))
        self.assertEqual(source["vcs_info"]["commit_id"], revision)
        self.assertEqual(
            Path(pydaikin.__file__).resolve(),
            library.locate_file("pydaikin/__init__.py").resolve(),
        )

    async def test_brp084_setup_and_refresh(self):
        """Exercise the config entry, stable entity IDs, presets and polling."""
        directory = self.enterContext(TemporaryDirectory())
        hass = HomeAssistant(directory)
        hass.config_entries = ConfigEntries(hass, {})
        mac = "001122334455"
        entry = ConfigEntry(
            version=1,
            minor_version=1,
            domain="daikin",
            title="Mock Daikin",
            data={"host": "127.0.0.1", "mac": mac},
            options={},
            source="user",
            unique_id=mac,
            discovery_keys=MappingProxyType({}),
            subentries_data=(),
            state=ConfigEntryState.SETUP_IN_PROGRESS,
        )
        device = DaikinBRP084("127.0.0.1", session=MagicMock())
        device.values.update(
            {
                "mac": mac,
                "ver": "3_12_3",
                "pow": "1",
                "mode": "cool",
                "working": 1,
                "idu_delta_d_command": 9,
                "econo": "on",
                "powerful": "off",
                "adv": "econo",
            }
        )
        device.update_status = AsyncMock()
        self.enterContext(
            patch.object(daikin, "DaikinFactory", AsyncMock(return_value=device))
        )
        self.enterContext(patch.object(daikin, "async_get_clientsession"))
        self.enterContext(patch.object(daikin, "client_context_no_verify"))
        self.enterContext(patch.object(daikin.dr, "async_get"))
        self.enterContext(patch.object(daikin.er, "async_get"))
        forward = self.enterContext(
            patch.object(
                ConfigEntries, "async_forward_entry_setups", new_callable=AsyncMock
            )
        )
        self.assertTrue(await daikin.async_setup_entry(hass, entry))
        self.addAsyncCleanup(entry.runtime_data.async_shutdown)
        device.update_status.assert_awaited_once()
        forward.assert_awaited_once_with(
            entry, [Platform.CLIMATE, Platform.SENSOR, Platform.SWITCH]
        )

        entities = []
        for platform in (climate, sensor, switch):
            await platform.async_setup_entry(hass, entry, entities.extend)
        by_id = {entity.unique_id: entity for entity in entities}
        self.assertEqual(len(by_id), len(entities))
        head = by_id[mac]
        delta = by_id[f"{mac}-idu_delta_d_command"]
        self.assertEqual(head.hvac_mode, HVACMode.COOL)
        self.assertEqual(head.hvac_action, HVACAction.COOLING)
        self.assertEqual(head.preset_mode, PRESET_ECO)
        self.assertIn(PRESET_BOOST, head.preset_modes)
        self.assertEqual(delta.native_value, 9)

        device.values.update({"working": None, "idu_delta_d_command": None})
        await entry.runtime_data.async_refresh()
        self.assertIsNone(head.hvac_action)
        self.assertIsNone(delta.native_value)
        device.values.update({"mode": "hot"})
        self.assertIsNone(head.hvac_action)
        device.values.update({"pow": "0", "mode": "off"})
        self.assertEqual(head.hvac_action, HVACAction.OFF)
        device.values.update({"pow": "1", "mode": "hot", "working": 1})
        self.assertEqual(head.hvac_action, HVACAction.HEATING)
        device.values.update(
            {"working": 0, "idu_delta_d_command": 0, "adv": "powerful"}
        )
        await entry.runtime_data.async_refresh()
        self.assertEqual(head.hvac_action, HVACAction.IDLE)
        self.assertEqual(delta.native_value, 0)
        self.assertEqual(head.preset_mode, PRESET_BOOST)
