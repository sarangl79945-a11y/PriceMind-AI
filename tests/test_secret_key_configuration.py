import os
import subprocess
import sys
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
TEST_SECRET = "test-only-pricemind-secret-key"


class SecretKeyStartupTests(unittest.TestCase):
    def _import_app(self, secret_key=None):
        environment = os.environ.copy()
        environment.pop("SECRET_KEY", None)
        environment["PYTHON_DOTENV_DISABLED"] = "1"
        environment["PYTHONUTF8"] = "1"
        if secret_key is not None:
            environment["SECRET_KEY"] = secret_key
        return subprocess.run(
            [sys.executable, "-c", "import app"],
            cwd=PROJECT_ROOT,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_application_refuses_to_start_without_secret_key(self):
        result = self._import_app()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SECRET_KEY is required", result.stderr)
        self.assertIn(".env", result.stderr)
        self.assertIn("production environment", result.stderr)

    def test_application_refuses_to_start_with_insecure_fallback(self):
        result = self._import_app("dev-secret-key-change-me")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("insecure development value", result.stderr)
        self.assertNotIn("dev-secret-key-change-me", result.stderr)

    def test_application_starts_with_a_configured_secret_key(self):
        result = self._import_app(TEST_SECRET)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(TEST_SECRET, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
