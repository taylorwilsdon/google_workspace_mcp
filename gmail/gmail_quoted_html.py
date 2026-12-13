"""Flatten a quoted or forwarded HTML document into a fragment that can be nested."""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from typing import Dict, List, Optional, Sequence, Tuple
from urllib.parse import urljoin, urlsplit

# Input without any of this markup is already a fragment.
_DOCUMENT_MARKUP_RE = re.compile(
    r"<(?:html|head|body|meta|title|style|base|link|script)\b"
    r"|<!doctype|<\?xml|<!--\[if",
    re.IGNORECASE,
)

_COLOR_DECLARATION_RE = re.compile(r"(?:^|;)\s*color\s*:", re.IGNORECASE)
_LEGACY_COLOUR_RE = re.compile(
    r"#?([0-9a-f]{6}|[0-9a-f]{3})|[a-z]{3,20}", re.IGNORECASE
)
_WHITE = frozenset({"#fff", "#ffffff", "white"})
_URL_ATTRIBUTES = frozenset({"href", "src", "background"})

_TAG_NAME_RE = re.compile(r"<[^\s/>]+")
_ATTRIBUTE_RE = re.compile(
    r"""[\s/]*([^\s/>=]+)(?:\s*=\s*("[^"]*"|'[^']*'|[^\s>]*))?"""
)

_Attrs = Sequence[Tuple[str, Optional[str]]]
# (source offset, kind, raw start tag, tag name, attributes)
_Event = Tuple[int, int, str, str, _Attrs]

_KEEP, _DROP, _TAG, _BODY = range(4)


def _scan_attributes(
    raw: str,
) -> Optional[Tuple[int, List[Tuple[str, int, int, Optional[str]]]]]:
    """Locate the attributes of a raw start tag.

    Returns the offset where the attributes end and one ``(name, start, end,
    raw value)`` per attribute, or None when the tag does not scan cleanly.
    """
    name = _TAG_NAME_RE.match(raw)
    if not name:
        return None
    position = name.end()
    attributes = []
    while True:
        match = _ATTRIBUTE_RE.match(raw, position)
        if not match:
            break
        attributes.append(
            (match.group(1).lower(), match.start(1), match.end(), match.group(2))
        )
        position = match.end()
    if raw[position:].strip(" \t\n\r\f/") != ">":
        return None
    return position, attributes


def _style_attribute(raw_value: Optional[str], css: str) -> str:
    """Render a style attribute holding ``css``, then the element's own as written."""
    escaped = html.escape(css)
    own = raw_value or ""
    quote = '"'
    if len(own) > 1 and own[0] in "\"'" and own[-1] == own[0]:
        quote, own = own[0], own[1:-1]
    else:
        own = own.replace('"', "&quot;")
    own = own.strip()
    return f"style={quote}{escaped};{own}{quote}" if own else f'style="{escaped}"'


def _with_style(raw: str, css: str) -> str:
    """Return a raw start tag with ``css`` added to its style attribute."""
    scanned = _scan_attributes(raw)
    if scanned is None:
        return raw
    end, attributes = scanned
    for name, start, stop, value in attributes:
        if name == "style":
            return f"{raw[:start]}{_style_attribute(value, css)}{raw[stop:]}"
    return f"{raw[:end]} {_style_attribute(None, css)}{raw[end:]}"


def _with_absolute_urls(raw: str, base: str) -> str:
    """Return a raw start tag with relative URL attributes resolved against ``base``."""
    scanned = _scan_attributes(raw)
    if scanned is None or not urlsplit(base).scheme:
        return raw
    pieces, position = [], 0
    for name, start, stop, value in scanned[1]:
        if name not in _URL_ATTRIBUTES or not value:
            continue
        quoted = len(value) > 1 and value[0] in "\"'" and value[-1] == value[0]
        url = html.unescape(value[1:-1] if quoted else value).strip()
        absolute = urljoin(base, url)
        if absolute != url:
            pieces.append(f'{raw[position:start]}{name}="{html.escape(absolute)}"')
            position = stop
    return "".join(pieces) + raw[position:]


def _presentational_css(attrs: _Attrs, text_colour_set: bool) -> str:
    """CSS for the ``<body>`` ``bgcolor`` and ``text`` attributes.

    A white background is left out unless the body also fixes its text colour,
    so it does not put a fixed box into a reader's dark mode.
    """
    first: Dict[str, str] = {}
    for name, value in attrs:
        first.setdefault(name, (value or "").strip())
    colours: Dict[str, str] = {}
    for attribute, prop in (("bgcolor", "background-color"), ("text", "color")):
        match = _LEGACY_COLOUR_RE.fullmatch(first.get(attribute, ""))
        if match:
            colours[prop] = f"#{match.group(1)}" if match.group(1) else match.group(0)
    fixed_text = text_colour_set or "color" in colours
    if not fixed_text and colours.get("background-color", "").lower() in _WHITE:
        return ""
    return ";".join(f"{prop}:{colour}" for prop, colour in colours.items())


def _body_wrapper(raw: str, css: str) -> str:
    """Return a ``<div>`` with the body's ``dir``, ``lang`` and style, or ``""``."""
    kept: Dict[str, str] = {}
    scanned = _scan_attributes(raw)
    for name, start, stop, value in scanned[1] if scanned else []:
        if name not in ("dir", "lang", "style") or name in kept:
            continue
        if value and value.strip("\"' \t\n\r\f"):
            kept[name] = raw[start:stop]
            if name == "style" and css:
                kept[name] = _style_attribute(value, css)
    if css and "style" not in kept:
        kept["style"] = _style_attribute(None, css)
    return f"<div {' '.join(kept.values())}>" if kept else ""


class _DocumentFlattener(HTMLParser):
    """Record which parts of a document survive; kept text is copied as written."""

    _HEAD_ONLY_TAGS = frozenset({"meta", "link", "base"})
    _DROPPED_BLOCKS = frozenset({"title", "style", "script"})
    _HEAD_TAGS = _HEAD_ONLY_TAGS | _DROPPED_BLOCKS | {"noscript"}
    _DROPPED_END_TAGS = _HEAD_ONLY_TAGS | _DROPPED_BLOCKS | {"html", "head", "body"}

    def __init__(self, source: str) -> None:
        super().__init__(convert_charrefs=True)
        self._source = source
        self._line_starts = [0]
        self._line_starts.extend(m.end() for m in re.finditer("\n", source))
        self._events: List[_Event] = []
        self._block: Optional[str] = None
        self._in_head = False
        self._base: Optional[str] = None

    def _record(
        self, kind: int, raw: str = "", tag: str = "", attrs: _Attrs = ()
    ) -> None:
        line, column = self.getpos()
        offset = self._line_starts[line - 1] + column
        self._events.append((offset, kind, raw, tag, attrs))

    def _start(self, tag: str, attrs: _Attrs, opens: bool) -> None:
        if self._block:
            self._record(_DROP)
            return
        if self._in_head and tag not in self._HEAD_TAGS:
            self._in_head = False  # any other element ends the head, as in browsers
        if tag in self._DROPPED_BLOCKS:
            if opens:
                self._block = tag
            self._record(_DROP)
            return
        if tag == "head":
            self._in_head = True
        if tag == "base" and self._base is None:
            self._base = next((v for name, v in attrs if name == "href" and v), None)
        if self._in_head or tag == "html" or tag in self._HEAD_ONLY_TAGS:
            self._record(_DROP)
            return
        kind = _BODY if tag == "body" else _TAG
        self._record(kind, self.get_starttag_text() or "", tag, attrs)

    def handle_starttag(self, tag: str, attrs: _Attrs) -> None:
        self._start(tag, attrs, opens=True)

    def handle_startendtag(self, tag: str, attrs: _Attrs) -> None:
        self._start(tag, attrs, opens=False)

    def handle_endtag(self, tag: str) -> None:
        if self._block:
            if tag == self._block:
                self._block = None
            self._record(_DROP)
            return
        if tag == "head":
            self._in_head = False
        dropped = self._in_head or tag in self._DROPPED_END_TAGS
        self._record(_DROP if dropped else _KEEP)

    def handle_data(self, data: str) -> None:
        if self._block:
            self._record(_DROP)
            return
        if self._in_head:
            if not data.strip(" \t\n\r\f"):
                self._record(_DROP)
                return
            self._in_head = False  # text ends the head, as in browsers
        self._record(_KEEP)

    def handle_comment(self, data: str) -> None:
        self._record(_DROP)

    def handle_decl(self, decl: str) -> None:
        self._record(_DROP)

    def handle_pi(self, data: str) -> None:
        self._record(_DROP)

    def unknown_decl(self, data: str) -> None:
        # Markers such as <![if !supportLists]> drop; what they enclose is kept.
        self._record(_KEEP if data[:6].upper() == "CDATA[" else _DROP)

    def _wrapper(self) -> Tuple[str, bool]:
        """Return the div standing in for ``<body>`` and whether it sets a colour."""
        for _offset, kind, raw, _tag, attrs in self._events:
            if kind == _BODY:
                own = next((v or "" for name, v in attrs if name == "style"), "")
                css = _presentational_css(
                    attrs, bool(_COLOR_DECLARATION_RE.search(own))
                )
                wrapper = _body_wrapper(raw, css)
                if wrapper:
                    return wrapper, bool(_COLOR_DECLARATION_RE.search(f"{css};{own}"))
        return "", False

    def fragment(self) -> str:
        """Return the fragment; call once, after feeding the whole document."""
        self.close()
        source, events = self._source, self._events
        wrapper, body_colour = self._wrapper()
        pieces: List[str] = []
        for index, (offset, kind, raw, tag, _attrs) in enumerate(events):
            end = events[index + 1][0] if index + 1 < len(events) else len(source)
            if kind == _KEEP:
                pieces.append(source[offset:end])
            elif kind in (_TAG, _BODY):
                if not source.startswith(raw, offset):
                    raise ValueError("start tag is not where the parser reported it")
                if kind == _TAG:
                    tag_text = (
                        _with_absolute_urls(raw, self._base) if self._base else raw
                    )
                    if tag == "table" and body_colour:
                        # In quirks mode a table takes its colour from <body>.
                        tag_text = _with_style(tag_text, "color:inherit")
                    pieces.append(tag_text)
                pieces.append(source[offset + len(raw) : end])
        fragment = "".join(pieces).strip()
        return f"{wrapper}{fragment}</div>" if wrapper else fragment


def normalize_quoted_html(html_text: str) -> str:
    """Return a quoted message's HTML as a fragment that can be nested in a reply.

    A fragment is returned unchanged. A document loses its doctype, head,
    comments and scripts, its ``<body>`` becomes a ``<div>``, and style
    sheets are dropped; everything else is copied as written.
    """
    if not html_text or not _DOCUMENT_MARKUP_RE.search(html_text):
        return html_text
    try:
        flattener = _DocumentFlattener(html_text)
        flattener.feed(html_text)
        return flattener.fragment()
    except Exception:  # Inbound HTML must never block a reply.
        return html_text
