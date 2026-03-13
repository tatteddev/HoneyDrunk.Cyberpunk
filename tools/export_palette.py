#!/usr/bin/env python3
"""
Export the Honeypunk palette (docs/palette.md) to formats usable by other editors.

Supported formats:
    lua   – Lua table for Neovim colorschemes
    json  – JSON object for VS Code / generic tooling
    toml  – TOML table (Helix, Zed, etc.)

Usage:
    python tools/export_palette.py                         # Lua to stdout
    python tools/export_palette.py --format lua -o palette.lua
    python tools/export_palette.py --format json -o palette.json
    python tools/export_palette.py --format toml -o palette.toml
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional


def parse_palette_md(palette_path: Path) -> List[Dict[str, str]]:
    """Return an ordered list of {name, key, hex, usage} dicts from palette.md."""
    with palette_path.open("r", encoding="utf-8") as fh:
        content = fh.read()

    entries: List[Dict[str, str]] = []
    hex_pattern = re.compile(
        r"^\|\s*([^|]+?)\s*\|\s*(#[0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?)\s*\|\s*([^|]*?)\s*\|"
    )
    for line in content.splitlines():
        m = hex_pattern.match(line)
        if m:
            name = m.group(1).strip()
            # Convert "Electric Blue 80%" -> "electric_blue_80"
            key = re.sub(r"[^a-zA-Z0-9]+", "_", name).strip("_").lower()
            key = re.sub(r"_+", "_", key)
            entries.append({
                "name": name,
                "key": key,
                "hex": m.group(2).upper(),
                "usage": m.group(3).strip(),
            })
    return entries


def emit_lua(entries: List[Dict[str, str]]) -> str:
    """Produce a Lua module returning a palette table."""
    lines = [
        "-- Honeypunk palette",
        "-- MIT License — https://github.com/tatteddev/Honeypunk",
        "--",
        "-- Usage in a Neovim colorscheme:",
        "--   local p = require('honeypunk.palette')",
        "--   vim.api.nvim_set_hl(0, 'Function', { fg = p.neon_yellow })",
        "",
        "local palette = {",
    ]
    for e in entries:
        comment = f"  -- {e['usage']}" if e["usage"] else ""
        lines.append(f'  {e["key"]} = "{e["hex"]}",{comment}')
    lines.append("}")
    lines.append("")
    lines.append("return palette")
    lines.append("")
    return "\n".join(lines)


def emit_json(entries: List[Dict[str, str]]) -> str:
    obj = {e["key"]: e["hex"] for e in entries}
    return json.dumps(obj, indent=2) + "\n"


def emit_toml(entries: List[Dict[str, str]]) -> str:
    lines = [
        "# Honeypunk palette",
        "# MIT License — https://github.com/tatteddev/Honeypunk",
        "",
        "[palette]",
    ]
    for e in entries:
        comment = f"  # {e['usage']}" if e["usage"] else ""
        lines.append(f'{e["key"]} = "{e["hex"]}"{comment}')
    lines.append("")
    return "\n".join(lines)


FORMATTERS = {
    "lua": emit_lua,
    "json": emit_json,
    "toml": emit_toml,
}


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Export the Honeypunk palette to Lua, JSON, or TOML."
    )
    ap.add_argument(
        "--format", "-f",
        choices=FORMATTERS.keys(),
        default="lua",
        help="Output format (default: lua).",
    )
    ap.add_argument(
        "-o", "--output",
        default=None,
        help="Output file path (default: stdout).",
    )
    args = ap.parse_args(argv if argv is not None else sys.argv[1:])

    root = Path(__file__).resolve().parents[1]
    palette_path = root / "docs" / "palette.md"

    if not palette_path.exists():
        print(f"Error: {palette_path} not found", file=sys.stderr)
        return 1

    entries = parse_palette_md(palette_path)
    if not entries:
        print("Warning: no palette entries found in palette.md", file=sys.stderr)

    text = FORMATTERS[args.format](entries)

    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
        print(f"Wrote {args.output} ({len(entries)} colors)", file=sys.stderr)
    else:
        sys.stdout.write(text)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
