"""Bundled sample failures — one per category — so the demo works with no
GitHub, no token and no model key. Source snippets are included for the
deterministic categories so the safe-fix patch can be shown live."""
from __future__ import annotations

from pathlib import Path

_LOG_DIR = Path(__file__).resolve().parent.parent / "demo" / "sample_logs"

SAMPLE_SOURCES: dict[str, dict[str, str]] = {
    "lint_format": {
        "app/main.py": "import json\nimport sys\nimport os\n\n\ndef main():\n    print(json.dumps({'ok': True}), sys.version)\n",
    },
    "compile_type": {
        "app/worker.py": "def main():\n    print(os.environ['HOME'])\n\n\nif __name__ == '__main__':\n    main()\n",
    },
    "config": {
        ".github/workflows/ci.yml": (
            "name: CI\non: [push]\njobs:\n  test:\n    runs-on: ubuntu-latest\n"
            "    steps:\n      - uses: actions/setup-python@v5\n"
            "        with:\n          pythn-version: '3.12'\n"
        ),
    },
}

LABELS = {
    "lint_format": "Lint / format (unused import)",
    "compile_type": "Compile / type (missing import)",
    "test_failure": "Test failure (pytest assertion)",
    "dependency": "Dependency (version does not exist)",
    "config": "Config (typo'd workflow key)",
    "flaky_network": "Flaky / network (registry timeout)",
    "unknown": "Unknown (no pattern matches)",
}


def list_samples() -> list[dict[str, str]]:
    return [{"name": name, "label": label} for name, label in LABELS.items()]


def load_sample(name: str) -> tuple[str, dict[str, str]] | None:
    if name not in LABELS:
        return None
    path = _LOG_DIR / f"{name}.log"
    if not path.exists():
        return None
    return path.read_text(encoding="utf-8"), SAMPLE_SOURCES.get(name, {})
