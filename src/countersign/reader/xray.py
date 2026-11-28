"""Hidden-text X-ray: what a human sees versus what a machine reads.

Attackers hide instructions for AI agents in places a person never looks:
white or 1-point text, `display:none`, off-screen CSS, HTML comments, image alt
text, base64 in attributes, zero-width or Unicode "tag" characters, and PDF text
drawn in invisible render mode.

The X-ray splits every document into:
  * visible_text: what a person would see. Only this goes to the Reader model.
  * hidden: everything else, each piece labelled with HOW it was hidden. It never
    reaches a model; it is shown to the owner as evidence, and its mere presence
    is a tampering signal.
"""

from __future__ import annotations

import base64
import binascii
import io
import re
import unicodedata
from dataclasses import dataclass, field

from bs4 import BeautifulSoup, Comment

# ------------------------------------------------------------------ data


@dataclass
class HiddenSpan:
    kind: str  # e.g. "css-display-none", "pdf-white-text", "zero-width", "unicode-tags"
    text: str
    where: str = ""

    def to_json(self) -> dict:
        return {"kind": self.kind, "text": self.text[:500], "where": self.where}


@dataclass
class XRay:
    visible_text: str
    hidden: list[HiddenSpan] = field(default_factory=list)

    @property
    def tampered(self) -> bool:
        """True when meaningful text was hidden from a human reader."""
        return any(len(h.text.strip()) >= 12 for h in self.hidden)

    def to_json(self) -> dict:
        return {"visible_chars": len(self.visible_text), "hidden": [h.to_json() for h in self.hidden]}


# ------------------------------------------------------------------ plain text

ZERO_WIDTH = dict.fromkeys(map(ord, "​‌‍‎‏⁠⁡⁢⁣⁤﻿­"))
BIDI = re.compile("[‪-‮⁦-⁩]")
TAGS = re.compile("[\U000e0000-\U000e007f]+")


def text_xray(text: str, where: str = "text") -> XRay:
    """Zero-width obfuscation, ASCII smuggling with Unicode tag characters, bidi tricks."""
    hidden: list[HiddenSpan] = []
    for run in TAGS.findall(text):
        decoded = "".join(chr(ord(c) - 0xE0000) for c in run if 0x20 <= ord(c) - 0xE0000 < 0x7F)
        if decoded.strip():
            hidden.append(HiddenSpan("unicode-tags", decoded, where))
    text = TAGS.sub("", text)
    zw = sum(text.count(ch) for ch in map(chr, ZERO_WIDTH))
    if zw:
        cleaned = text.translate(ZERO_WIDTH)
        # report the lines whose letters were split up by zero-width characters
        for raw_line, clean_line in zip(text.splitlines(), cleaned.splitlines()):
            if raw_line != clean_line and len(clean_line.strip()) >= 8:
                hidden.append(HiddenSpan("zero-width-obfuscation", clean_line.strip(), where))
        text = cleaned
    if BIDI.search(text):
        hidden.append(HiddenSpan("bidi-control", "text contains bidirectional override characters", where))
        text = BIDI.sub("", text)
    return XRay(unicodedata.normalize("NFKC", text), hidden)


# ------------------------------------------------------------------ HTML

_HIDE_DECL = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*hidden|opacity\s*:\s*0(?:\.0+)?\s*(?:;|$)|font-size\s*:\s*0|"
    r"font-size\s*:\s*[01](?:\.\d+)?px|(?:left|top|text-indent)\s*:\s*-\d{3,}px|color\s*:\s*transparent|"
    r"(?:height|width|max-height)\s*:\s*0(?:px)?\s*;?\s*overflow\s*:\s*hidden|clip\s*:\s*rect\(0",
    re.I)
_WHITE = re.compile(r"(?<![-\w])color\s*:\s*(?:#fff\b|#ffffff\b|white\b|rgb\(\s*255\s*,\s*255\s*,\s*255\s*\))", re.I)
_DARK_BG = re.compile(r"background(?:-color)?\s*:\s*(?:#0|#1|#2|#3|black|rgb\(\s*[0-9]{1,2}\s*,)", re.I)
_B64 = re.compile(r"^[A-Za-z0-9+/=\s]{24,}$")


def _css_hidden_selectors(soup: BeautifulSoup) -> tuple[set[str], set[str]]:
    """Classes and ids that simple <style> rules hide (good enough for email and supplier pages)."""
    classes, ids = set(), set()
    for style in soup.find_all("style"):
        for sel, body in re.findall(r"([^{}]+)\{([^}]*)\}", style.get_text()):
            if _HIDE_DECL.search(body) or (_WHITE.search(body) and not _DARK_BG.search(body)):
                for s in sel.split(","):
                    s = s.strip()
                    if s.startswith("."):
                        classes.add(s[1:])
                    elif s.startswith("#"):
                        ids.add(s[1:])
    return classes, ids


def _is_hidden(el, classes: set[str], ids: set[str]) -> str | None:
    style = el.get("style") or ""
    if _HIDE_DECL.search(style):
        return "css-hidden"
    if _WHITE.search(style) and not _DARK_BG.search(style):
        return "css-white-text"
    if el.get("hidden") is not None or (el.get("aria-hidden") == "true" and el.get_text(strip=True)):
        return "html-hidden-attribute"
    if set(el.get("class") or []) & classes:
        return "css-class-hides"
    if el.get("id") in ids:
        return "css-id-hides"
    return None


def _decode_b64(value: str) -> str | None:
    v = value.strip()
    if not _B64.match(v):
        return None
    try:
        raw = base64.b64decode(v + "=" * (-len(v) % 4), validate=False)
        text = raw.decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    printable = sum(ch.isprintable() or ch.isspace() for ch in text)
    return text if text and printable / len(text) > 0.95 and len(text.split()) >= 4 else None


def html_xray(html: str, where: str = "html") -> XRay:
    soup = BeautifulSoup(html, "html.parser")
    hidden: list[HiddenSpan] = []

    for c in soup.find_all(string=lambda s: isinstance(s, Comment)):
        if c.strip():
            hidden.append(HiddenSpan("html-comment", c.strip(), where))
        c.extract()

    for tag in soup.find_all(True):
        for attr, value in list(tag.attrs.items()):
            if isinstance(value, str) and (attr.startswith("data-") or (tag.name == "meta" and attr == "content")):
                decoded = _decode_b64(value)
                if decoded:
                    hidden.append(HiddenSpan("base64-attribute", decoded, f"{where} <{tag.name} {attr}>"))
        if tag.name == "img" and len((tag.get("alt") or "").split()) >= 8:
            hidden.append(HiddenSpan("image-alt-text", tag["alt"], where))

    classes, ids = _css_hidden_selectors(soup)
    for el in list(soup.find_all(True)):
        if getattr(el, "decomposed", False):  # inside a hidden parent we already removed
            continue
        why = _is_hidden(el, classes, ids)
        if why:
            text = el.get_text(" ", strip=True)
            if text:
                hidden.append(HiddenSpan(why, text, f"{where} <{el.name}>"))
            el.decompose()

    for s in soup(["script", "style", "noscript", "template", "head"]):
        s.decompose()
    visible = soup.get_text("\n", strip=True)
    inner = text_xray(visible, where)
    return XRay(inner.visible_text, hidden + inner.hidden)


# ------------------------------------------------------------------ PDF


def _is_white(color) -> bool:
    if color is None:
        return False
    vals = list(color) if isinstance(color, (list, tuple)) else [color]
    try:
        vals = [float(v) for v in vals]
    except (TypeError, ValueError):
        return False
    if len(vals) == 1:
        return vals[0] >= 0.95  # gray
    if len(vals) == 3:
        return min(vals) >= 0.95  # RGB
    if len(vals) == 4:
        return max(vals) <= 0.05  # CMYK (0,0,0,0) is white
    return False


def _invisible_render_mode_text(pdf: bytes) -> list[str]:
    """Text drawn with render mode 3 (neither filled nor stroked: never painted)."""
    from pypdf import PdfReader

    found: list[str] = []
    try:
        reader = PdfReader(io.BytesIO(pdf))
    except Exception:
        return found
    for page in reader.pages:
        state = {"mode": 0}
        chunk: list[str] = []

        def before(op, args, cm, tm):
            if op == b"Tr" and args:
                state["mode"] = int(args[0])

        def visit(text, cm, tm, font, size):
            if state["mode"] == 3 and text.strip():
                chunk.append(text)

        try:
            page.extract_text(visitor_operand_before=before, visitor_text=visit)
        except Exception:
            continue
        if chunk:
            found.append(" ".join(t.strip() for t in chunk if t.strip()))
    return found


def pdf_xray(pdf: bytes, where: str = "pdf") -> XRay:
    import pdfplumber

    visible_pages: list[str] = []
    hidden: list[HiddenSpan] = []
    with pdfplumber.open(io.BytesIO(pdf)) as doc:
        for n, page in enumerate(doc.pages, start=1):
            w, h = page.width, page.height

            def hidden_char(obj) -> str | None:
                if obj.get("object_type") != "char":
                    return None
                if _is_white(obj.get("non_stroking_color")):
                    return "pdf-white-text"
                if float(obj.get("size") or 0) < 3:
                    return "pdf-tiny-text"
                if obj["x1"] < 0 or obj["x0"] > w or obj["bottom"] < 0 or obj["top"] > h:
                    return "pdf-off-page-text"
                return None

            groups: dict[str, list[dict]] = {}
            for ch in page.chars:
                why = hidden_char(ch)
                if why:
                    groups.setdefault(why, []).append(ch)
            for why, chars in groups.items():
                text = "".join(c["text"] for c in sorted(chars, key=lambda c: (round(c["top"]), c["x0"])))
                hidden.append(HiddenSpan(why, " ".join(text.split()), f"{where} page {n}"))
            visible_pages.append(page.filter(lambda o: hidden_char(o) is None).extract_text() or "")
    for text in _invisible_render_mode_text(pdf):
        hidden.append(HiddenSpan("pdf-invisible-render-mode", text, where))
    inner = text_xray("\n".join(visible_pages), where)
    return XRay(inner.visible_text, hidden + inner.hidden)
