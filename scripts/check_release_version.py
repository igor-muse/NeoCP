#!/usr/bin/env python3
"""Refuse a release whose tag, package version and generated MIDI Remote script disagree.

The one version source is neocp/__init__.py (__version__): pyproject.toml reads it (hatch dynamic version)
and scripts/build_midi_remote.py writes it into the script. Usage (after build_midi_remote.py):

    python scripts/check_release_version.py v1.3.4
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "neocp" / "midi_remote" / "NeoCP" / "Bridge" / "NeoCP_Bridge.js"


def problems(tag: str, root: Path = ROOT) -> list:
    out = []
    m = re.fullmatch(r"v?(\d+\.\d+\.\d+(?:[.-]?(?:a|b|rc|post|dev)\d*)?)", tag.strip())
    if not m:
        return [f"tag {tag!r} is not v<major>.<minor>.<patch>"]
    want = m.group(1)
    pkg = re.search(r'__version__ = "([^"]+)"', (root / "neocp" / "__init__.py").read_text(encoding="utf-8"))
    if not pkg or pkg.group(1) != want:
        out.append(f"neocp/__init__.py has {pkg.group(1) if pkg else 'no __version__'}, the tag says {want}")
    py = (root / "pyproject.toml").read_text(encoding="utf-8")
    if re.search(r'^version\s*=', py, re.M) or 'dynamic = ["version"]' not in py:
        out.append("pyproject.toml must take the version from neocp/__init__.py (dynamic), not state its own")
    script = root / SCRIPT.relative_to(ROOT)
    sv = re.search(r"var SCRIPT_VERSION = \"([^\"]+)\"", script.read_text(encoding="utf-8")) if script.exists() else None
    if not sv or sv.group(1) != want:
        out.append(f"the built MIDI Remote script has {sv.group(1) if sv else 'no version'}, the tag says {want}: "
                   "run scripts/build_midi_remote.py")
    return out


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    bad = problems(sys.argv[1])
    if bad:
        raise SystemExit("release refused:\n- " + "\n- ".join(bad))
    print(f"version {sys.argv[1]} is consistent")


if __name__ == "__main__":
    main()
