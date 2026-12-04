"""Unit tests for CI security hygiene scanner."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

_SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(_SCRIPTS_DIR / "ci") not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR / "ci"))

import check_security_hygiene  # noqa: E402


class SecurityHygieneTest(unittest.TestCase):
    def test_repository_head_passes_security_hygiene_scan(self):
        violations = check_security_hygiene.scan_repo()
        self.assertEqual([], violations)

    def test_scanner_rejects_latest_tag_pem_key_and_unregistered_sql(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "compose.yaml").write_text("services:\n  app:\n    image: foo/bar:latest\n", encoding="utf-8")
            pem_marker = "-----BEGIN " + "RSA PRIVATE KEY-----"
            (root / "secret.py").write_text(f'KEY = "{pem_marker}"\n', encoding="utf-8")
            (root / "backend/deploy/migrations/sql").mkdir(parents=True)
            (root / "backend/deploy/migrations/manifest.json").write_text(json.dumps({"format": 1, "migrations": []}), encoding="utf-8")
            sql_file = root / "backend/deploy/migrations/sql/customer_db_999_unregistered.sql"
            sql_file.write_text("SELECT 1;\n", encoding="utf-8")

            violations = check_security_hygiene.scan_repo(
                root,
                files=[root / "compose.yaml", root / "secret.py"],
            )
            joined = "\n".join(violations)
            self.assertIn("foo/bar:latest", joined)
            self.assertIn("private key", joined)
            self.assertIn("customer_db_999_unregistered.sql", joined)


if __name__ == "__main__":
    unittest.main()
