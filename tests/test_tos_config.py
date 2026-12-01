import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app import config


class TosConfigTests(unittest.TestCase):
    def test_missing_local_file_is_optional(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(config._load_tos_config(str(Path(directory) / "missing.json")), {})

    def test_local_json_and_environment_priority(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tos.local.json"
            path.write_text('{"TOS_ACCESS_KEY": "local-test-key", "TOS_ENABLED": false}')
            local = config._load_tos_config(str(path))
            with patch.object(config, "_TOS_CONFIG", local), patch.dict(os.environ, {}, clear=True):
                self.assertEqual(config._tos_value("TOS_ACCESS_KEY", ""), "local-test-key")
                self.assertEqual(config._tos_value("TOS_ENABLED", "1"), "")
                self.assertEqual(config._tos_value("TOS_SECRET_KEY", ""), "")
                with patch.dict(os.environ, {"TOS_ACCESS_KEY": "environment-test-key"}):
                    self.assertEqual(config._tos_value("TOS_ACCESS_KEY", ""), "environment-test-key")

    def test_non_object_local_config_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tos.local.json"
            path.write_text('[]')
            with self.assertRaises(ValueError):
                config._load_tos_config(str(path))


if __name__ == "__main__":
    unittest.main()
