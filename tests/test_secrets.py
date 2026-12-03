# Unit tests (black-box) for the deployment story: every API key comes from the
# environment or Streamlit's secrets (the app's Secrets settings on Streamlit
# Community Cloud), and none is written into the code.
import io
import os
import re
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from services import usda

ROOT = Path(__file__).resolve().parents[1]


def no_secrets(key):
    raise usda.StreamlitSecretNotFoundError("no secrets file")


class UsdaKeyTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ)  # put the real environment back afterwards
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("USDA_API_KEY", None)

    def test_key_from_the_environment_comes_first(self):
        os.environ["USDA_API_KEY"] = " env-key "
        with patch("services.usda.secrets", SimpleNamespace(get=lambda key: "secret-key")):
            self.assertEqual(usda.get_api_key(), "env-key")

    def test_key_from_streamlit_secrets_comes_next(self):
        with patch("services.usda.secrets", SimpleNamespace(get=lambda key: "secret-key")):
            self.assertEqual(usda.get_api_key(), "secret-key")

    def test_demo_key_is_used_when_no_key_is_set(self):
        for secrets in (SimpleNamespace(get=lambda key: None), SimpleNamespace(get=no_secrets)):
            with self.subTest(secrets), patch("services.usda.secrets", secrets):
                self.assertEqual(usda.get_api_key(), usda.DEMO_KEY)

    @patch("services.usda.urlopen", return_value=io.BytesIO(b'{"foods": []}'))
    def test_the_key_is_sent_with_each_search(self, urlopen):
        os.environ["USDA_API_KEY"] = "env-key"
        usda.search_foods("rice")
        self.assertIn("api_key=env-key", urlopen.call_args.args[0].full_url)


class NoKeysInCodeTests(unittest.TestCase):
    def test_no_api_key_is_written_into_the_code(self):
        # an API key looks like a long run of letters and digits in quotes
        key = re.compile(r"[\"'][A-Za-z0-9]{32,}[\"']")
        files = [ROOT / "app.py", *ROOT.glob("services/*.py"), *ROOT.glob("views/*.py"),
                 *ROOT.glob("models/*.py"), *ROOT.glob("components/**/*.js")]
        for path in files:
            with self.subTest(path.name):
                self.assertIsNone(key.search(path.read_text(encoding="utf-8")))