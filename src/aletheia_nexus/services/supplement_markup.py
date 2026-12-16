"""Publisher-independent, bounded supplementary link semantics; no script execution."""

from __future__ import annotations

import json
import re
from html.parser import HTMLParser

from aletheia_nexus.acquire.fulltext.resolution.parser import HtmlLink
from aletheia_nexus.core.identifiers.doi import extract_dois

LIMIT = 256
MAX_LINKS = 4096
_VOID = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}
_HIDDEN_CONTAINERS = {"script", "style", "template", "nav", "footer"}
_SECTION_CONTAINERS = {"section", "div", "aside", "li", "article"}
_INLINE_TAGS = {
    "a",
    "b",
    "big",
    "button",
    "code",
    "em",
    "font",
    "i",
    "label",
    "p",
    "small",
    "span",
    "strong",
    "sub",
    "sup",
    "u",
}
_BOUNDARY = re.compile(
    r"^(?:references|bibliography|acknowledg?ments?|author information|article information|permissions|参考文献)\b",
    re.I,
)


class SupplementMarkup(HTMLParser):
    """Keep semantic containers and headings scoped to actual link occurrences."""

    def __init__(self, role):
        super().__init__(convert_charrefs=True)
        self.role = role
        self.stack, self.headings, self.links = [], {}, []
        self.heading, self.heading_text, self.heading_depth = None, [], 0
        self.active = []
        self.truncated = False

    def _finalize_heading(self):
        if self.heading is None:
            return
        label = " ".join(self.heading_text).strip()
        self.headings = {
            level: role for level, role in self.headings.items() if level < self.heading
        }
        self.headings[self.heading] = (
            False if _BOUNDARY.match(label) else self.role(label)
        )
        self.heading, self.heading_text, self.heading_depth = None, [], 0

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        hidden = tag in _HIDDEN_CONTAINERS or any(node[2] for node in self.stack)
        semantic = " ".join(
            values.get(key) or "" for key in ("id", "class", "aria-label", "data-title")
        )
        role = self.role(semantic) if tag in _SECTION_CONTAINERS else None
        if tag not in _VOID:
            self.stack.append((tag, role, hidden))
        if hidden:
            return
        if re.fullmatch(r"h[1-6]", tag):
            if self.heading is not None:
                self._finalize_heading()
            self.heading = int(tag[1])
            self.heading_text = []
            self.heading_depth = len(self.stack)
        href = values.get("href") if tag in {"a", "link"} else None
        if tag in {"a", "button"} and (
            not href or href.startswith(("#", "javascript:"))
        ):
            href = next(
                (
                    values.get(key)
                    for key in (
                        "data-download-url",
                        "data-download-href",
                        "data-href",
                        "data-url",
                    )
                    if values.get(key)
                ),
                None,
            )
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            return
        if len(self.links) >= MAX_LINKS:
            self.truncated = True
            return
        headings = [
            value for _, value in sorted(self.headings.items()) if value is not None
        ]
        section = headings[-1] if headings else None
        container = next((node[1] for node in reversed(self.stack) if node[1]), None)
        if section is False:
            container = None
        label = " ".join(
            values.get(key) or "" for key in ("title", "aria-label", "download")
        )
        entry = {
            "tag": tag,
            "url": href,
            "text": [],
            "label": label,
            "type": values.get("type"),
            "download": "download" in values,
            "rel": tuple((values.get("rel") or "").lower().split()),
            "role": container or section or None,
        }
        self.links.append(entry)
        if tag in {"a", "button"}:
            self.active.append((len(self.links) - 1, len(self.stack)))

    def handle_data(self, data):
        if any(node[2] for node in self.stack):
            return
        if self.heading is not None:
            self.heading_text.append(data)
        if self.active:
            self.links[self.active[-1][0]]["text"].append(data)

    def handle_endtag(self, tag):
        if self.heading is not None and tag == f"h{self.heading}":
            self._finalize_heading()
        for active_index in range(len(self.active) - 1, -1, -1):
            link_index, _ = self.active[active_index]
            if self.links[link_index]["tag"] == tag:
                del self.active[active_index:]
                break
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] != tag:
                continue
            above = self.stack[index + 1 :]
            if tag not in _HIDDEN_CONTAINERS and any(
                node[0] in _HIDDEN_CONTAINERS for node in above
            ):
                del self.stack[index]
            elif tag in _INLINE_TAGS and any(
                node[0] in _SECTION_CONTAINERS | _HIDDEN_CONTAINERS
                or node[1] is not None
                for node in above
            ):
                del self.stack[index]
            elif (
                tag in _SECTION_CONTAINERS
                and self.stack[index][1] is None
                and any(
                    node[0] in (_SECTION_CONTAINERS - {tag}) | _HIDDEN_CONTAINERS
                    or node[1] is not None
                    for node in above
                )
            ):
                del self.stack[index]
            else:
                del self.stack[index:]
            break
        if self.heading is not None and len(self.stack) < self.heading_depth:
            self._finalize_heading()
        while self.active and self.active[-1][1] > len(self.stack):
            self.active.pop()

    def candidates(self):
        return [
            (
                HtmlLink(
                    tag=e["tag"],
                    url=e["url"],
                    text=" ".join(e["text"]),
                    type_attr=e["type"],
                    title_attr=e["label"],
                    rel=e["rel"],
                    download=e["download"],
                ),
                e["role"],
            )
            for e in self.links
        ]


def structured_articles(parsed):
    """Only top-level/@graph articles; cited works do not establish page identity."""
    articles = []
    for payload in parsed.json_ld[:20]:
        try:
            value = json.loads(payload)
        except (ValueError, TypeError, RecursionError):
            continue
        roots = value if isinstance(value, list) else [value]
        nodes = roots[:100]
        for node in roots[:100]:
            if isinstance(node, dict) and isinstance(node.get("@graph"), list):
                nodes = [*nodes, *node["@graph"][:100]]
        for node in nodes[:200]:
            if not isinstance(node, dict):
                continue
            types = node.get("@type", [])
            types = [types] if isinstance(types, str) else types
            if isinstance(types, list) and set(
                t for t in types if isinstance(t, str)
            ) & {"Article", "ScholarlyArticle", "MedicalScholarlyArticle"}:
                ids = node.get("identifier")
                identifiers = [
                    node.get("@id"),
                    node.get("doi"),
                    *(ids[:20] if isinstance(ids, list) else [ids]),
                ]
                dois = set()
                for identifier in identifiers:
                    if isinstance(identifier, dict):
                        identifier = identifier.get("value")
                    if isinstance(identifier, str):
                        dois.update(extract_dois(identifier))
                if dois:
                    articles.append((node, dois))
    return articles


def structured_links(articles, doi, role):
    candidates = []
    for node, identifiers in articles:
        if identifiers != {doi}:
            continue
        for field in ("associatedMedia", "hasPart", "supplementaryMaterial"):
            media = node.get(field, [])
            for entry in (media if isinstance(media, list) else [media])[:LIMIT]:
                if not isinstance(entry, dict):
                    continue
                label = " ".join(
                    entry.get(key, "")
                    for key in ("name", "description")
                    if isinstance(entry.get(key), str)
                )
                purpose = role(label) or (
                    "SUPPLEMENT" if field == "supplementaryMaterial" else None
                )
                representations = [entry]
                encoding = entry.get("encoding", [])
                representations.extend(
                    (encoding if isinstance(encoding, list) else [encoding])[:LIMIT]
                )
                for representation in representations:
                    if not purpose or not isinstance(representation, dict):
                        continue
                    url = representation.get("contentUrl") or representation.get("url")
                    if not isinstance(url, str):
                        continue
                    candidates.append(
                        (
                            HtmlLink(
                                tag="jsonld",
                                url=url,
                                text=label,
                                type_attr=representation.get("encodingFormat")
                                if isinstance(representation.get("encodingFormat"), str)
                                else None,
                            ),
                            purpose,
                        )
                    )
                    if len(candidates) >= LIMIT:
                        return candidates, True
    return candidates, False


__all__ = [
    "LIMIT",
    "MAX_LINKS",
    "SupplementMarkup",
    "structured_articles",
    "structured_links",
]
