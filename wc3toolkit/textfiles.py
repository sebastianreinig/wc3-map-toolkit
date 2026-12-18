"""Byte-exact helpers for Warcraft III text tables (.slk, .txt, .wts).

Warcraft III's table parsers expect Windows CRLF line endings. A war3map.wts
saved with Unix LF makes every TRIGSTR_* lookup return an empty string.

Files are decoded as latin-1. Latin-1 maps every byte to exactly one code
point, so any UTF-8 text inside a table survives a read/write round trip
byte for byte.
"""

import os
import re


def read_lines(path):
    """Return the lines of a text file without line terminators.

    Only "\\n" (optionally preceded by "\\r") counts as a line break.
    str.splitlines() is avoided on purpose: it also splits on bytes such as
    0x85 or 0x1C, which appear inside UTF-8 multi-byte sequences.
    """
    with open(path, "rb") as f:
        text = f.read().decode("latin-1")
    return split_lines(text)


def split_lines(text):
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [line[:-1] if line.endswith("\r") else line for line in lines]


def write_lines_crlf(path, lines):
    """Write lines joined with CRLF and a trailing CRLF, encoded as latin-1."""
    data = "\r\n".join(lines).rstrip("\r\n") + "\r\n"
    with open(path, "wb") as f:
        f.write(data.encode("latin-1"))


def line_ending_stats(data):
    """Return (crlf_count, bare_lf_count) for a bytes object."""
    crlf = data.count(b"\r\n")
    return crlf, data.count(b"\n") - crlf


def crlf_problem(data):
    """Return a short description if data is not strictly CRLF, else None."""
    if not data:
        return None
    crlf, bare_lf = line_ending_stats(data)
    if bare_lf == 0:
        return None
    if crlf == 0:
        return "uses Unix LF line endings (%d lines), expected CRLF" % bare_lf
    return "mixed line endings (%d CRLF, %d bare LF)" % (crlf, bare_lf)


def display(text):
    """Best-effort conversion of latin-1 decoded text back to UTF-8 for printing."""
    try:
        return text.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text


def parse_wts(path):
    """Parse war3map.wts STRING blocks into {"123": "text"}."""
    if not path or not os.path.isfile(path):
        return {}
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    entries = {}
    for m in re.finditer(r"STRING\s+(\d+)\s*\r?\n(?://[^\n]*\r?\n)*\{\r?\n(.*?)\r?\n\}", text, flags=re.DOTALL):
        entries[str(int(m.group(1)))] = m.group(2).strip()
    return entries


def resolve_trigstr(value, wts):
    """Replace a TRIGSTR_NNN placeholder with its war3map.wts text."""
    if not value or not wts:
        return value
    m = re.fullmatch(r"TRIGSTR_0*(\d+)", value.strip())
    if m and m.group(1) in wts:
        return wts[m.group(1)]
    return value


def parse_ini_sections(path, wts=None):
    """Parse a WC3 object .txt file ([ID] sections with key=value lines)."""
    sections = {}
    if not os.path.isfile(path):
        return sections
    current = None
    for raw in read_lines(path):
        line = raw.strip()
        if not line or line.startswith("//"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].strip()
            sections.setdefault(current, {})
        elif current is not None and "=" in line:
            key, value = line.split("=", 1)
            value = value.strip()
            if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
                value = value[1:-1]
            sections[current][key.strip()] = resolve_trigstr(value, wts)
    return sections


def unique_files(paths):
    """Drop duplicate paths that point to the same file (case-insensitive file systems)."""
    seen = set()
    out = []
    for path in paths:
        try:
            st = os.stat(path)
        except OSError:
            continue
        key = (st.st_dev, st.st_ino)
        if key in seen:
            continue
        seen.add(key)
        out.append(path)
    return out
