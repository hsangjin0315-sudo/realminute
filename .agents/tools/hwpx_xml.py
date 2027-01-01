from __future__ import annotations

import io
from xml.etree import ElementTree
from xml.sax.saxutils import escape

XML_NS = "http://www.w3.org/XML/1998/namespace"
DECLARATION = "<?xml version='1.0' encoding='UTF-8' standalone='yes'?>\n"
TEXT_ESCAPES = {"\r": "&#13;"}
ATTRIBUTE_ESCAPES = {'"': "&quot;", "\t": "&#9;", "\n": "&#10;", "\r": "&#13;"}


def serialize_with_source_namespaces(root: ElementTree.Element, source: bytes) -> bytes:
    declared = [ns for _, ns in ElementTree.iterparse(io.BytesIO(source), events=("start-ns",))]
    prefixes = {uri: f"{prefix}:" if prefix else "" for prefix, uri in declared}
    prefixes[XML_NS] = "xml:"
    parts = [DECLARATION]

    def name(tag: str) -> str:
        if not tag.startswith("{"):
            return tag
        uri, local = tag[1:].split("}")
        return prefixes[uri] + local

    def write(element: ElementTree.Element, declarations: str = "") -> None:
        tag = name(element.tag)
        attributes = "".join(f' {name(key)}="{escape(value, ATTRIBUTE_ESCAPES)}"' for key, value in element.items())
        parts.append(f"<{tag}{declarations}{attributes}")
        if element.text is None and not len(element):
            parts.append("/>")
        else:
            parts.append(">" + escape(element.text or "", TEXT_ESCAPES))
            for child in element:
                write(child)
            parts.append(f"</{tag}>")
        parts.append(escape(element.tail or "", TEXT_ESCAPES))

    write(root, "".join(
        f' xmlns{":" + prefix if prefix else ""}="{escape(uri, ATTRIBUTE_ESCAPES)}"' for prefix, uri in declared))
    return "".join(parts).encode("utf-8")
