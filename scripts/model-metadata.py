"""Refresh the limited offline fallback from models.dev. Builds use the checked-in file.

    uv run python scripts/model-metadata.py
    uv run python scripts/model-metadata.py --source /path/to/api.json

The same input produces the same output. Licensing: THIRD_PARTY_NOTICES.md, section 1.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from freehand import modelmetadata  # noqa: E402

URL = "https://models.dev/api.json"

# * Only the bundled fallback is curated. Catalog sync and endpoint discovery accept arbitrary model IDs.
FALLBACK = {
    "openai": (
        "gpt-5.3-codex", "gpt-5.4", "gpt-5.4-mini", "gpt-5.5", "gpt-5.6-sol", "gpt-6-astra", "gpt-6-sol",
        "gpt-6-luna", "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6.2-astra", "gpt-6.2-sol",
    ),
    "openrouter": (
        "anthropic/claude-opus-5.5", "anthropic/claude-sonnet-5.5", "anthropic/claude-haiku-5.5",
        "deepseek/deepseek-v4-pro", "deepseek/deepseek-v4-flash", "deepseek/deepseek-v4.1-flash",
        "deepseek/deepseek-v4.1-flash-1017", "openai/gpt-6.1-sol", "moonshotai/kimi-k3.1-pro",
    ),
    "kimi-coding": ("k3.2-flash", "k3.1-pro", "k3.1-pro-highspeed", "k3", "kimi-for-coding"),
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, help="Use a downloaded catalog instead of the network")
    parser.add_argument("--output", type=Path, default=ROOT / "src/freehand/model-metadata.json")
    args = parser.parse_args()
    if args.source:
        raw = args.source.read_bytes()
    else:
        request = urllib.request.Request(URL, headers={"User-Agent": "freehand-model-metadata"})
        with urllib.request.urlopen(request, timeout=60) as response:
            raw = response.read()
    catalog = json.loads(raw)
    available = modelmetadata.build(catalog) if isinstance(catalog, dict) else {}
    models = {name: available[name] for names in FALLBACK.values() for name in names if name in available}
    if not models:
        raise SystemExit("No model metadata found; the bundled snapshot was not changed.")
    levels = modelmetadata.build_efforts(catalog)
    efforts: dict[str, dict[str, str]] = {}
    for host, service in modelmetadata.HOST_PROVIDERS:
        for name in FALLBACK[service]:
            published = modelmetadata.efforts([levels], f"https://{host}", name)
            if name in models and published is not None:
                efforts.setdefault(service, {})[name] = " ".join(published)
    output = {"source": URL, "sha256": hashlib.sha256(raw).hexdigest(), "models": models,
              "efforts": efforts}
    args.output.write_text(json.dumps(output, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                           encoding="utf-8", newline="\n")
    print(f"{args.output}: {len(models)} models, {args.output.stat().st_size:,} bytes")


if __name__ == "__main__":
    main()
