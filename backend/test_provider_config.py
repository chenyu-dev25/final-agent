"""FA's provider editor only owns the FA configuration file."""
import json
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch


class ProviderSettingsTests(unittest.TestCase):
    def test_legacy_pi_opt_in_is_ignored_even_when_reposted(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # Provider paths are resolved at import time. Never use a real Pi home here.
        with patch.object(Path, "home", return_value=root):
            provider = runpy.run_path(str(Path(__file__).with_name("provider_config.py")))
        pi = root / ".pi/agent/models.json"
        pi.parent.mkdir(parents=True)
        pi.write_text('{"providers":{}}')
        path = root / ".fa/provider.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"syncPi": True, "apiKey": "test-key"}))
        self.assertNotIn("syncPi", provider["public_provider_view"]())
        saved = provider["save_provider_config"](dict(
            preset="custom", baseUrl="https://example.test/v1", routerModel="demo",
            apiKey="test-key", syncPi=True))
        self.assertEqual(pi.read_text(), '{"providers":{}}')
        self.assertEqual(saved, json.loads(path.read_text()))
        self.assertNotIn("syncPi", saved)
        self.assertNotIn("piSynced", saved)
        self.assertNotIn("apiKey", provider["public_provider_view"]())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
