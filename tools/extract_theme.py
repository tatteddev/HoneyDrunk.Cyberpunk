#!/usr/bin/env python3
"""
Extract an existing Visual Studio theme (.vsix or .pkgdef) into Honeypunk YAML format.

This reverses the build_vsix.py process: reads the binary pkgdef data, decodes
section entries, and writes a Honeypunk-compatible YAML file that can be edited
and rebuilt.

Usage:
    python tools/extract_theme.py -i MyTheme.vsix -o MyTheme.yaml
    python tools/extract_theme.py -i extension.pkgdef -o MyTheme.yaml
    python tools/extract_theme.py -i MyTheme.vsix          # writes to stdout
"""

from __future__ import annotations

import argparse
import os
import re
import struct
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    from ruamel.yaml import YAML
except ImportError:
    YAML = None  # type: ignore[assignment,misc]
    try:
        import yaml as _pyyaml  # type: ignore
    except ImportError:
        raise SystemExit(
            "ruamel.yaml or PyYAML is required. Install with: pip install ruamel.yaml"
        )


# ---------------------------------------------------------------------------
# Binary decoding helpers (reverse of build_vsix.py encode/parse logic)
# ---------------------------------------------------------------------------

def _read_bytes(data: bytes, offset: int, n: int) -> Tuple[bytes, int]:
    """Read *n* bytes from *data* at *offset*, return (chunk, new_offset)."""
    if offset + n > len(data):
        raise ValueError(f"Unexpected end of data at offset {offset} (need {n} bytes)")
    return data[offset : offset + n], offset + n


def decode_guid(data: bytes, offset: int) -> Tuple[str, int]:
    """Decode a 16-byte Windows/.NET mixed-endian GUID; return (guid_str, new_offset)."""
    raw, offset = _read_bytes(data, offset, 16)
    part1 = struct.unpack_from("<I", raw, 0)[0]
    part2 = struct.unpack_from("<H", raw, 4)[0]
    part3 = struct.unpack_from("<H", raw, 6)[0]
    part4 = raw[8:10].hex()
    part5 = raw[10:16].hex()
    return f"{part1:08x}-{part2:04x}-{part3:04x}-{part4}-{part5}", offset


def decode_value(data: bytes, offset: int) -> Tuple[Optional[str], int]:
    """Decode a single color/flag value. Returns (value_string_or_None, new_offset)."""
    flag = data[offset]
    offset += 1

    if flag == 0x00:
        return None, offset

    if flag == 0x01:
        # RGBA color
        chunk, offset = _read_bytes(data, offset, 4)
        r, g, b, a = chunk
        if a == 255:
            return f"#{r:02X}{g:02X}{b:02X}", offset
        return f"#{r:02X}{g:02X}{b:02X}{a:02X}", offset

    # Generic flag + 4-byte mask (e.g. 05x00000000)
    chunk, offset = _read_bytes(data, offset, 4)
    mask = struct.unpack_from("<I", chunk, 0)[0]
    return f"{flag:02x}x{mask:08x}", offset


def decode_name(data: bytes, offset: int) -> Tuple[str, int]:
    """Decode a length-prefixed ASCII name string."""
    length = struct.unpack_from("<I", data, offset)[0]
    offset += 4
    raw, offset = _read_bytes(data, offset, length)
    return raw.decode("ascii"), offset


def decode_section_blob(blob: bytes) -> Tuple[str, Dict[str, List[Optional[str]]]]:
    """
    Decode a section binary blob as produced by build_vsix.py.

    Returns (section_guid, entries_dict) where entries_dict maps
    classification key -> [background, foreground].
    """
    offset = 0

    # Total length (4 bytes) – already known, skip
    _total_len = struct.unpack_from("<I", blob, offset)[0]
    offset += 4

    # Version (4 bytes, expected 11)
    _version = struct.unpack_from("<I", blob, offset)[0]
    offset += 4

    # Unknown constant (4 bytes, expected 1)
    offset += 4

    # Section GUID (16 bytes)
    guid, offset = decode_guid(blob, offset)

    # Entry count
    count = struct.unpack_from("<I", blob, offset)[0]
    offset += 4

    entries: Dict[str, List[Optional[str]]] = {}
    for _ in range(count):
        name, offset = decode_name(blob, offset)
        left, offset = decode_value(blob, offset)
        right, offset = decode_value(blob, offset)
        entries[name] = [left, right]

    return guid, entries


# ---------------------------------------------------------------------------
# Pkgdef parser
# ---------------------------------------------------------------------------

_THEME_HEADER_RE = re.compile(
    r"^\[\$RootKey\$\\Themes\\\{([0-9a-fA-F\-]+)\}\]$"
)
_SECTION_HEADER_RE = re.compile(
    r"^\[\$RootKey\$\\Themes\\\{([0-9a-fA-F\-]+)\}\\(.+)\]$"
)
_KEY_VALUE_RE = re.compile(
    r'^"([^"]+)"\s*=\s*"([^"]*)"$'
)
_DEFAULT_VALUE_RE = re.compile(
    r'^@="([^"]*)"$'
)
_HEX_DATA_RE = re.compile(
    r'^"Data"\s*=\s*hex:(.+)$', re.IGNORECASE
)


def _parse_hex_continuation(lines: List[str], start: int) -> Tuple[str, int]:
    """Collect a hex: value that may span continuation lines (ending with \\)."""
    hex_str = ""
    i = start
    while i < len(lines):
        line = lines[i].strip()
        if line.endswith("\\"):
            hex_str += line[:-1]
            i += 1
        else:
            hex_str += line
            break
    return hex_str, i


def parse_pkgdef(text: str) -> Dict[str, Any]:
    """
    Parse a .pkgdef file and return a dict with:
      - guid: theme GUID
      - name: theme display name
      - base_guid: fallback/base GUID
      - sections: dict of section_name -> {guid: ..., entries: ...}
    """
    result: Dict[str, Any] = {
        "guid": None,
        "name": None,
        "base_guid": None,
        "sections": {},
    }

    lines = text.splitlines()
    current_section_name: Optional[str] = None
    i = 0

    while i < len(lines):
        line = lines[i].strip()
        if not line:
            i += 1
            continue

        # Theme root header
        m = _THEME_HEADER_RE.match(line)
        if m:
            result["guid"] = m.group(1)
            i += 1
            continue

        # Section header
        m = _SECTION_HEADER_RE.match(line)
        if m:
            current_section_name = m.group(2)
            i += 1
            continue

        # Default value (@="...")
        m = _DEFAULT_VALUE_RE.match(line)
        if m and current_section_name is None:
            result["name"] = m.group(1)
            i += 1
            continue

        # Key-value pairs in the theme root
        m = _KEY_VALUE_RE.match(line)
        if m and current_section_name is None:
            key, value = m.group(1), m.group(2)
            if key == "FallbackId":
                result["base_guid"] = value.strip("{}")
            elif key == "Name" and result["name"] is None:
                result["name"] = value
            i += 1
            continue

        # Hex data blob in a section
        m = _HEX_DATA_RE.match(line)
        if m and current_section_name is not None:
            hex_part = m.group(1)
            # Handle continuation lines
            if hex_part.rstrip().endswith("\\"):
                hex_part, i = _parse_hex_continuation(lines, i)
            hex_str = hex_part.replace(",", "").replace(" ", "").replace("\t", "")
            blob = bytes.fromhex(hex_str)
            guid, entries = decode_section_blob(blob)
            result["sections"][current_section_name] = {
                "guid": guid,
                "entries": entries,
            }
            current_section_name = None
            i += 1
            continue

        i += 1

    return result


# ---------------------------------------------------------------------------
# VSIX extraction
# ---------------------------------------------------------------------------

def extract_pkgdef_from_vsix(vsix_path: Path) -> str:
    """Open a VSIX (zip) and return the text of the first .pkgdef file found."""
    with zipfile.ZipFile(vsix_path, "r") as zf:
        pkgdef_names = [n for n in zf.namelist() if n.lower().endswith(".pkgdef")]
        if not pkgdef_names:
            raise SystemExit(f"No .pkgdef file found inside {vsix_path}")
        return zf.read(pkgdef_names[0]).decode("utf-8")


def extract_metadata_from_vsix(vsix_path: Path) -> Dict[str, str]:
    """Try to pull Author/Description/Tags from the vsixmanifest inside a VSIX."""
    meta: Dict[str, str] = {}
    with zipfile.ZipFile(vsix_path, "r") as zf:
        manifest_names = [
            n for n in zf.namelist() if n.lower().endswith(".vsixmanifest")
        ]
        if not manifest_names:
            return meta
        raw = zf.read(manifest_names[0]).decode("utf-8")

    # Light regex extraction — avoids xml dependency
    m = re.search(r'Publisher="([^"]*)"', raw)
    if m:
        meta["Author"] = m.group(1)
    m = re.search(r"<DisplayName>(.*?)</DisplayName>", raw, re.DOTALL)
    if m:
        meta["DisplayName"] = m.group(1).strip()
    m = re.search(r"<Description[^>]*>(.*?)</Description>", raw, re.DOTALL)
    if m:
        meta["Description"] = m.group(1).strip()
    m = re.search(r"<Tags>(.*?)</Tags>", raw, re.DOTALL)
    if m:
        meta["Tags"] = m.group(1).strip()
    m = re.search(r'Version="([^"]*)"', raw)
    if m:
        meta["Version"] = m.group(1)
    return meta


# ---------------------------------------------------------------------------
# YAML output
# ---------------------------------------------------------------------------

def build_yaml_doc(parsed: Dict[str, Any], meta: Dict[str, str]) -> Dict[str, Any]:
    """Build a Honeypunk-compatible ordered dict from parsed pkgdef data."""
    name = meta.get("DisplayName") or parsed.get("name") or "ExtractedTheme"

    doc: Dict[str, Any] = {}
    doc["Name"] = name
    doc["Identity"] = name.replace(" ", "")
    doc["Version"] = meta.get("Version", "1.0.0")
    doc["GUID"] = parsed["guid"] or "00000000-0000-0000-0000-000000000000"
    doc["BaseGUID"] = parsed["base_guid"] or "1ded0138-47ce-435e-84ef-9ec1f439b749"
    doc["Author"] = meta.get("Author", "Unknown")
    doc["Description"] = meta.get("Description", "Extracted theme")
    doc["Tags"] = meta.get("Tags", "")

    sections: Dict[str, Any] = {}
    for sec_name, sec_data in parsed["sections"].items():
        section: Dict[str, Any] = {}
        section["GUID"] = sec_data["guid"]
        for entry_name, pair in sec_data["entries"].items():
            section[entry_name] = pair
        sections[sec_name] = section

    doc["Sections"] = sections
    return doc


def write_yaml(doc: Dict[str, Any], output: Optional[Path]) -> None:
    """Serialize *doc* to YAML, writing to *output* or stdout."""
    if YAML is not None:
        yml = YAML()
        yml.default_flow_style = None
        yml.width = 4096
        # Force flow-style lists for color pairs (compact [bg, fg] on one line)
        from ruamel.yaml.comments import CommentedSeq

        sections = doc.get("Sections", {})
        for sec in sections.values():
            if not isinstance(sec, dict):
                continue
            for key, val in sec.items():
                if isinstance(val, list) and len(val) == 2:
                    cs = CommentedSeq(val)
                    cs.fa.set_flow_style()
                    sec[key] = cs

        if output:
            with output.open("w", encoding="utf-8") as fh:
                yml.dump(doc, fh)
            print(f"Wrote {output}", file=sys.stderr)
        else:
            yml.dump(doc, sys.stdout)
    else:
        # Fallback when only PyYAML is available (no ruamel)
        import yaml as _pyyaml  # type: ignore

        class _FlowListDumper(_pyyaml.SafeDumper):
            pass

        def _represent_list(dumper: _pyyaml.SafeDumper, data: list) -> Any:
            if len(data) == 2:
                return dumper.represent_sequence(
                    "tag:yaml.org,2002:seq", data, flow_style=True
                )
            return dumper.represent_sequence(
                "tag:yaml.org,2002:seq", data, flow_style=False
            )

        _FlowListDumper.add_representer(list, _represent_list)

        text = _pyyaml.dump(
            doc,
            Dumper=_FlowListDumper,
            default_flow_style=False,
            sort_keys=False,
            allow_unicode=True,
            width=4096,
        )
        if output:
            output.write_text(text, encoding="utf-8")
            print(f"Wrote {output}", file=sys.stderr)
        else:
            sys.stdout.write(text)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Extract a Visual Studio theme (.vsix or .pkgdef) to Honeypunk YAML."
    )
    ap.add_argument(
        "-i", "--input", required=True,
        help="Path to a .vsix or .pkgdef file to extract.",
    )
    ap.add_argument(
        "-o", "--output", default=None,
        help="Output YAML file path (default: stdout).",
    )
    args = ap.parse_args(argv if argv is not None else sys.argv[1:])

    input_path = Path(args.input)
    if not input_path.exists():
        print(f"Error: {input_path} not found", file=sys.stderr)
        return 1

    ext = input_path.suffix.lower()

    meta: Dict[str, str] = {}
    if ext == ".vsix":
        pkgdef_text = extract_pkgdef_from_vsix(input_path)
        meta = extract_metadata_from_vsix(input_path)
    elif ext == ".pkgdef":
        pkgdef_text = input_path.read_text(encoding="utf-8")
    else:
        print(
            f"Error: unsupported file type '{ext}'. Expected .vsix or .pkgdef.",
            file=sys.stderr,
        )
        return 1

    parsed = parse_pkgdef(pkgdef_text)

    if not parsed["sections"]:
        print("Warning: no theme sections found in input.", file=sys.stderr)

    doc = build_yaml_doc(parsed, meta)
    output_path = Path(args.output) if args.output else None
    write_yaml(doc, output_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
