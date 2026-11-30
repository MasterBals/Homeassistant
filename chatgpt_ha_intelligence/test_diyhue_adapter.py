"""Security regression tests for the scoped diyHue adapter (no live HA required)."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import diyhue_adapter as adapter


class AdapterTests(unittest.TestCase):
    def test_explicit_light_only(self):
        for state, expected in [
            ({"entity_id": "light.example", "attributes": {"diyhue": "include"}}, True),
            ({"entity_id": "light.example", "attributes": {"diyhue": "exclude"}}, False),
            ({"entity_id": "light.example", "attributes": {}}, False),
            ({"entity_id": "switch.example", "attributes": {"diyhue": "include"}}, False),
            (None, False),
        ]:
            with self.subTest(state=state):
                self.assertEqual(adapter.included(state), expected)

    def test_valid_light_command(self):
        msg = {"type": "call_service", "id": 1, "domain": "light",
               "service": "turn_on", "service_data": {"entity_id": "light.example",
               "brightness": 100, "xy_color": [0.4, 0.3]}}
        self.assertEqual(adapter.light_command(msg)[:2], ("light.example", "turn_on"))

    def test_commands_cannot_target_other_domains_or_groups(self):
        base = {"type": "call_service", "id": 1, "domain": "light",
                "service": "turn_on", "service_data": {"entity_id": "light.example"}}
        for bad in [
            dict(base, domain="switch"),
            dict(base, service="toggle"),
            dict(base, target={"area_id": "any"}),
            dict(base, service_data={"entity_id": ["light.example"]}),
            dict(base, service_data={"entity_id": "all"}),
            dict(base, service_data={"entity_id": "switch.example"}),
            dict(base, service_data={"entity_id": "light.example", "area_id": "any"}),
            dict(base, service_data={"entity_id": "light.example", "device_id": "any"}),
        ]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                adapter.light_command(bad)

    def test_write_flags_and_local_key(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(adapter, "OPTIONS", root / "options.json"), patch.object(adapter, "KEY", root / "key"):
                adapter.OPTIONS.write_text(json.dumps({"write_enabled": True, "allow_service_calls": False}))
                self.assertFalse(adapter.writes_allowed())
                adapter.OPTIONS.write_text(json.dumps({"write_enabled": True, "allow_service_calls": True}))
                self.assertTrue(adapter.writes_allowed())
                self.assertEqual(adapter.local_key(), "")
                adapter.atomic_write(adapter.KEY, b"test-only-key\n")
                self.assertEqual(adapter.local_key(), "test-only-key")
                self.assertEqual(adapter.KEY.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
