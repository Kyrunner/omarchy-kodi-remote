#!/usr/bin/env bash
# Verify every Text and Label item in every *.qml file sets textFormat: Text.PlainText.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

python3 -B - "$DIR" <<'PY'
import glob
import os
import re
import sys

root = sys.argv[1]
qml_files = sorted(glob.glob(os.path.join(root, "*.qml")))
if not qml_files:
    print("FAIL: no QML files found", file=sys.stderr)
    sys.exit(1)

def strip_comments_and_strings(src):
    """Replace comments and string contents with spaces (preserving newlines)
    so brace-depth matching is exact."""
    out = []
    i = 0
    n = len(src)
    while i < n:
        c = src[i]
        nxt = src[i + 1] if i + 1 < n else ""
        if c == "/" and nxt == "/":
            while i < n and src[i] != "\n":
                out.append(" ")
                i += 1
        elif c == "/" and nxt == "*":
            out.append("  ")
            i += 2
            while i + 1 < n and not (src[i] == "*" and src[i + 1] == "/"):
                out.append("\n" if src[i] == "\n" else " ")
                i += 1
            if i + 1 < n:
                out.append("  ")
                i += 2
        elif c in ('"', "'"):
            quote = c
            out.append(quote)
            i += 1
            while i < n and src[i] != quote:
                if src[i] == "\\" and i + 1 < n:
                    out.append("  ")
                    i += 2
                    continue
                out.append("\n" if src[i] == "\n" else " ")
                i += 1
            if i < n:
                out.append(quote)
                i += 1
        else:
            out.append(c)
            i += 1
    return "".join(out)

def find_top_level_props(body_masked, body_raw):
    """Return text of body at brace depth 0 (excluding nested child blocks)."""
    depth = 0
    chunks = []
    for cm, cr in zip(body_masked, body_raw):
        if cm == "{":
            depth += 1
            continue
        if cm == "}":
            depth = max(0, depth - 1)
            continue
        if depth == 0:
            chunks.append(cr)
    return "".join(chunks)

element_re = re.compile(r"(?<![A-Za-z0-9_.])(Text|Label)\s*\{")
plain_re = re.compile(r"\btextFormat\s*:\s*Text\.PlainText\b")

checked = 0
failures = []

for path in qml_files:
    with open(path, "r", encoding="utf-8") as fh:
        raw = fh.read()
    masked = strip_comments_and_strings(raw)
    for m in element_re.finditer(masked):
        kind = m.group(1)
        open_idx = m.end() - 1
        depth = 0
        close_idx = None
        for j in range(open_idx, len(masked)):
            if masked[j] == "{":
                depth += 1
            elif masked[j] == "}":
                depth -= 1
                if depth == 0:
                    close_idx = j
                    break
        if close_idx is None:
            failures.append("%s: unmatched brace for %s" % (os.path.basename(path), kind))
            continue
        checked += 1
        line_no = raw.count("\n", 0, m.start()) + 1
        body_masked = masked[open_idx + 1 : close_idx]
        body_raw = raw[open_idx + 1 : close_idx]
        own_props = find_top_level_props(body_masked, body_raw)
        if not plain_re.search(own_props):
            failures.append(
                "%s:%d: %s missing textFormat: Text.PlainText"
                % (os.path.basename(path), line_no, kind)
            )

if checked == 0:
    print("FAIL: no Text or Label items found", file=sys.stderr)
    sys.exit(1)

if failures:
    for msg in failures:
        print("FAIL:", msg, file=sys.stderr)
    sys.exit(1)

print("plain-text: %d Text/Label items verified across %d QML files" % (checked, len(qml_files)))
PY
