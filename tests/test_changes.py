import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from headsup import changes


class ChangesTest(unittest.TestCase):
    """Settings survive updates; the page lists what changed and flags anything touching them."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "data"
        self.cfg = Path(self.tmp.name) / "config.toml"
        self.cfg.write_text('[settings]\ntimezone = "America/New_York"\n')

    def tearDown(self):
        self.tmp.cleanup()

    def test_existing_install_sees_changes_since_before_tracking(self):
        sent = []
        items = changes.startup(self.data, self.cfg, lambda t, b: sent.append((t, b)))
        self.assertTrue(items and all(changes._v(i["version"]) > changes._v(changes.FIRST_TRACKED) for i in items))
        self.assertEqual(sent, [])  # nothing since 0.5.4 touches existing settings
        changes.mark_seen(self.data)
        self.assertEqual(changes.pending(self.data), [])

    def test_fresh_install_has_nothing_to_show(self):
        self.cfg.unlink()
        self.assertEqual(changes.startup(self.data, self.cfg), [])

    def test_new_version_backs_up_settings_and_tells_admins_what_to_check(self):
        changes.startup(self.data, self.cfg)
        changes.mark_seen(self.data)
        extra = [("9.9.9", "check", "people", "Big change", "Look at People.")]
        sent = []
        with mock.patch.object(changes, "__version__", "9.9.9"), mock.patch.object(changes, "CHANGES", changes.CHANGES + extra):
            items = changes.startup(self.data, self.cfg, lambda t, b: sent.append((t, b)))
            self.assertEqual([i["title"] for i in items], ["Big change"])
            self.assertEqual(changes.startup(self.data, self.cfg, lambda t, b: sent.append((t, b))), [])  # once per version
        self.assertEqual(len(sent), 1)
        self.assertIn("Big change", sent[0][1])
        backup = list((self.data / "config-backups").glob("*-before-v9.9.9.toml"))
        self.assertEqual(len(backup), 1)
        self.assertEqual(backup[0].read_text(), self.cfg.read_text())
        self.assertEqual(json.loads((self.data / "version.json").read_text())["running"], "9.9.9")

    def test_old_format_config_is_flagged(self):
        raw = {"people": [{"name": "Me", "places": ["work"]}]}
        self.assertEqual(changes.pending(self.data, raw)[0]["title"], "Schedules were converted")
