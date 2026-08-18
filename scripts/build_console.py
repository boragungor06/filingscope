#!/usr/bin/env python
"""Inline data/viz.json into the console template and write docs/console.html."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
template = ROOT / "docs" / "console.template.html"
data = ROOT / "data" / "viz.json"
out = ROOT / "docs" / "console.html"

page = template.read_text().replace("__DATA__", data.read_text())
if "__DATA__" in page:
    raise SystemExit("data placeholder was not substituted")

# Cheap structural checks so a broken page is caught here rather than in a browser.
script = page[page.index("<script>") + 8 : page.rindex("</script>")]
for opener, closer in (("{", "}"), ("(", ")"), ("[", "]")):
    if script.count(opener) != script.count(closer):
        raise SystemExit(f"unbalanced {opener}{closer} in page script")
targets = set(re.findall(r'getElementById\("([^"]+)"\)', script))
present = set(re.findall(r'id="([^"]+)"', page))
if targets - present:
    raise SystemExit(f"script targets absent from markup: {sorted(targets - present)}")

out.write_text(page)
print(f"wrote {out} — {len(page):,} bytes")
