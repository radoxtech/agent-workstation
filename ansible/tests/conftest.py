"""Makes the filters and all three apps importable from any one app's environment.

The apps share their runtime dependencies, so one environment is enough:
    cd ansible && uv run --locked --project ../apps/llm-proxy pytest tests
"""
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
for path in (REPO / "ansible" / "filter_plugins", *sorted((REPO / "apps").glob("*/src"))):
    sys.path.insert(0, str(path))
