"""Independent official-source reference capture, never calling AN discovery."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

import httpx

PORTALS = {
    "ACS": "acs.figshare.com",
    "AIP": "aip.figshare.com",
    "Royal_Society": "rs.figshare.com",
    "Taylor_Francis": "tandf.figshare.com",
}
SUFFIXES = {
    ".pdf",
    ".docx",
    ".doc",
    ".xlsx",
    ".xls",
    ".csv",
    ".tsv",
    ".zip",
    ".mp4",
    ".mov",
    ".png",
    ".jpg",
    ".txt",
    ".cif",
}
SEMANTIC = re.compile(
    r"supplement|supporting\s+(?:information|material)|source\s+data", re.I
)


def write(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


def role(label):
    text = label.lower()
    return (
        "PEER_REVIEW"
        if "peer review" in text
        else "SOURCE_DATA"
        if "source data" in text
        else "REPORTING_SUMMARY"
        if "reporting summary" in text
        else "SUPPLEMENT"
    )


class ReferenceLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.dois, self.links, self.current, self.heading, self.section = (
            set(),
            [],
            None,
            None,
            "",
        )

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta" and (attrs.get("name") or "").lower() in {
            "citation_doi",
            "dc.identifier",
            "dc.identifier.doi",
            "prism.doi",
            "doi",
        }:
            value = (
                attrs.get("content", "")
                .strip()
                .lower()
                .removeprefix("https://doi.org/")
                .removeprefix("doi:")
            )
            if value.startswith("10."):
                self.dois.add(value)
        if re.fullmatch("h[1-6]", tag):
            self.heading = []
        if tag == "a" and attrs.get("href"):
            self.current = {
                "href": attrs["href"],
                "text": [attrs.get("title", ""), attrs.get("aria-label", "")],
                "section": self.section,
            }

    def handle_data(self, value):
        if self.heading is not None:
            self.heading.append(value)
        if self.current is not None:
            self.current["text"].append(value)

    def handle_endtag(self, tag):
        if re.fullmatch("h[1-6]", tag) and self.heading is not None:
            text = " ".join(self.heading).strip()
            self.section = (
                text if SEMANTIC.search(text) or "peer review" in text.lower() else ""
            )
            self.heading = None
        if tag == "a" and self.current is not None:
            self.current["text"] = " ".join(self.current["text"]).strip()
            self.links.append(self.current)
            self.current = None


def read(url, *, search=None):
    with httpx.Client(follow_redirects=False, timeout=15) as client:
        with client.stream(
            "POST" if search else "GET",
            url,
            json=search,
            headers={"User-Agent": "AN-SI-Benchmark-Reference/1"},
        ) as response:
            response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_bytes():
                data.extend(chunk)
                if len(data) > 5 * 1024**2:
                    raise ValueError("reference_body_limit")
    body = bytes(data)
    return body, hashlib.sha256(body).hexdigest()


def file_reference(url, label, *, size=None, md5=None, attachment=None):
    return {
        "id": "ref_" + hashlib.sha256(url.encode()).hexdigest()[:20],
        "urls": [url],
        "label": label[:1000],
        "role": role(label),
        "size_bytes": size,
        "md5": md5,
        "attachment": attachment,
    }


def collect(case):
    files, evidence, errors = [], [], []
    try:
        if case["publisher"] in PORTALS:
            api = "https://api.figshare.com/v2/articles"
            body, hashed = read(
                api + "/search",
                search={"resource_doi": case["doi"], "page": 1, "page_size": 11},
            )
            records = json.loads(body)
            assert isinstance(records, list) and len(records) <= 10
            evidence.append(
                {
                    "url": api + "/search",
                    "sha256": hashed,
                    "record_ids": [r["id"] for r in records],
                }
            )
            for entry in records:
                identifier = entry["id"]
                assert type(identifier) is int and identifier > 0
                body, hashed = read(api + f"/{identifier}")
                record = json.loads(body)
                assert record["resource_doi"].lower() == case["doi"]
                assert (
                    urlsplit(record["url_public_html"]).hostname
                    == PORTALS[case["publisher"]]
                )
                assert (
                    record["is_public"] is True
                    and record["is_confidential"] is False
                    and record["is_embargoed"] is False
                )
                evidence.append(
                    {
                        "url": api + f"/{identifier}",
                        "sha256": hashed,
                        "version": record.get("version"),
                        "declared_file_count": len(record["files"]),
                        "parent_doi": record["resource_doi"],
                    }
                )
                for item in record["files"]:
                    name, url = item["name"], item["download_url"]
                    assert (
                        urlsplit(url).scheme == "https"
                        and urlsplit(url).hostname == "ndownloader.figshare.com"
                    )
                    assert urlsplit(url).path == f"/files/{item['id']}"
                    metadata = {
                        "record_id": identifier,
                        "version": record.get("version"),
                        "file_id": item["id"],
                        "filename": name,
                        "computed_md5": item["computed_md5"],
                        "size_bytes": item["size"],
                        "resource_doi": case["doi"],
                        "supplement_doi": record["doi"],
                        "metadata_url": api + f"/{identifier}",
                        "metadata_sha256": hashed,
                        "publisher": case["publisher"],
                    }
                    basis = (
                        "official_ACS_Figshare_parent_DOI_title_and_file_manifest"
                        if case["publisher"] == "ACS"
                        else "official_publisher_Figshare_parent_DOI_title_and_file_manifest"
                    )
                    attachment = {
                        "url": url,
                        "page": record["url_public_html"],
                        "label": name,
                        "role": role(name + " " + record.get("title", "")),
                        "extension": Path(name).suffix.lower(),
                        "expected_size": item["size"],
                        "expected_md5": item["computed_md5"],
                        "association_basis": basis,
                        "evidence": metadata,
                    }
                    reference = file_reference(
                        url,
                        name,
                        size=item["size"],
                        md5=item["computed_md5"],
                        attachment=attachment,
                    )
                    reference["role"] = attachment["role"]
                    files.append(reference)
            scope = "OFFICIAL_RECORD_VERSIONS"
        else:
            pending, visited = [case["article_url"]], set()
            while pending and len(visited) < 3:
                url = pending.pop(0)
                if url in visited:
                    continue
                visited.add(url)
                body, hashed = read(url)
                parser = ReferenceLinks()
                parser.feed(body.decode("utf-8", errors="replace"))
                assert parser.dois == {case["doi"]}, "reference_parent_not_confirmed"
                evidence.append(
                    {
                        "url": url,
                        "sha256": hashed,
                        "parent_doi": case["doi"],
                        "observed_links": len(parser.links),
                    }
                )
                for link in parser.links:
                    label = " ".join([link["text"], link["section"]])
                    if (
                        not SEMANTIC.search(label)
                        and "peer review" not in label.lower()
                    ):
                        continue
                    target = urljoin(url, link["href"])
                    if urlsplit(target).scheme != "https":
                        continue
                    parts = urlsplit(target)
                    suffix = Path(unquote(parts.path)).suffix.lower()
                    query = parse_qs(parts.query)
                    if suffix not in SUFFIXES and query.get("file"):
                        suffix = Path(query["file"][0]).suffix.lower()
                    if suffix in SUFFIXES or (
                        "plos.org" in (parts.hostname or "")
                        and query.get("type") == ["supplementary"]
                    ):
                        files.append(file_reference(target, label))
                    elif parts.hostname == urlsplit(
                        case["article_url"]
                    ).hostname and re.search(
                        r"/(?:s1|suppl|supplements?)(?:/|$)", parts.path, re.I
                    ):
                        pending.append(target)
            scope = "OBSERVED_OFFICIAL_PAGE_LINKS"
    except Exception as exc:
        errors.append(
            {
                "error": type(exc).__name__,
                "detail": str(exc)[:200] if isinstance(exc, AssertionError) else None,
            }
        )
        scope = (
            "OFFICIAL_RECORD_VERSIONS"
            if case["publisher"] in PORTALS
            else "OBSERVED_OFFICIAL_PAGE_LINKS"
        )
    unique = {r["urls"][0]: r for r in files}
    return {
        **case,
        "reference": {
            "status": "KNOWN_POSITIVE" if unique else "UNRESOLVED",
            "scope": scope,
            "files": list(unique.values()),
            "evidence": evidence,
            "errors": errors,
            "complete_article_gold": False,
            "label_author": "assistant_independent_reference_capture",
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--selection", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    selection = json.loads(args.selection.read_text("utf-8"))
    assert len(selection["cases"]) == 20
    args.output.mkdir(parents=True, exist_ok=False)
    with ThreadPoolExecutor(max_workers=4) as pool:
        cases = list(pool.map(collect, selection["cases"]))
    manifest = {
        **selection,
        "schema": "aletheia-nexus/si-module-benchmark/v1",
        "cases": cases,
        "frozen_at": datetime.now(timezone.utc).isoformat(),
        "selection_sha256": hashlib.sha256(args.selection.read_bytes()).hexdigest(),
        "git_head_at_freeze": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True
        ).strip(),
    }
    write(args.output / "manifest.json", manifest)
    hashed = hashlib.sha256((args.output / "manifest.json").read_bytes()).hexdigest()
    write(
        args.output / "freeze.json",
        {
            "manifest_sha256": hashed,
            "cases": len(cases),
            "known_positive_references": sum(
                c["reference"]["status"] == "KNOWN_POSITIVE" for c in cases
            ),
            "reference_files": sum(len(c["reference"]["files"]) for c in cases),
        },
    )
    print(
        json.dumps(
            {
                "manifest": str(args.output / "manifest.json"),
                "sha256": hashed,
                "known_positive": sum(bool(c["reference"]["files"]) for c in cases),
            }
        )
    )


if __name__ == "__main__":
    main()
