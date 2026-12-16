#!/usr/bin/env python3
"""Generate the website's "Selected Publications" list from the CV bibliography.

Single source of truth: ``cv/own-bib.bib`` (also compiled into the CV PDF).
Only keys named in ``cv/selected-publications.txt`` (an explicit allowlist) are
published. Runs as a Quarto pre-render hook, after ``sync_publications.py``.

Safety (see CLAUDE.md, "Publication integrity guardrail"):
- Every DOI is checked against Crossref ``update-to``; retracted entries are
  excluded. A DOI on ``MANUAL_RETRACTION_DENYLIST`` is excluded unconditionally.
- If the Crossref lookup for an entry fails, that entry is excluded (fail-safe).
- If *every* lookup fails (offline build), the existing generated file is left
  untouched and the script exits 0, so a local render never breaks.
- Entries without a DOI are excluded unless written as a literal "- " line in
  the allowlist (used for the dissertation).
- Bib values that disagree with Crossref (volume/issue/pages) are reported on
  stderr so the CV and the site cannot drift silently.
"""

import re
import sys
import time
from pathlib import Path

import sync_publications as sp  # reuses fetch_json, is_retracted, denylist

ROOT = Path(__file__).resolve().parent.parent
BIB = ROOT / "cv" / "own-bib.bib"
ALLOWLIST = ROOT / "cv" / "selected-publications.txt"
OUT = ROOT / "_generated" / "selected-publications.md"
OWN_FAMILY = "Tofighi"
MAX_AUTHORS = 8  # beyond this: first six + "et al."

ACCENTS = {r"\'e": "é", r"\'a": "á", r"\'o": "ó", r'\"o': "ö", r'\"u': "ü", r"\'i": "í",
           r"\~n": "ñ", r"\c{c}": "ç", r"\'E": "É"}


def parse_bib(text):
    """Minimal BibTeX parser: {key: {"_type": t, field: value}}."""
    entries = {}
    for m in re.finditer(r"@(\w+)\s*\{\s*([^,\s]+)\s*,", text):
        etype, key = m.group(1).lower(), m.group(2)
        if etype in ("comment", "string", "preamble"):
            continue
        i, depth = m.end(), 1
        start = i
        while i < len(text) and depth:
            depth += {"{": 1, "}": -1}.get(text[i], 0)
            i += 1
        body = text[start:i - 1]
        fields = {"_type": etype}
        for fm in re.finditer(r"(\w[\w-]*)\s*=\s*", body):
            j = fm.end()
            if j >= len(body):
                continue
            if body[j] == "{":
                d, k = 1, j + 1
                while k < len(body) and d:
                    d += {"{": 1, "}": -1}.get(body[k], 0)
                    k += 1
                val = body[j + 1:k - 1]
            elif body[j] == '"':
                k = body.index('"', j + 1)
                val = body[j + 1:k]
            else:
                val = re.match(r"[^,\s}]+", body[j:]).group(0)
            fields.setdefault(fm.group(1).lower(), " ".join(val.split()))
        entries[key] = fields
    return entries


def clean(s):
    for a, b in ACCENTS.items():
        s = s.replace("{" + a + "}", b).replace(a, b)
    s = s.replace(r"\&", "&").replace("--", "–").replace("~", " ")
    s = re.sub(r"\\textregistered", "®", s)
    s = re.sub(r"[{}]", "", s)
    return s.strip()


def initials(given):
    parts = [p for p in re.split(r"[\s]+", given) if p]
    out = []
    for p in parts:
        out.append("-".join(q[0] + "." for q in p.split("-") if q))
    return " ".join(out)


def format_authors(raw):
    names = [n.strip() for n in re.split(r"\s+and\s+", raw)]
    names = [n for n in names if n and n.lower() != "others"]
    out = []
    for n in names:
        if "," in n:
            fam, given = [x.strip() for x in n.split(",", 1)]
        else:
            toks = n.split()
            fam, given = toks[-1], " ".join(toks[:-1])
        fam, given = clean(fam), clean(given)
        s = f"{fam}, {initials(given)}" if given else fam
        out.append(f"**{s}**" if fam == OWN_FAMILY else s)
    et_al = len(out) > MAX_AUTHORS
    if et_al:
        out = out[:6]
    if len(out) == 1:
        text = out[0]
    elif et_al:
        text = ", ".join(out) + ", et al."
    else:
        text = ", ".join(out[:-1]) + ", & " + out[-1]
    return text


def format_entry(e):
    title = clean(e.get("title", "")).rstrip(" .")
    venue = clean(e.get("journaltitle") or e.get("journal") or "")
    parts = [f"{format_authors(e['author'])} ({e.get('year') or e.get('date', '')[:4]}). {title}."]
    if venue:
        v = f"*{venue}*"
        if e.get("volume"):
            v += f", {clean(e['volume'])}"
            if e.get("number"):
                v += f"({clean(e['number'])})"
        if e.get("pages"):
            v += f", {clean(e['pages'])}"
        parts.append(v + ".")
    doi = e.get("doi")
    if doi:
        parts.append(f"[https://doi.org/{doi}](https://doi.org/{doi})")
    return " ".join(parts)


def crossref_record(doi):
    """Return (retracted, message) with retracted=None if the lookup failed."""
    retracted = None
    for _ in range(sp.CROSSREF_RETRIES + 1):
        retracted = sp.is_retracted(doi)
        if retracted is not None:
            break
        time.sleep(sp.INTER_REQUEST_DELAY)
    msg = None
    if retracted is not None:
        try:
            msg = sp.fetch_json(sp.CROSSREF_API.format(doi=doi), "application/json").get("message", {})
        except Exception:
            msg = None
    return retracted, msg


def norm_pages(p):
    return re.sub(r"[–—-]+", "-", clean(p or ""))


def main():
    bib = parse_bib(BIB.read_text())
    lines, results, failures, total_lookups = [], [], 0, 0
    for raw in ALLOWLIST.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("# ") or line == "#":
            continue
        if line.startswith("#"):                 # "### Heading" / "#### Subheading"
            lines.append(("h", line))
        elif line.startswith("- "):
            lines.append(("lit", line))
        else:
            lines.append(("key", line))

    out = []
    for kind, val in lines:
        if kind in ("h", "lit"):
            out.append(("raw", val))
            continue
        e = bib.get(val)
        if not e:
            print(f"[bib_to_publications] key {val!r} not in bib; skipped.", file=sys.stderr)
            continue
        doi = (e.get("doi") or "").strip()
        if not doi:
            print(f"[bib_to_publications] {val}: no DOI, cannot verify; excluded.", file=sys.stderr)
            continue
        if doi.lower() in sp.MANUAL_RETRACTION_DENYLIST:
            print(f"[bib_to_publications] {val}: on manual retraction denylist; excluded.", file=sys.stderr)
            continue
        total_lookups += 1
        retracted, msg = crossref_record(doi)
        if retracted is None:
            failures += 1
            print(f"[bib_to_publications] {val} ({doi}): Crossref lookup failed; excluded to be safe.", file=sys.stderr)
            continue
        if retracted:
            print(f"[bib_to_publications] {val} ({doi}): RETRACTED per Crossref; excluded.", file=sys.stderr)
            continue
        if msg:
            for f, cf in (("volume", "volume"), ("number", "issue")):
                if e.get(f) and msg.get(cf) and e[f].strip() != msg[cf].strip():
                    print(f"[bib_to_publications] MISMATCH {val}: bib {f}={e[f]!r} vs Crossref {msg[cf]!r}", file=sys.stderr)
            if e.get("pages") and msg.get("page") and norm_pages(e["pages"]) != norm_pages(msg["page"]):
                print(f"[bib_to_publications] MISMATCH {val}: bib pages={e['pages']!r} vs Crossref {msg['page']!r}", file=sys.stderr)
        out.append(("entry", "- " + format_entry(e)))
        time.sleep(sp.INTER_REQUEST_DELAY)

    if total_lookups and failures == total_lookups:
        print("[bib_to_publications] every Crossref lookup failed (offline?); leaving existing "
              "generated file untouched.", file=sys.stderr)
        return 0

    # Emit, dropping headings that ended up with no entries beneath them.
    md = ["<!-- AUTO-GENERATED by scripts/bib_to_publications.py from cv/own-bib.bib -- do not edit by hand. -->", ""]
    for idx, (kind, text) in enumerate(out):
        if kind == "raw" and text.startswith("#"):
            level = len(text) - len(text.lstrip("#"))
            has_body = False
            for k2, t2 in out[idx + 1:]:
                if k2 == "raw" and t2.startswith("#"):
                    if len(t2) - len(t2.lstrip("#")) <= level:
                        break
                    continue
                has_body = True
                break
            if not has_body:
                continue
            md += ["", text, ""]
        else:
            md.append(text)
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text("\n".join(md).rstrip() + "\n")
    n = sum(1 for k, _ in out if k == "entry")
    print(f"[bib_to_publications] wrote {n} entries to {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
