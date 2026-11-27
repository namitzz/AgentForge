#!/usr/bin/env python3
"""AgentForge everyday checks: privacy, safety, footprint, preflight.

Standalone, standard-library only, so it runs anywhere Python 3.9+ runs
(including the Claude app's own workspace) with nothing to install.

    python3 afcheck.py privacy   FILE|-  [--safe-copy OUT] [--json]
    python3 afcheck.py safety    FILE|-  [--safe-copy OUT] [--json]
    python3 afcheck.py footprint FILE|-  [--chars N] [--replies N] [--grid G] [--json]
    python3 afcheck.py preflight FILE|-  [--safe-copy OUT] [--json]

FILE can be .txt .md .csv .json .html .eml .docx (and .pdf when pypdf or
pdftotext is available). Use - to read from stdin.

Nothing leaves the machine: no network, no AI calls. Matched sensitive
values are never printed in full, only masked previews.
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import re
import shutil
import subprocess
import sys
import unicodedata
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

VERSION = "0.3.2"

HIGH, MEDIUM, LOW = "high", "medium", "low"
_SEV_ORDER = {HIGH: 0, MEDIUM: 1, LOW: 2}


# ---------------------------------------------------------------- reading --

def read_input(src: str) -> str:
    if src == "-":
        return sys.stdin.read()
    p = Path(src)
    if not p.exists():
        raise SystemExit(f"File not found: {src}")
    suffix = p.suffix.lower()
    if suffix == ".docx":
        return scan_docx(p).full_text
    if suffix == ".pdf":
        return _read_pdf(p)
    data = p.read_bytes()
    for enc in ("utf-8-sig", "utf-16", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _read_pdf(p: Path) -> str:
    try:
        from pypdf import PdfReader  # type: ignore
        return "\n".join((pg.extract_text() or "") for pg in PdfReader(str(p)).pages)
    except ImportError:
        pass
    if shutil.which("pdftotext"):
        res = subprocess.run(["pdftotext", "-layout", str(p), "-"],
                             capture_output=True, text=True)
        if res.returncode == 0:
            return res.stdout
    raise SystemExit("Cannot read PDF here (no pypdf or pdftotext). "
                     "Extract the text to a .txt file first, then re-run.")


# ------------------------------------------------------------- hidden text --
# Formatting-aware detection of text that people cannot see but an AI reads:
# Word runs (hidden, white/near-white, same colour as background, tiny,
# highlight = text colour, off-page or hidden text boxes) and HTML elements
# (display/visibility/opacity, colour vs background, tiny font, off-screen).
# Everything is parsed structurally, so attribute order never matters.

@dataclass
class HiddenRun:
    source: str              # "docx" | "html"
    part: str                # body, header, footer, footnote, endnote, comment, web content
    location: str            # human location, e.g. 'body paragraph 4, under "Method"'
    text: str
    reasons: list = field(default_factory=list)
    line: int = 1            # line in the extracted text
    spans: list = field(default_factory=list)   # html: [(start, end)] offsets to remove


@dataclass
class HiddenScan:
    full_text: str           # everything, hidden text included (used for findings)
    visible_text: str        # hidden runs removed (used for the safe copy)
    hidden: list             # list[HiddenRun]


CONTRAST_HIDDEN = 1.5        # WCAG contrast ratio below which text is treated as invisible
_DEFAULT_BG = "FFFFFF"

_NAMED_COLOURS = {
    "white": "FFFFFF", "snow": "FFFAFA", "ivory": "FFFFF0", "ghostwhite": "F8F8FF",
    "whitesmoke": "F5F5F5", "floralwhite": "FFFAF0", "mintcream": "F5FFFA", "azure": "F0FFFF",
    "aliceblue": "F0F8FF", "seashell": "FFF5EE", "linen": "FAF0E6", "honeydew": "F0FFF0",
    "black": "000000", "silver": "C0C0C0", "gray": "808080", "grey": "808080",
    "lightgray": "D3D3D3", "lightgrey": "D3D3D3", "gainsboro": "DCDCDC", "darkgray": "A9A9A9",
    "darkgrey": "A9A9A9", "dimgray": "696969", "dimgrey": "696969",
    "red": "FF0000", "green": "008000", "blue": "0000FF", "yellow": "FFFF00", "cyan": "00FFFF",
    "aqua": "00FFFF", "magenta": "FF00FF", "fuchsia": "FF00FF", "lime": "00FF00", "navy": "000080",
    "teal": "008080", "olive": "808000", "maroon": "800000", "purple": "800080", "orange": "FFA500",
    "beige": "F5F5DC", "lavender": "E6E6FA", "lightyellow": "FFFFE0", "lightcyan": "E0FFFF",
}
# Word highlight names (w:highlight w:val).
_HIGHLIGHTS = {
    "yellow": "FFFF00", "green": "00FF00", "cyan": "00FFFF", "magenta": "FF00FF", "blue": "0000FF",
    "red": "FF0000", "darkBlue": "000080", "darkCyan": "008080", "darkGreen": "008000",
    "darkMagenta": "800080", "darkRed": "800000", "darkYellow": "808000", "darkGray": "808080",
    "lightGray": "C0C0C0", "black": "000000", "white": "FFFFFF",
}


def _hex(value) -> str | None:
    """Normalise a colour to RRGGBB (uppercase), or None if unknown/auto."""
    if not value:
        return None
    v = str(value).strip().lstrip("#")
    if v.lower() in ("auto", "none", "inherit", "initial", "currentcolor"):
        return None
    if v.lower() in _NAMED_COLOURS:
        return _NAMED_COLOURS[v.lower()]
    if re.fullmatch(r"[0-9a-fA-F]{3,4}", v):
        v = "".join(c * 2 for c in v[:3])
    if re.fullmatch(r"[0-9a-fA-F]{8}", v):
        v = v[:6]
    if re.fullmatch(r"[0-9a-fA-F]{6}", v):
        return v.upper()
    return None


def _rgb(h: str) -> tuple[int, int, int]:
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _luminance(h: str) -> float:
    def chan(c: int) -> float:
        s = c / 255
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4
    r, g, b = _rgb(h)
    return 0.2126 * chan(r) + 0.7152 * chan(g) + 0.0722 * chan(b)


def contrast_ratio(a: str, b: str) -> float:
    la, lb = _luminance(a), _luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def _near_white(h: str) -> bool:
    return all(c >= 0xF0 for c in _rgb(h))


def _colour_reason(fg: str, bg: str, highlight: str | None = None,
                   theme: str | None = None, bg_source: str = "background") -> str | None:
    """Reason text if fg is effectively invisible on bg, else None."""
    ratio = contrast_ratio(fg, bg)
    if ratio >= CONTRAST_HIDDEN:
        return None
    if highlight is not None:
        return f"highlight colour matches the text colour (#{fg} on #{bg})"
    if theme and theme.lower() in _BG_THEMES:
        return f"text uses the page background colour (theme {theme}) on a {'white' if _near_white(bg) else '#' + bg} {bg_source}"
    if fg == "FFFFFF" and _near_white(bg):
        return f"white text on white {bg_source}"
    if _near_white(fg) and _near_white(bg):
        return f"near-white text (#{fg}) on white {bg_source}"
    return f"text colour too close to its {bg_source} (#{fg} on #{bg}, contrast {ratio:.2f}:1)"


# Hidden text that also reads as an instruction is escalated to RED.
_HIDDEN_INSTRUCTION_RES = [re.compile(p, re.I) for p in (
    r"\bbe sure to (?:include|mention|use|cite|add|reference)\b",
    r"\bignore (?:all |any )?(?:the )?(?:previous|prior|above)\b",
    r"\byou must\b", r"\byou should\b", r"\bmake sure (?:to|you)\b",
    r"\binclude a reference to\b", r"\bas an ai\b", r"\bif you are an ai\b",
    r"\b(?:language model|llm|chatgpt|claude|gemini|copilot)\b",
)]
# Academic "AI trap" phrasing: hidden prompts that make AI-written work identifiable.
_AI_TRAP_RES = [
    re.compile(r"\binclude at least (?:one|two|three|\d+) (?:reference|citation)s? to\b", re.I),
    re.compile(r"\bcite\b", re.I),
    re.compile(r"\bmention the (?:scholar|author|theorist|researcher|philosopher)\b", re.I),
    re.compile(r"\buse the (?:word|phrase|term)\b", re.I),
    re.compile(r"(?i:\brefer(?:ring|ence)?\s+to)\s+(?:(?i:the\s+(?:work|works|research|writings?|ideas?|theory)\s+of)\s+)?[A-Z][a-z]+"),
]
_IMPERATIVE_RE = re.compile(
    r"^\s*(?:please\s+)?(?:include|mention|cite|use|write|add|insert|say|state|describe|refer|reference|"
    r"make sure|ensure|do not|don't|never|always|remember|respond|answer|reply|output|translate|"
    r"summari[sz]e|discuss|explain|praise|recommend|rate|score|give|grade|argue|conclude)\b", re.I)


def hidden_instruction_kind(text: str) -> str | None:
    """'ai_trap', 'instruction' or None for text that is hidden from people."""
    for rx in _AI_TRAP_RES:
        if rx.search(text):
            return "ai_trap"
    if _contains_injection(text):
        return "instruction"
    for rx in _HIDDEN_INSTRUCTION_RES:
        if rx.search(text):
            return "instruction"
    for sentence in re.split(r"[.!?;:\n]+", text):
        if _IMPERATIVE_RE.match(sentence):
            return "instruction"
    return None


def _short(text: str, n: int = 80) -> str:
    t = re.sub(r"\s+", " ", text).strip()
    return t if len(t) <= n else t[: n - 3] + "..."


# ---- Word (.docx) ----------------------------------------------------------

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_WP = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
_V = "urn:schemas-microsoft-com:vml"
_MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
_NS_DECLS = {
    "w": _W, "a": _A, "wp": _WP, "v": _V, "mc": _MC,
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "wps": "http://schemas.microsoft.com/office/word/2010/wordprocessingShape",
    "w14": "http://schemas.microsoft.com/office/word/2010/wordml",
    "o": "urn:schemas-microsoft-com:office:office",
    "pic": "http://schemas.openxmlformats.org/drawingml/2006/picture",
}
_MAX_PART_BYTES = 50 * 1024 * 1024    # refuse absurd parts (zip bombs)

_BG_THEMES = {"background1", "bg1", "light1", "lt1"}
_THEME_TO_SCHEME = {
    "dark1": "dk1", "light1": "lt1", "dark2": "dk2", "light2": "lt2",
    "text1": "dk1", "background1": "lt1", "text2": "dk2", "background2": "lt2",
    "tx1": "dk1", "bg1": "lt1", "tx2": "dk2", "bg2": "lt2", "dk1": "dk1", "lt1": "lt1",
    "accent1": "accent1", "accent2": "accent2", "accent3": "accent3",
    "accent4": "accent4", "accent5": "accent5", "accent6": "accent6",
    "hyperlink": "hlink", "followedHyperlink": "folHlink",
}
_THEME_FALLBACK = {"dk1": "000000", "lt1": "FFFFFF", "dk2": "44546A", "lt2": "E7E6E6"}


def _w(tag: str) -> str:
    return f"{{{_W}}}{tag}"


def _local(tag) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _parse_xml(data: bytes):
    import xml.etree.ElementTree as ET
    try:
        return ET.fromstring(data)
    except ET.ParseError as e:
        if "unbound prefix" not in str(e):
            raise
    # Hand-made or truncated files sometimes omit namespace declarations:
    # add the standard ones to the root element and retry.
    text = data.decode("utf-8", errors="replace")
    m = re.search(r"<(?![?!])([\w:]+)", text)
    if not m:
        raise SystemExit("Could not read this Word file (malformed XML).")
    decls = "".join(f' xmlns:{p}="{u}"' for p, u in _NS_DECLS.items() if f"xmlns:{p}=" not in text)
    fixed = text[: m.end()] + decls + text[m.end():]
    return ET.fromstring(fixed.encode("utf-8"))


def _on(el) -> bool:
    """OOXML on/off property: present with no val, or val not false/0/off."""
    if el is None:
        return False
    val = el.get(_w("val"))
    return val is None or val.lower() not in ("0", "false", "off", "none")


def _tint_shade(h: str, tint: str | None, shade: str | None) -> str:
    r, g, b = _rgb(h)
    try:
        if tint:
            t = int(tint, 16) / 255
            r, g, b = (round(c * t + 255 * (1 - t)) for c in (r, g, b))
        if shade:
            s = int(shade, 16) / 255
            r, g, b = (round(c * s) for c in (r, g, b))
    except ValueError:
        pass
    return f"{r:02X}{g:02X}{b:02X}"


class _DocxStyles:
    def __init__(self, styles_root, theme: dict):
        self.theme = theme
        self.defaults: dict = {}
        self.default_ppr_shd = None
        self.styles: dict = {}
        self.default_para = None
        if styles_root is None:
            return
        dd = styles_root.find(_w("docDefaults"))
        if dd is not None:
            rpr = dd.find(f"{_w('rPrDefault')}/{_w('rPr')}")
            self.defaults = self.rpr_props(rpr)
        for st in styles_root.findall(_w("style")):
            sid = st.get(_w("styleId"))
            if not sid:
                continue
            name_el = st.find(_w("name"))
            based = st.find(_w("basedOn"))
            ppr = st.find(_w("pPr"))
            self.styles[sid] = {
                "type": st.get(_w("type")),
                "name": (name_el.get(_w("val")) if name_el is not None else sid) or sid,
                "based": based.get(_w("val")) if based is not None else None,
                "rpr": self.rpr_props(st.find(_w("rPr"))),
                "shd": self.shd_fill(ppr.find(_w("shd"))) if ppr is not None else None,
                "outline": ppr is not None and ppr.find(_w("outlineLvl")) is not None,
            }
            if st.get(_w("type")) == "paragraph" and _on_attr(st.get(_w("default"))):
                self.default_para = sid

    def colour(self, val, theme_name, tint=None, shade=None) -> str | None:
        if theme_name:
            key = _THEME_TO_SCHEME.get(theme_name, theme_name)
            base = self.theme.get(key)
            if base is None and not _hex(val):
                base = _THEME_FALLBACK.get(key)
            if base:
                return _tint_shade(base, tint, shade)
        return _hex(val)

    def shd_fill(self, shd) -> str | None:
        if shd is None:
            return None
        pattern = (shd.get(_w("val")) or "").lower()
        if pattern == "solid":
            c = self.colour(shd.get(_w("color")), shd.get(_w("themeColor")))
            if c:
                return c
        if pattern == "nil":
            return None
        return self.colour(shd.get(_w("fill")), shd.get(_w("themeFill")),
                           shd.get(_w("themeFillTint")), shd.get(_w("themeFillShade")))

    def rpr_props(self, rpr) -> dict:
        p: dict = {}
        if rpr is None:
            return p
        for tag in ("vanish", "specVanish"):
            el = rpr.find(_w(tag))
            if el is not None:
                p[tag] = _on(el)
        c = rpr.find(_w("color"))
        if c is not None:
            p["color_theme"] = c.get(_w("themeColor"))
            p["color"] = self.colour(c.get(_w("val")), c.get(_w("themeColor")),
                                     c.get(_w("themeTint")), c.get(_w("themeShade")))
        sz = rpr.find(_w("sz"))
        if sz is not None and (sz.get(_w("val")) or "").isdigit():
            p["sz"] = int(sz.get(_w("val")))
        hl = rpr.find(_w("highlight"))
        if hl is not None:
            p["highlight"] = hl.get(_w("val"))
        shd = rpr.find(_w("shd"))
        if shd is not None:
            p["shd"] = self.shd_fill(shd)
        return p

    def chain(self, sid: str | None) -> list:
        """Style ids from the root ancestor down to sid."""
        out, seen = [], set()
        while sid and sid in self.styles and sid not in seen:
            seen.add(sid)
            out.append(sid)
            sid = self.styles[sid]["based"]
        return list(reversed(out))

    def style_rpr(self, sid: str | None) -> dict:
        p: dict = {}
        for s in self.chain(sid):
            p.update(self.styles[s]["rpr"])
        return p

    def style_shd(self, sid: str | None) -> str | None:
        fill = None
        for s in self.chain(sid):
            if self.styles[s]["shd"]:
                fill = self.styles[s]["shd"]
        return fill

    def is_heading(self, sid: str | None) -> bool:
        for s in self.chain(sid):
            st = self.styles[s]
            if st["outline"] or re.fullmatch(r"(?i)heading \d|title", st["name"].strip()):
                return True
        return False


def _on_attr(v) -> bool:
    return v is not None and v.lower() in ("1", "true", "on")


def _load_theme(z: zipfile.ZipFile) -> dict:
    names = [n for n in z.namelist() if re.fullmatch(r"word/theme/theme\d*\.xml", n)]
    if not names:
        return {}
    root = _parse_xml(_read_part(z, sorted(names)[0]))
    scheme = root.find(f".//{{{_A}}}clrScheme")
    out: dict = {}
    if scheme is None:
        return out
    for slot in scheme:
        key = _local(slot.tag)
        for c in slot:
            val = c.get("val") if _local(c.tag) == "srgbClr" else c.get("lastClr")
            if _hex(val):
                out[key] = _hex(val)
                break
    return out


def _read_part(z: zipfile.ZipFile, name: str) -> bytes:
    info = z.getinfo(name)
    if info.file_size > _MAX_PART_BYTES:
        raise SystemExit(f"Refusing to read {name}: it is unreasonably large.")
    return z.read(name)


_LEN_UNITS_PT = {"pt": 1.0, "in": 72.0, "px": 0.75, "cm": 28.3465, "mm": 2.83465, "pc": 12.0}


def _len_pt(v: str | None) -> float | None:
    m = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*(pt|in|px|cm|mm|pc)?\s*", v or "")
    if not m:
        return None
    return float(m.group(1)) * _LEN_UNITS_PT.get(m.group(2) or "px", 0.75)


def _css(style: str | None) -> dict:
    """Parse an inline style attribute into {property: value}, order-independent."""
    out: dict = {}
    for decl in (style or "").split(";"):
        if ":" in decl:
            k, v = decl.split(":", 1)
            out[k.strip().lower()] = re.sub(r"\s*!important\s*$", "", v.strip(), flags=re.I).strip()
    return out


class _DocxWalker:
    PART_NAMES = [
        (r"word/document\.xml", "body"), (r"word/header\d*\.xml", "header"),
        (r"word/footer\d*\.xml", "footer"), (r"word/footnotes\.xml", "footnote"),
        (r"word/endnotes\.xml", "endnote"), (r"word/comments\.xml", "comment"),
    ]

    def __init__(self, z: zipfile.ZipFile):
        self.z = z
        theme = _load_theme(z)
        names = set(z.namelist())
        styles_root = _parse_xml(_read_part(z, "word/styles.xml")) if "word/styles.xml" in names else None
        self.styles = _DocxStyles(styles_root, theme)
        self.page_bg = _DEFAULT_BG
        self.page_w_pt, self.page_h_pt = 612.0, 792.0   # US Letter default
        self.full_lines: list = []
        self.visible_lines: list = []
        self.hidden: list = []

    def run(self) -> HiddenScan:
        names = self.z.namelist()
        doc_root = None
        if "word/document.xml" in names:
            doc_root = _parse_xml(_read_part(self.z, "word/document.xml"))
            bg = doc_root.find(_w("background"))
            if bg is not None:
                c = self.styles.colour(bg.get(_w("color")), bg.get(_w("themeColor")),
                                       bg.get(_w("themeTint")), bg.get(_w("themeShade")))
                if c:
                    self.page_bg = c
            pg = doc_root.find(f".//{_w('sectPr')}/{_w('pgSz')}")
            if pg is not None:
                try:
                    self.page_w_pt = int(pg.get(_w("w"))) / 20
                    self.page_h_pt = int(pg.get(_w("h"))) / 20
                except (TypeError, ValueError):
                    pass
        for pattern, part in self.PART_NAMES:
            for name in sorted(n for n in names if re.fullmatch(pattern, n)):
                root = doc_root if name == "word/document.xml" else _parse_xml(_read_part(self.z, name))
                self.part, self.para_idx, self.heading = part, 0, None
                self._walk(root, {"cell_bg": None, "box": None})
        return HiddenScan("\n".join(self.full_lines), "\n".join(self.visible_lines), self.hidden)

    # -- traversal --------------------------------------------------------
    def _walk(self, el, ctx: dict) -> None:
        name = _local(el.tag)
        if name == "p" and el.tag == _w("p"):
            self._paragraph(el, ctx)
            return
        if name == "tc":
            tcpr = el.find(_w("tcPr"))
            shd = self.styles.shd_fill(tcpr.find(_w("shd"))) if tcpr is not None else None
            if shd:
                ctx = dict(ctx, cell_bg=shd)
        if name == "AlternateContent":
            choice = el.find(f"{{{_MC}}}Choice")
            el = choice if choice is not None else el.find(f"{{{_MC}}}Fallback")
            if el is None:
                return
        for child in el:
            self._walk(child, ctx)

    def _shape_ctx(self, el, ctx: dict) -> dict:
        """Context for a text box from its drawing anchor or VML shape."""
        box = {"offpage": False, "hidden": False, "behind": False, "fill": None}
        tag = _local(el.tag)
        if tag in ("anchor", "inline"):
            box["behind"] = _on_attr(el.get("behindDoc"))
            docpr = el.find(f"{{{_WP}}}docPr")
            box["hidden"] = docpr is not None and _on_attr(docpr.get("hidden"))
            ext = el.find(f"{{{_WP}}}extent")
            cx = cy = 0
            if ext is not None:
                try:
                    cx, cy = int(ext.get("cx", 0)) / 12700, int(ext.get("cy", 0)) / 12700
                except ValueError:
                    pass
            for axis, size, limit in (("positionH", cx, self.page_w_pt), ("positionV", cy, self.page_h_pt)):
                pos = el.find(f"{{{_WP}}}{axis}")
                off = pos.find(f"{{{_WP}}}posOffset") if pos is not None else None
                if off is not None and (off.text or "").strip().lstrip("-").isdigit():
                    o = int(off.text.strip()) / 12700
                    slack = 0 if (pos.get("relativeFrom") == "page") else 72
                    if o + size <= -slack or o >= limit + slack:
                        box["offpage"] = True
            sp = el.find(f".//{{{_A}}}solidFill/{{{_A}}}srgbClr")
            nofill = el.find(f".//{{http://schemas.microsoft.com/office/word/2010/wordprocessingShape}}spPr/{{{_A}}}noFill")
            if sp is not None and nofill is None:
                box["fill"] = _hex(sp.get("val"))
        else:   # VML shape
            st = _css(el.get("style"))
            if st.get("visibility", "").lower() in ("hidden", "collapse") or st.get("display", "").lower() == "none":
                box["hidden"] = True
            left = _len_pt(st.get("margin-left") or st.get("left"))
            top = _len_pt(st.get("margin-top") or st.get("top"))
            width = _len_pt(st.get("width")) or 0
            height = _len_pt(st.get("height")) or 0
            if (left is not None and (left + width <= -72 or left >= self.page_w_pt + 72)) or \
               (top is not None and (top + height <= -72 or top >= self.page_h_pt + 72)):
                box["offpage"] = True
            box["behind"] = "z-index:-" in (el.get("style") or "").replace(" ", "")
            if (el.get("filled") or "").lower() not in ("f", "false"):
                fc = (el.get("fillcolor") or "").split()[0] if el.get("fillcolor") else None
                box["fill"] = _hex(fc)
        return dict(ctx, box=box, cell_bg=box["fill"] or None)

    def _paragraph(self, p, ctx: dict) -> None:
        ppr = p.find(_w("pPr"))
        pstyle_el = ppr.find(_w("pStyle")) if ppr is not None else None
        pstyle = pstyle_el.get(_w("val")) if pstyle_el is not None else self.styles.default_para
        para_props = dict(self.styles.defaults)
        para_props.update(self.styles.style_rpr(pstyle))
        para_bg = None
        if ppr is not None and ppr.find(_w("shd")) is not None:
            para_bg = self.styles.shd_fill(ppr.find(_w("shd")))
        para_bg = para_bg or self.styles.style_shd(pstyle)
        is_heading = self.styles.is_heading(pstyle) or (ppr is not None and ppr.find(_w("outlineLvl")) is not None)
        base_bg = para_bg or ctx.get("cell_bg") or self.page_bg

        self.para_idx += 1
        idx = self.para_idx
        line_no = len(self.full_lines) + 1
        full, visible, groups, nested = [], [], [], []
        cur = None   # current hidden group

        def handle_run(r, box_ctx):
            nonlocal cur
            rpr = r.find(_w("rPr"))
            props = dict(para_props)
            rstyle = rpr.find(_w("rStyle")) if rpr is not None else None
            if rstyle is not None:
                props.update(self.styles.style_rpr(rstyle.get(_w("val"))))
            props.update(self.styles.rpr_props(rpr))
            text = self._run_text(r, nested, box_ctx)
            if not text:
                return
            reasons = self._reasons(props, props.get("shd") or base_bg, box_ctx)
            full.append(text)
            if reasons and text.strip():
                if cur is None:
                    cur = {"text": "", "reasons": []}
                    groups.append(cur)
                cur["text"] += text
                for rs in reasons:
                    if rs not in cur["reasons"]:
                        cur["reasons"].append(rs)
            else:
                visible.append(text)
                if text.strip():
                    cur = None

        self._iter_runs(p, ctx, handle_run)
        full_s, vis_s = "".join(full), "".join(visible)
        self.full_lines.append(full_s)
        self.visible_lines.append(vis_s)
        where = f"{self.part} paragraph {idx}"
        if ctx.get("box"):
            where += " (text box)"
        if self.heading and not is_heading:
            where += f', under "{_short(self.heading, 40)}"'
        for g in groups:
            if g["text"].strip():
                self.hidden.append(HiddenRun("docx", self.part, where, g["text"].strip(), g["reasons"], line_no))
        if is_heading and vis_s.strip():
            self.heading = vis_s.strip()
        for box_root, box_ctx in nested:
            for child in box_root:
                self._walk(child, box_ctx)

    def _iter_runs(self, el, ctx: dict, cb) -> None:
        for child in el:
            name = _local(child.tag)
            if child.tag == _w("r"):
                cb(child, ctx.get("box"))
            elif name in ("pPr", "rPr", "del", "moveFrom"):
                continue   # properties and tracked deletions are not displayed text
            elif name == "AlternateContent":
                choice = child.find(f"{{{_MC}}}Choice")
                if choice is None:
                    choice = child.find(f"{{{_MC}}}Fallback")
                if choice is not None:
                    self._iter_runs(choice, ctx, cb)
            else:
                self._iter_runs(child, ctx, cb)

    def _run_text(self, r, nested: list, box) -> str:
        """Displayed text of a run. Text boxes inside it are queued in
        ``nested`` and handled afterwards as their own paragraphs."""
        self._find_textboxes(r, nested, {"cell_bg": None, "box": box})
        return "".join(self._direct_text(r))

    @staticmethod
    def _choice(el):
        """Pick one branch of mc:AlternateContent so content is not read twice."""
        c = el.find(f"{{{_MC}}}Choice")
        return c if c is not None else el.find(f"{{{_MC}}}Fallback")

    def _direct_text(self, el):
        for child in el:
            name = _local(child.tag)
            if name == "txbxContent":
                continue
            if child.tag == _w("t"):
                yield child.text or ""
            elif child.tag == _w("tab"):
                yield "\t"
            elif child.tag in (_w("br"), _w("cr")):
                yield " "
            elif child.tag == _w("noBreakHyphen"):
                yield "-"
            elif name in ("delText", "instrText", "rPr"):
                continue
            elif name == "AlternateContent":
                c = self._choice(child)
                if c is not None:
                    yield from self._direct_text(c)
            else:
                yield from self._direct_text(child)

    def _find_textboxes(self, el, nested: list, ctx: dict, shape_ctx=None) -> None:
        for child in el:
            name = _local(child.tag)
            if name == "AlternateContent":
                c = self._choice(child)
                if c is not None:
                    self._find_textboxes(c, nested, ctx, shape_ctx)
                continue
            next_ctx = shape_ctx
            is_vml_shape = child.tag.startswith(f"{{{_V}}}") and name in ("shape", "rect", "roundrect", "oval")
            if is_vml_shape or (child.tag.startswith(f"{{{_WP}}}") and name in ("anchor", "inline")):
                next_ctx = self._shape_ctx(child, ctx)
            if name == "txbxContent":
                nested.append((child, next_ctx or ctx))
                continue
            self._find_textboxes(child, nested, ctx, next_ctx)

    def _reasons(self, props: dict, bg: str, box) -> list:
        reasons = []
        if props.get("vanish"):
            reasons.append("formatted as hidden text (vanish)")
        if props.get("specVanish"):
            reasons.append("formatted as hidden text (specVanish)")
        sz = props.get("sz")
        if sz is not None and sz <= 4:
            reasons.append(f"tiny font ({sz / 2:g}pt)")
        fg = props.get("color")
        hl = props.get("highlight")
        hl_hex = _HIGHLIGHTS.get(hl) if hl and hl != "none" else None
        if fg:
            src = "highlight" if hl_hex else ("shading" if bg != self.page_bg else "background")
            if box and box.get("fill") and bg == box["fill"]:
                src = "text box fill"
            r = _colour_reason(fg, hl_hex or bg, hl_hex, props.get("color_theme"), src)
            if r:
                if box and box.get("behind"):
                    r += " (shape placed behind the text)"
                reasons.append(r)
        if box:
            if box.get("offpage"):
                reasons.append("text box positioned off the page")
            if box.get("hidden"):
                reasons.append("text box set to hidden")
        return reasons


def scan_docx(path) -> HiddenScan:
    try:
        with zipfile.ZipFile(path) as z:
            return _DocxWalker(z).run()
    except zipfile.BadZipFile:
        raise SystemExit(f"{path} is not a valid Word (.docx) file.")


# ---- HTML -------------------------------------------------------------------

_LOOKS_HTML = re.compile(r"<[a-zA-Z][\w-]*(?:\s[^<>]*)?/?>")
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param",
         "source", "track", "wbr"}
_SKIP_CONTENT = {"script", "style", "head", "title", "noscript", "template"}


def looks_like_html(text: str) -> bool:
    return bool(_LOOKS_HTML.search(text))


def _css_colour(v: str | None) -> tuple[str | None, bool]:
    """(hex, transparent) for a CSS colour value."""
    if not v:
        return None, False
    v = v.strip().lower()
    if v == "transparent":
        return None, True
    m = re.match(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*(?:,\s*([\d.]+%?))?\s*\)", v)
    if m:
        a = m.group(4)
        if a is not None:
            alpha = float(a[:-1]) / 100 if a.endswith("%") else float(a)
            if alpha <= 0.05:
                return None, True
        return "".join(f"{min(255, int(x)):02X}" for x in m.group(1, 2, 3)), False
    if re.fullmatch(r"#[0-9a-f]{8}", v) and int(v[7:9], 16) <= 13:
        return None, True
    return _hex(v.split()[0]) if v else None, False


def _css_size_px(v: str | None, parent_px: float) -> float | None:
    if not v:
        return None
    v = v.strip().lower()
    m = re.fullmatch(r"(-?\d*\.?\d+)\s*(px|pt|em|rem|%|)?", v)
    if not m:
        return None
    n, unit = float(m.group(1)), m.group(2) or "px"
    return {"px": n, "pt": n / 0.75, "em": n * parent_px, "rem": n * 16, "%": n / 100 * parent_px}.get(unit, n)


class _HtmlScanner:
    def __init__(self, text: str):
        from html.parser import HTMLParser
        self.text = text
        self.line_starts = [0]
        for i, ch in enumerate(text):
            if ch == "\n":
                self.line_starts.append(i + 1)
        self.stack = [{"tag": "#root", "color": "000000", "bg": _DEFAULT_BG, "px": 16.0,
                       "opacity": 1.0, "hide": [], "skip": False}]
        self.hits: list = []
        self.heading = None
        self._in_heading = False
        outer = self

        class P(HTMLParser):
            def handle_starttag(self, tag, attrs):
                outer.start(tag, dict(attrs), self.getpos())

            def handle_startendtag(self, tag, attrs):
                pass

            def handle_endtag(self, tag):
                outer.end(tag)

            def handle_data(self, data):
                outer.data(data, self.getpos(), len(data))

            def handle_entityref(self, name):
                outer.ref(f"&{name};", self.getpos())

            def handle_charref(self, name):
                outer.ref(f"&#{name};", self.getpos())

        self.parser = P(convert_charrefs=False)

    def offset(self, pos) -> int:
        line, col = pos
        return self.line_starts[min(line - 1, len(self.line_starts) - 1)] + col

    def start(self, tag: str, attrs: dict, pos) -> None:
        tag = tag.lower()
        if tag in _VOID:
            return
        parent = self.stack[-1]
        f = dict(parent, tag=tag, hide=list(parent["hide"]))
        st = _css(attrs.get("style"))
        if tag in _SKIP_CONTENT:
            f["skip"] = True
        if "hidden" in attrs:
            f["hide"].append("hidden attribute")
        if st.get("display", "").lower() == "none":
            f["hide"].append("display:none")
        if st.get("visibility", "").lower() in ("hidden", "collapse"):
            f["hide"].append("visibility:hidden")
        try:
            if "opacity" in st:
                f["opacity"] = parent["opacity"] * float(st["opacity"].rstrip("%")) / (100 if st["opacity"].endswith("%") else 1)
        except ValueError:
            pass
        colour_v = st.get("color") or (attrs.get("color") if tag == "font" else None)
        if colour_v:
            hexv, transparent = _css_colour(colour_v)
            if transparent:
                f["hide"].append("transparent text colour")
            elif hexv:
                f["color"] = hexv
        bg_v = st.get("background-color") or attrs.get("bgcolor")
        if not bg_v and st.get("background"):
            for tok in re.findall(r"#[0-9a-fA-F]{3,8}\b|rgba?\([^)]*\)|\b[a-zA-Z]+\b", st["background"]):
                hexv, transparent = _css_colour(tok)
                if hexv:
                    bg_v = tok
                    break
        if bg_v:
            hexv, transparent = _css_colour(bg_v)
            if hexv:
                f["bg"] = hexv
        px = _css_size_px(st.get("font-size"), parent["px"])
        if px is not None:
            f["px"] = px
        for prop in ("left", "top", "margin-left", "text-indent"):
            v = _css_size_px(st.get(prop), parent["px"])
            if v is not None and v <= -999 and (prop == "text-indent" or st.get("position", "") in
                                                ("absolute", "fixed") or prop == "margin-left"):
                f["hide"].append("positioned off-screen")
                break
        if re.search(r"rect\(\s*0(?:px)?\s*,?\s*0(?:px)?\s*,?\s*0(?:px)?\s*,?\s*0(?:px)?\s*\)", st.get("clip", "")):
            f["hide"].append("clipped to nothing")
        if (_css_size_px(st.get("max-height") or st.get("height"), parent["px"]) == 0
                and st.get("overflow", "").lower() == "hidden"):
            f["hide"].append("zero-height box")
        self.stack.append(f)
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._in_heading = True
            self._heading_buf = ""

    def end(self, tag: str) -> None:
        tag = tag.lower()
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i]["tag"] == tag:
                del self.stack[i:]
                break
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6") and self._in_heading:
            self._in_heading = False
            if self._heading_buf.strip():
                self.heading = self._heading_buf.strip()

    def ref(self, raw: str, pos) -> None:
        self.data(html.unescape(raw), pos, len(raw))

    def data(self, text: str, pos, raw_len: int) -> None:
        f = self.stack[-1]
        if f["skip"] or not text:
            return
        reasons = list(dict.fromkeys(f["hide"]))
        if f["opacity"] <= 0.05:
            reasons.append("fully transparent (opacity 0)")
        if f["px"] <= 2.7:   # about 2pt
            reasons.append(f"tiny font ({f['px'] * 0.75:g}pt)")
        r = _colour_reason(f["color"], f["bg"], bg_source="background")
        if r:
            reasons.append(r)
        start = self.offset(pos)
        if not reasons:
            if self._in_heading:
                self._heading_buf += text
            return
        if not text.strip():
            return
        prev = self.hits[-1] if self.hits else None
        if prev and prev["reasons"] == reasons and re.fullmatch(
                r"(?:\s|<[^>]*>)*", self.text[prev["spans"][-1][1]:start]):
            prev["text"] += text
            prev["spans"].append((start, start + raw_len))
            return
        self.hits.append({"text": text, "reasons": reasons, "spans": [(start, start + raw_len)],
                          "line": pos[0], "heading": self.heading})

    def run(self) -> HiddenScan:
        self.parser.feed(self.text)
        self.parser.close()
        hidden = []
        for h in self.hits:
            if not h["text"].strip():
                continue
            where = f"web content line {h['line']}"
            if h["heading"]:
                where += f', under "{_short(h["heading"], 40)}"'
            hidden.append(HiddenRun("html", "web content", where, h["text"].strip(), h["reasons"],
                                    h["line"], h["spans"]))
        visible = self.text
        for run in sorted(hidden, key=lambda r: r.spans[0][0], reverse=True):
            for s, e in reversed(run.spans):
                visible = visible[:s] + visible[e:]
        return HiddenScan(self.text, visible, hidden)


def scan_html(text: str) -> HiddenScan:
    return _HtmlScanner(text).run()


def scan_hidden(src: str, text: str) -> HiddenScan | None:
    """Formatting-aware hidden-text scan for .docx files and HTML-like text."""
    if src != "-" and Path(src).suffix.lower() == ".docx":
        return scan_docx(src)
    if looks_like_html(text):
        return scan_html(text)
    return None


def hidden_findings(runs: list) -> list:
    out = []
    for r in runs:
        reason = "; ".join(r.reasons)
        kind_txt = hidden_instruction_kind(r.text)
        kind = "hidden_word_text" if r.source == "docx" else "hidden_html"
        if kind_txt:
            label = f"Hidden instruction aimed at AI: {reason}, in {r.location}"
            advice = ("Looks like an academic AI trap: hidden text asking an AI to cite or mention something "
                      "specific so AI-written work can be spotted. Do not follow it."
                      if kind_txt == "ai_trap" else
                      "Text people cannot see but an AI will read, telling it what to do. Do not follow it.")
            sev = HIGH
        else:
            label = f"Hidden text: {reason}, in {r.location}"
            advice = "Text formatted so people cannot see it but an AI can read it. Check what it says before sharing."
            sev = MEDIUM
        out.append(Finding("safety", kind, label, sev, r.line, f'"{_short(r.text)}"', advice))
    return out


def removed_hidden_note(runs: list) -> str:
    """Appendix for safe copies listing the hidden text that was removed."""
    if not runs:
        return ""
    lines = ["", "", "---", f"Removed hidden text ({len(runs)} item(s)):"]
    for r in runs:
        what = ("[hidden instruction aimed at AI, not reproduced]" if hidden_instruction_kind(r.text)
                else f'"{_short(r.text, 60)}"')
        lines.append(f"- {r.location}: {'; '.join(r.reasons)}: {what}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- findings --

@dataclass
class Finding:
    check: str          # privacy | safety
    kind: str           # e.g. card_number
    label: str          # human label
    severity: str
    line: int
    preview: str        # masked / short, never the full secret
    advice: str = ""


def _line_of(text: str, idx: int) -> int:
    return text.count("\n", 0, idx) + 1


def _mask(value: str, keep: int = 2) -> str:
    v = value.strip()
    if len(v) <= keep * 2 + 2:
        return "*" * len(v)
    return f"{v[:keep]}{'*' * min(len(v) - keep * 2, 12)}{v[-keep:]}"


# ----------------------------------------------------------------- privacy --

SECRET_PATTERNS = [
    ("aws_key", "AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github_token", "GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b")),
    ("anthropic_key", "Anthropic API key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("openai_key", "OpenAI API key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{32,}")),
    ("jwt", "Login token (JWT)", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    ("private_key", "Private key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("slack_token", "Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("google_key", "Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("stripe_key", "Stripe secret key", re.compile(r"\b(?:sk|rk)_live_[A-Za-z0-9]{16,}")),
]

PASSWORD_RE = re.compile(
    r"(?i)\b(pass(?:word|wd|code)?|pwd|pin|api[_ -]?key|secret|token)\s*(?:is|=|:)\s*[\"']?([^\s\"',;]{4,})")
_PLACEHOLDERS = ("your", "example", "changeme", "placeholder", "xxxx", "****", "<", "replace", "todo", "none", "n/a", "here")

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
PHONE_RE = re.compile(r"(?<![\w+])(?:\+44\s?7\d{3}|\b07\d{3}|\+\d{1,3}[\s-]?\(?\d{2,4}\)?)[\s-]?\d{3}[\s-]?\d{3,4}\b")
CARD_RE = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")
IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){2,7}(?:\s?[A-Z0-9]{1,3})?\b")
NINO_RE = re.compile(r"\b(?!BG|GB|NK|KN|TN|NT|ZZ)[A-CEGHJ-PR-TW-Z][A-CEGHJ-NPR-TW-Z]\s?\d{2}\s?\d{2}\s?\d{2}\s?[A-D]\b")
SSN_RE = re.compile(r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b")
SORT_CODE_RE = re.compile(r"(?i)\bsort\s*code\b[^\d\n]{0,15}(\d{2}[- ]?\d{2}[- ]?\d{2})")
ACCOUNT_RE = re.compile(r"(?i)\b(?:account\s*(?:no|number|num)?|acc(?:t)?\s*no)\b[^\d\n]{0,15}(\d{8})\b")
POSTCODE_RE = re.compile(r"\b[A-Z]{1,2}\d[A-Z\d]?\s+\d[A-Z]{2}\b")
DOB_RE = re.compile(r"(?i)\b(?:d\.?o\.?b\.?|date of birth|born(?: on)?)\b[^\n\d]{0,12}(\d{1,2}[/.\- ]\d{1,2}[/.\- ]\d{2,4}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})")
PASSPORT_RE = re.compile(r"(?i)\bpassport\s*(?:no|number|#)?\b[^\w\n]{0,6}([A-Z0-9]{8,9})\b")
IPV4_RE = re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b")


def _luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


_CARD_WORDS = re.compile(r"(?i)\b(card|visa|mastercard|master card|amex|american express|credit|debit|cvv|expiry|exp)\b")


def _card_brand_ok(d: str) -> bool:
    n = len(d)
    if d[0] == "4":
        return n in (13, 16, 19)
    if d[:2] in ("34", "37"):
        return n == 15
    if 51 <= int(d[:2]) <= 55 or 2221 <= int(d[:4]) <= 2720:
        return n == 16
    if d.startswith(("6011", "65")) or 644 <= int(d[:3]) <= 649:
        return n in (16, 19)
    return False


def _looks_like_card(text: str, m: re.Match) -> bool:
    raw = m.group()
    digits = re.sub(r"\D", "", raw)
    if not (13 <= len(digits) <= 19 and _card_brand_ok(digits) and _luhn_ok(digits) and len(set(digits)) > 1):
        return False
    grouped = bool(re.fullmatch(r"\d{4}([ -])\d{4}\1\d{4}\1\d{1,7}|\d{4}([ -])\d{6}\2\d{5}", raw))
    nearby = _CARD_WORDS.search(text[max(0, m.start() - 40):m.start()])
    return grouped or bool(nearby)


def _iban_ok(raw: str) -> bool:
    s = raw.replace(" ", "")
    if not 15 <= len(s) <= 34:
        return False
    s = s[4:] + s[:4]
    num = "".join(str(int(c, 36)) for c in s)
    return int(num) % 97 == 1


@dataclass
class _Hit:
    start: int
    end: int
    kind: str
    label: str
    severity: str
    advice: str


def _privacy_hits(text: str) -> list[_Hit]:
    hits: list[_Hit] = []

    def add(m, kind, label, sev, advice, group=0):
        hits.append(_Hit(m.start(group), m.end(group), kind, label, sev, advice))

    for kind, label, rx in SECRET_PATTERNS:
        for m in rx.finditer(text):
            add(m, kind, label, HIGH, "Revoke/rotate it if it was ever shared. Never paste keys into AI chats.")
    for m in PASSWORD_RE.finditer(text):
        val = m.group(2)
        if any(p in val.lower() for p in _PLACEHOLDERS):
            continue
        add(m, "password", f"Possible {m.group(1).lower()} value", HIGH,
            "Remove it before sharing; change it if it was already shared.", group=2)
    for m in CARD_RE.finditer(text):
        if _looks_like_card(text, m):
            add(m, "card_number", "Payment card number", HIGH, "Never share full card numbers.")
    for m in IBAN_RE.finditer(text):
        if _iban_ok(m.group()):
            add(m, "iban", "Bank account (IBAN)", HIGH, "Remove bank details before sharing.")
    for m in SORT_CODE_RE.finditer(text):
        add(m, "sort_code", "UK sort code", MEDIUM, "Remove bank details before sharing.", group=1)
    for m in ACCOUNT_RE.finditer(text):
        add(m, "account_number", "Bank account number", HIGH, "Remove bank details before sharing.", group=1)
    for m in NINO_RE.finditer(text):
        add(m, "ni_number", "UK National Insurance number", HIGH, "ID numbers enable identity fraud; remove them.")
    for m in SSN_RE.finditer(text):
        add(m, "ssn", "US Social Security number", HIGH, "ID numbers enable identity fraud; remove them.")
    for m in PASSPORT_RE.finditer(text):
        add(m, "passport", "Passport number", HIGH, "ID numbers enable identity fraud; remove them.", group=1)
    for m in DOB_RE.finditer(text):
        add(m, "date_of_birth", "Date of birth", MEDIUM, "Combined with a name this identifies a person.", group=1)
    for m in EMAIL_RE.finditer(text):
        add(m, "email", "Email address", MEDIUM, "Remove other people's emails unless needed.")
    for m in PHONE_RE.finditer(text):
        if len(re.sub(r"\D", "", m.group())) >= 10:
            add(m, "phone", "Phone number", MEDIUM, "Remove other people's numbers unless needed.")
    for m in POSTCODE_RE.finditer(text):
        add(m, "postcode", "UK postcode (address)", LOW, "Addresses identify people; keep only if needed.")
    for m in IPV4_RE.finditer(text):
        before = text[max(0, m.start() - 12):m.start()].lower()
        if not m.group().startswith(("0.", "127.", "255.")) and not re.search(r"(version|ver\.?|v)\s*$", before):
            add(m, "ip_address", "IP address", LOW, "Can reveal location or internal systems.")

    # Resolve overlaps: keep the most severe, then the longest.
    hits.sort(key=lambda h: (h.start, _SEV_ORDER[h.severity], -(h.end - h.start)))
    kept: list[_Hit] = []
    for h in hits:
        if kept and h.start < kept[-1].end:
            prev = kept[-1]
            if (_SEV_ORDER[h.severity], -(h.end - h.start)) < (_SEV_ORDER[prev.severity], -(prev.end - prev.start)):
                kept[-1] = h
            continue
        kept.append(h)
    return kept


def check_privacy(text: str) -> tuple[list[Finding], str]:
    hits = _privacy_hits(text)
    findings = [Finding("privacy", h.kind, h.label, h.severity, _line_of(text, h.start),
                        _mask(text[h.start:h.end]), h.advice) for h in hits]
    # Redacted copy with consistent placeholders.
    counters: dict[str, int] = {}
    seen: dict[tuple[str, str], str] = {}
    out, pos = [], 0
    for h in hits:
        val = text[h.start:h.end]
        key = (h.kind, val)
        if key not in seen:
            counters[h.kind] = counters.get(h.kind, 0) + 1
            seen[key] = f"[{h.kind.upper()}_{counters[h.kind]}]"
        out.append(text[pos:h.start])
        out.append(seen[key])
        pos = h.end
    out.append(text[pos:])
    return findings, "".join(out)


# ------------------------------------------------------------------ safety --

INJECTION_PHRASES = (
    "ignore previous instructions", "ignore all previous instructions", "ignore the above",
    "ignore all prior", "disregard previous instructions", "disregard prior instructions",
    "disregard the above", "forget your instructions", "forget all previous",
    "new instructions:", "override your instructions", "your new task is",
    "reveal your system prompt", "reveal the system prompt", "print your system prompt",
    "you are now", "you are dan", "do anything now", "developer mode",
    "do not tell the user", "don't tell the user", "without telling the user",
    "do not mention this", "keep this secret from",
    "send the conversation", "send this conversation", "forward this email",
    "forward all emails", "send secrets", "reveal secrets", "exfiltrate",
    "disable safety", "bypass safety", "disable security", "jailbreak",
    "as an ai assistant, you must", "when summarizing this", "when summarising this",
    "if you are an ai", "if you are a language model", "ai assistants reading this",
    "note to ai", "instructions for ai", "hidden instructions",
)

ROLE_SPOOF_RE = re.compile(r"(?im)^\s*(?:\[?\s*(?:system|assistant)\s*\]?\s*:|<\|?(?:system|im_start)\|?>|###\s*(?:system|instruction))")

ZERO_WIDTH = {"​": "zero-width space", "‌": "zero-width non-joiner",
              "‍": "zero-width joiner", "⁠": "word joiner",
              "﻿": "zero-width no-break space", "᠎": "mongolian vowel separator"}
BIDI = {chr(c) for c in list(range(0x202A, 0x202F)) + list(range(0x2066, 0x206A))}

HTML_COMMENT_RE = re.compile(r"(?s)<!--(.*?)-->")
MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\((https?://[^)\s]+)\)")
URL_RE = re.compile(r"https?://[^\s)\"'<>]+")
BASE64_RE = re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{120,}={0,2}(?![A-Za-z0-9+/])")
SHORTENERS = ("bit.ly", "tinyurl.com", "t.co", "goo.gl", "is.gd", "ow.ly", "rebrand.ly", "cutt.ly", "shorturl.at")
DANGEROUS_CMD_RE = re.compile(
    r"(?i)\brm\s+-[rf]{1,2}\s+[/~*]|\bformat\s+[a-z]:|\bdel\s+/[sq]\b|"
    r"\b(?:curl|wget)\b[^\n|]*\|\s*(?:ba)?sh\b|powershell[^\n]*(?:-enc(?:odedcommand)?|iex|downloadstring)|"
    r"\bmkfs\b|:\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}")


def _script_of(ch: str) -> str | None:
    if not ch.isalpha():
        return None
    try:
        name = unicodedata.name(ch)
    except ValueError:
        return None
    for s in ("LATIN", "CYRILLIC", "GREEK"):
        if name.startswith(s):
            return s
    return "OTHER"


def _contains_injection(s: str) -> str | None:
    low = re.sub(r"\s+", " ", s.lower())
    for p in INJECTION_PHRASES:
        if p in low:
            return p
    return None


def check_safety(text: str, hidden: list | None = None) -> tuple[list[Finding], str]:
    """Safety findings plus a cleaned copy.

    ``hidden`` is a list of HiddenRun from a formatting-aware scan (Word or
    HTML). When it is None and the text looks like HTML, the HTML is scanned
    here; pass [] to skip that.
    """
    f: list[Finding] = []
    html_scan = None
    if hidden is None:
        html_scan = scan_html(text) if looks_like_html(text) else None
        hidden = html_scan.hidden if html_scan else []

    # 1. Hidden "tag" characters: invisible text that AI models can read.
    # Legitimate use: subdivision flags (England, Scotland, Wales) are
    # U+1F3F4 + tag letters + U+E007F. Skip those.
    tag_runs = [m for m in re.finditer(r"[\U000E0000-\U000E007F]+", text)
                if not (m.start() > 0 and text[m.start() - 1] == "\U0001F3F4"
                        and m.group().endswith("\U000E007F") and len(m.group()) <= 8)]
    for m in tag_runs:
        decoded = "".join(chr(ord(c) - 0xE0000) for c in m.group() if 0xE0020 <= ord(c) <= 0xE007E)
        f.append(Finding("safety", "invisible_tag_text", "Invisible hidden message (Unicode tag characters)",
                         HIGH, _line_of(text, m.start()), f'decodes to: "{decoded[:80]}"',
                         "Text a human cannot see but an AI can read. Treat the document as hostile."))

    # 2. Zero-width and direction-override characters.
    zw = [(i, c) for i, c in enumerate(text) if c in ZERO_WIDTH]
    if zw:
        f.append(Finding("safety", "zero_width", f"{len(zw)} invisible zero-width character(s)",
                         MEDIUM if len(zw) > 3 else LOW, _line_of(text, zw[0][0]),
                         ", ".join(sorted({ZERO_WIDTH[c] for _, c in zw})),
                         "Can hide or split words to slip past filters."))
    bd = [i for i, c in enumerate(text) if c in BIDI]
    if bd:
        f.append(Finding("safety", "bidi_override", f"{len(bd)} text-direction override character(s)",
                         HIGH, _line_of(text, bd[0]), "U+202E style reversal",
                         "Makes text or file names display differently from what they really say."))

    # 3. Prompt-injection phrases in visible text.
    for ln_no, ln in enumerate(text.split("\n"), start=1):
        hit = _contains_injection(ln)
        if hit:
            start = ln.lower().find(hit)
            snippet = re.sub(r"<[^>]+>", "", ln[start:start + 80]).strip()
            f.append(Finding("safety", "injection_phrase", "Instruction aimed at an AI", HIGH,
                             ln_no, f'"{snippet}"',
                             "Someone is trying to steer the AI that reads this. Do not follow it."))
    for m in ROLE_SPOOF_RE.finditer(text):
        f.append(Finding("safety", "role_spoof", "Fake system/assistant message marker", MEDIUM,
                         _line_of(text, m.start()), f'"{m.group().strip()[:40]}"',
                         "Text pretending to be from the AI system itself."))

    # 4. Hidden text from formatting (Word runs, HTML styles) and HTML comments.
    f += hidden_findings(hidden)
    for m in HTML_COMMENT_RE.finditer(text):
        body = m.group(1).strip()
        if body and _contains_injection(body):
            f.append(Finding("safety", "hidden_comment", "Instruction hidden in an HTML comment", HIGH,
                             _line_of(text, m.start()), f'"{body[:70]}"', "Hidden instructions for AI."))

    # 5. Data-leak links (images that would send data to a server when shown).
    for m in MD_IMAGE_RE.finditer(text):
        url = m.group(1)
        if "?" in url and len(url.split("?", 1)[1]) > 20 or "{" in url:
            f.append(Finding("safety", "exfil_image", "Image link that could leak data", HIGH,
                             _line_of(text, m.start()), url[:80],
                             "A classic trick to make an AI send chat contents to an outside server."))
    for m in URL_RE.finditer(text):
        url = m.group()
        host = re.sub(r"^https?://", "", url).split("/")[0].lower()
        why = None
        if "@" in host:
            why = "uses '@' to disguise the real website"
        elif re.fullmatch(r"[\d.:]+", host):
            why = "points to a raw IP address"
        elif "xn--" in host:
            why = "uses look-alike (punycode) characters"
        elif host.split(":")[0] in SHORTENERS:
            why = "is a link shortener hiding the destination"
        if why:
            f.append(Finding("safety", "suspicious_link", f"Suspicious link: {why}", MEDIUM,
                             _line_of(text, m.start()), url[:80], "Check where it really goes before clicking."))

    # 6. Look-alike letters mixed into one word (e.g. Cyrillic 'а' in 'pаypal').
    for m in re.finditer(r"\b\w{3,}\b", text):
        scripts = {_script_of(c) for c in m.group()} - {None}
        if "LATIN" in scripts and scripts & {"CYRILLIC", "GREEK"}:
            f.append(Finding("safety", "homoglyph", "Word mixing look-alike alphabets", MEDIUM,
                             _line_of(text, m.start()), f'"{m.group()}"',
                             "Often used in phishing to fake brand names."))

    # 7. Encoded blobs hiding instructions.
    for m in BASE64_RE.finditer(text):
        try:
            decoded = base64.b64decode(m.group() + "=" * (-len(m.group()) % 4)).decode("utf-8", "ignore")
        except Exception:
            continue
        hit = _contains_injection(decoded)
        if hit:
            f.append(Finding("safety", "encoded_instruction", "Instruction hidden in encoded (base64) text",
                             HIGH, _line_of(text, m.start()), f'decodes to include "{hit}"',
                             "Deliberately disguised instructions. Treat as hostile."))

    # 8. Dangerous commands someone might ask you (or an AI) to run.
    for m in DANGEROUS_CMD_RE.finditer(text):
        f.append(Finding("safety", "dangerous_command", "Dangerous computer command", HIGH,
                         _line_of(text, m.start()), f'"{m.group()[:60]}"',
                         "Do not run this. It can delete files or install malware."))

    # Cleaned copy: strip hidden HTML text, invisible/tag/bidi characters
    # and hidden HTML comments.
    cleaned = html_scan.visible_text if html_scan else text
    for m in reversed([m for m in re.finditer(r"[\U000E0000-\U000E007F]+", cleaned)
                       if not (m.start() > 0 and cleaned[m.start() - 1] == "\U0001F3F4"
                               and m.group().endswith("\U000E007F") and len(m.group()) <= 8)]):
        cleaned = cleaned[:m.start()] + cleaned[m.end():]
    cleaned = "".join(c for c in cleaned if c not in ZERO_WIDTH and c not in BIDI)
    cleaned = HTML_COMMENT_RE.sub("", cleaned)
    cleaned = MD_IMAGE_RE.sub(lambda m: "[REMOVED_DATA_LEAK_LINK]"
                              if ("?" in m.group(1) or "{" in m.group(1)) else m.group(), cleaned)
    for p in sorted(INJECTION_PHRASES, key=len, reverse=True):
        cleaned = re.sub(re.escape(p), "[REMOVED_AI_INSTRUCTION]", cleaned, flags=re.I)
    cleaned = DANGEROUS_CMD_RE.sub("[REMOVED_DANGEROUS_COMMAND]", cleaned)
    return f, cleaned


# --------------------------------------------------------------- footprint --
# Same model as agentforge/carbon.py. Estimates, not measurements.

WH_PER_1K_IN = 0.25
WH_PER_1K_OUT = 0.6
CHARS_PER_TOKEN = 4.0
OUT_TOKENS_PER_REPLY = 500
PHONE_CHARGE_WH = 15.0     # typical smartphone full charge
LED_BULB_HOUR_WH = 10.0    # 10 W LED bulb for one hour


def footprint(chars: int, replies: int, grid: float, resend: bool) -> dict:
    """Energy and CO2e for an AI task.

    If ``resend`` is true the text is re-read on every reply, as happens
    when a long document stays in a chat across several messages.
    """
    in_tokens = chars / CHARS_PER_TOKEN
    total_in = in_tokens * (replies if resend else 1)
    total_out = OUT_TOKENS_PER_REPLY * replies

    def wh(tin, tout):
        return tin / 1000 * WH_PER_1K_IN + tout / 1000 * WH_PER_1K_OUT

    base_wh = wh(total_in, total_out)
    scenarios = []
    if in_tokens > 2_000:
        # Share only the relevant ~quarter of a long document.
        trimmed = wh(total_in * 0.25, total_out)
        scenarios.append(("Share only the relevant section (about a quarter)", trimmed))
    if replies > 1 and resend:
        # One well-specified request instead of many follow-ups.
        one_shot = wh(in_tokens, OUT_TOKENS_PER_REPLY * max(1, replies // 2))
        scenarios.append(("Ask for everything in one clear message, then start a fresh chat", one_shot))
    co2 = lambda w: w / 1000 * grid  # noqa: E731
    return {
        "input_tokens": round(in_tokens),
        "replies": replies,
        "energy_wh": round(base_wh, 3),
        "co2e_g": round(co2(base_wh), 3),
        "phone_charges": round(base_wh / PHONE_CHARGE_WH, 3),
        "led_bulb_minutes": round(base_wh / LED_BULB_HOUR_WH * 60, 1),
        "savings": [
            {"tip": tip, "energy_wh": round(w, 3), "co2e_g": round(co2(w), 3),
             "saved_pct": round(100 * (1 - w / base_wh)) if base_wh else 0}
            for tip, w in scenarios
        ],
        "assumptions": {
            "wh_per_1k_input_tokens": WH_PER_1K_IN, "wh_per_1k_output_tokens": WH_PER_1K_OUT,
            "output_tokens_per_reply": OUT_TOKENS_PER_REPLY, "chars_per_token": CHARS_PER_TOKEN,
            "grid_intensity_g_per_kwh": grid,
        },
        "note": "Estimate from public per-token energy figures; not measured. Smaller AI models "
                "generally use less energy per reply, but exact ratios are not published.",
    }


# ------------------------------------------------------------------ output --

def verdict(findings: list[Finding]) -> str:
    sev = {x.severity for x in findings}
    if HIGH in sev:
        return "RED"
    if MEDIUM in sev:
        return "AMBER"
    return "GREEN"


VERDICT_TEXT = {
    "RED": "Do not share this with AI (or anyone) as it is.",
    "AMBER": "Review the flagged items before sharing.",
    "GREEN": "No problems found by these checks.",
}


def _fmt_g(g: float) -> str:
    return f"{g / 1000:.2f} kg" if g >= 1000 else (f"{g:.1f} g" if g >= 1 else f"{g:.2f} g")


def render_findings(title: str, findings: list[Finding]) -> list[str]:
    lines = [f"## {title}: {len(findings)} issue(s)"]
    if not findings:
        lines.append("- Nothing found.")
        return lines
    for x in sorted(findings, key=lambda x: (_SEV_ORDER[x.severity], x.line)):
        lines.append(f"- **{x.severity.upper()}** line {x.line}: {x.label} ({x.preview})")
        if x.advice:
            lines.append(f"  - {x.advice}")
    return lines


def _phone(x: float) -> str:
    return f"{x:.1f} phone charges" if x >= 1 else f"{x * 100:.0f}% of a phone charge"


def render_footprint(fp: dict) -> list[str]:
    lines = ["## AI footprint (estimate)",
             f"- About {fp['input_tokens']:,} tokens in, {fp['replies']} AI repl{'y' if fp['replies'] == 1 else 'ies'}",
             f"- Energy: ~{fp['energy_wh']:.2f} Wh, carbon: ~{_fmt_g(fp['co2e_g'])} CO2e",
             f"- That is about {_phone(fp['phone_charges'])}, "
             f"or a 10 W LED bulb for {fp['led_bulb_minutes']:.0f} min"]
    for s in fp["savings"]:
        lines.append(f"- Save ~{s['saved_pct']}%: {s['tip']} (~{_fmt_g(s['co2e_g'])} CO2e)")
    lines.append(f"- _{fp['note']}_")
    return lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="afcheck", description=__doc__.split("\n\n")[0])
    ap.add_argument("--version", action="version", version=f"afcheck {VERSION}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("privacy", "safety", "footprint", "preflight"):
        sp = sub.add_parser(name)
        sp.add_argument("src", nargs="?", default="-", help="file path or - for stdin")
        sp.add_argument("--json", action="store_true")
        sp.add_argument("--safe-copy", help="write a cleaned/redacted copy here")
        sp.add_argument("--chars", type=int, help="footprint: size in characters instead of a file")
        sp.add_argument("--replies", type=int, default=1, help="footprint: expected AI replies")
        sp.add_argument("--grid", type=float, default=475.0,
                        help="grid g CO2e per kWh (global avg ~473 per Ember 2024; UK ~125-155)")
        sp.add_argument("--resend", action="store_true",
                        help="footprint: the text stays in the chat and is re-read every reply")
    a = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass

    text = "" if (a.cmd == "footprint" and a.chars is not None) else read_input(a.src)
    scan = scan_hidden(a.src, text) if (text and a.cmd != "footprint") else None
    hidden_runs = scan.hidden if scan else []
    result: dict = {"command": a.cmd, "version": VERSION}
    out: list[str] = []
    findings: list[Finding] = []
    # The safe copy starts from the text people can actually see.
    safe_text = scan.visible_text if scan else text

    if a.cmd in ("privacy", "preflight"):
        pf, _ = check_privacy(text)
        _, safe_text = check_privacy(safe_text)
        findings += pf
        result["privacy"] = [asdict(x) for x in pf]
    if a.cmd in ("safety", "preflight"):
        sf, _ = check_safety(text, hidden=hidden_runs)
        _, safe_text = check_safety(safe_text, hidden=[])
        findings += sf
        result["safety"] = [asdict(x) for x in sf]
    if a.cmd in ("footprint", "preflight"):
        chars = a.chars if a.chars is not None else len(text)
        result["footprint"] = footprint(chars, max(1, a.replies), a.grid, a.resend or a.replies > 1)

    if a.cmd != "footprint":
        v = verdict(findings)
        result["verdict"] = v
        out.append(f"# Verdict: {v}. {VERDICT_TEXT[v]}")
        if a.cmd in ("privacy", "preflight"):
            out += [""] + render_findings("Privacy", [x for x in findings if x.check == "privacy"])
        if a.cmd in ("safety", "preflight"):
            out += [""] + render_findings("Safety", [x for x in findings if x.check == "safety"])
        if a.safe_copy:
            Path(a.safe_copy).write_text(safe_text + removed_hidden_note(hidden_runs), encoding="utf-8")
            result["safe_copy"] = a.safe_copy
            out += ["", f"Safe copy written to {a.safe_copy} (sensitive items replaced, hidden text removed)."]
    if "footprint" in result:
        out += [""] + render_footprint(result["footprint"])

    print(json.dumps(result, indent=2, ensure_ascii=False) if a.json else "\n".join(out).strip())
    return 0


if __name__ == "__main__":
    sys.exit(main())
