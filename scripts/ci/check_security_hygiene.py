"""CI security hygiene, image-pinning, and migration-manifest audit."""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]

_PEM_RE = re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----")
_OPENAI_PROJ_KEY_RE = re.compile(r"\bsk-(?:proj|svcacct|admin)-[A-Za-z0-9_-]{16,}\b")
_GENERIC_SK_RE = re.compile(r"\bsk-(?!(?:test|fake|dummy|mock|example|live-secret|should-be-redacted))[A-Za-z0-9]{24,}\b")
_IMAGE_LATEST_RE = re.compile(r"(?:image\s*:\s*|FROM\s+)([^\s#@]+:latest)\b")


def _tracked_files(root: Path) -> list[Path]:
    out = subprocess.check_output(["git", "ls-files"], cwd=root, text=True)
    return [root / line.strip() for line in out.splitlines() if line.strip()]


def scan_repo(root: Path = ROOT, files: list[Path] | None = None) -> list[str]:
    violations: list[str] = []
    targets = files if files is not None else _tracked_files(root)

    for path in targets:
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue

        # 1. Check compose files & Dockerfiles for mutable :latest tags
        if rel in ("compose.yaml", "compose.production.yaml") or path.name.endswith("Dockerfile") or path.name.startswith("Dockerfile"):
            for lineno, line in enumerate(text.splitlines(), start=1):
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                m = _IMAGE_LATEST_RE.search(line)
                if m:
                    violations.append(f"{rel}:{lineno}: mutable image tag forbidden ({m.group(1)})")

        # 2. Check for PEM private keys or live API tokens outside hygiene scanner itself
        if rel == "scripts/ci/check_security_hygiene.py":
            continue
        is_test_or_doc = "/tests/" in f"/{rel}" or rel.startswith("docs/") or rel.startswith("scripts/security/") or rel.startswith("scripts/tests/")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if _PEM_RE.search(line):
                violations.append(f"{rel}:{lineno}: private key header detected")
            if _OPENAI_PROJ_KEY_RE.search(line):
                violations.append(f"{rel}:{lineno}: live OpenAI-style key pattern detected")
            if not is_test_or_doc and _GENERIC_SK_RE.search(line):
                low = line.lower()
                if not any(marker in low for marker in ("test", "example", "placeholder", "replace", "dummy", "redacted", "fixture")):
                    violations.append(f"{rel}:{lineno}: potential hardcoded secret key detected")

    # 3. Verify every SQL migration file is registered in manifest.json
    manifest_path = root / "backend/deploy/migrations/manifest.json"
    sql_dir = root / "backend/deploy/migrations/sql"
    if manifest_path.is_file() and sql_dir.is_dir():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        registered = {entry["source"] for entry in manifest.get("migrations", [])}
        for sql_file in sorted(sql_dir.glob("*.sql")):
            rel_sql = sql_file.relative_to(root).as_posix()
            if rel_sql not in registered:
                violations.append(f"{rel_sql}: unregistered migration SQL missing from manifest.json")

    return violations


def main() -> int:
    violations = scan_repo(ROOT)
    print(json.dumps({"ok": not violations, "violation_count": len(violations), "violations": violations}, ensure_ascii=False))
    return 0 if not violations else 1


if __name__ == "__main__":
    raise SystemExit(main())
