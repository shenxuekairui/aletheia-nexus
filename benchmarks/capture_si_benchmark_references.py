"""Supplement independent HTTP references with official rendered SI listings.

No AN attachment recognizer is called. Access waiting is shared; enumeration and
reference labels are independent, require an exact DOI, and remain assistant labels.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from freeze_si_modules_benchmark import SUFFIXES, ReferenceLinks, file_reference
from si_benchmark_runtime import BenchmarkContext, existing_edge


def save_reference(path, value):
    """Public reference URLs must retain DOI/file selectors for reproducibility.

    This projection contains no cookies, form values, or browser storage. Runtime
    diagnostics still use the normal redacting writer.
    """
    temporary = path.with_name(path.name + ".pending")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n", "utf-8"
    )
    temporary.replace(path)


def inspect(page, case, *, confirmed_parent=False):
    """Minimal public bibliographic/file projection; no form values or raw HTML stored."""
    html = page.content()
    parsed = ReferenceLinks()
    parsed.feed(html)
    explicit_directory = (
        confirmed_parent
        and urlsplit(str(page.url)).hostname == "www.mdpi.com"
        and urlsplit(str(page.url)).path == "/article/" + case["doi"] + "/s1"
    )
    if parsed.dois != {case["doi"]} and not explicit_directory:
        return [], {"reason": "EXACT_PARENT_DOI_NOT_CONFIRMED"}
    raw = page.evaluate("""() => Array.from(document.querySelectorAll('a[href]')).map(el => ({
      href:el.href, label:((el.innerText||'')+' '+(el.getAttribute('title')||'')+' '+
      (el.getAttribute('aria-label')||'')).trim(),
      context:(el.closest('.c-article-supplementary__item, .supplementary-material, .supplementary, .app-group, .supplement, tr, p')?.innerText||'').slice(0,1500)
    }))""")
    files = []
    for link in raw:
        url = link["href"]
        label = link["label"] + " " + link["context"]
        parts = urlsplit(url)
        if parts.scheme != "https":
            continue
        suffix = Path(unquote(parts.path)).suffix.lower()
        if parse_qs(parts.query).get("file"):
            suffix = Path(parse_qs(parts.query)["file"][0]).suffix.lower()
        explicit = any(
            token in parts.path.lower()
            for token in (
                "/esm/",
                "/suppdata/",
                "/article-supplement/",
                "-mmc",
                "-sup-",
            )
        )
        semantic = any(
            token in label.lower()
            for token in (
                "supplement",
                "supporting information",
                "source data",
                "peer review",
                "reporting summary",
            )
        )
        extensionless_pdf = (
            "/article-supplement/" in parts.path and "/pdf/" in parts.path
        )
        query = parse_qs(parts.query)
        plos_file = (
            (parts.hostname or "").endswith(".plos.org")
            and parts.path.endswith("/article/file")
            and query.get("type") == ["supplementary"]
            and len(query.get("id", [])) == 1
            and re.fullmatch(
                re.escape(case["doi"]) + r"\.s\d+",
                query["id"][0].removeprefix("info:doi/"),
                re.I,
            )
        )
        if (
            (suffix in SUFFIXES | {".tif", ".tiff", ".pptx"} or extensionless_pdf)
            and (explicit or semantic)
        ) or plos_file:
            reference = file_reference(url, label)
            if extensionless_pdf:
                reference["extension"] = ".pdf"
            if plos_file:
                format_hint = re.search(
                    r"\b(PDF|DOCX|XLSX|ZIP|TIF|TIFF|TXT|CSV|TSV)\b", label, re.I
                )
                reference["extension"] = (
                    "." + format_hint[1].lower() if format_hint else ""
                )
            files.append(reference)
    # Section-aware independent HTML enumeration also covers plain download links.
    for link in parsed.links:
        label = link["text"] + " " + link["section"]
        if not any(
            token in label.lower()
            for token in ("supplement", "supporting information", "source data")
        ):
            continue
        from urllib.parse import urljoin

        url = urljoin(str(page.url), link["href"])
        if Path(unquote(urlsplit(url).path)).suffix.lower() in SUFFIXES:
            files.append(file_reference(url, label))
    unique = {f["urls"][0]: f for f in files}
    return list(unique.values()), {
        "page": str(page.url),
        "html_sha256": hashlib.sha256(html.encode()).hexdigest(),
        "parent_doi": case["doi"],
        "enumerated_links": len(raw),
    }


def main():
    from aletheia_nexus.acquire.access.browser_route import _resolve_page_challenge
    from aletheia_nexus.acquire.access.models import ChallengeKind
    from aletheia_nexus.workbench.supplement_interaction import SIInteraction

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--profile", default="human-handoff")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=args.resume)
    saved = args.output / "working-manifest.json"
    manifest = json.loads(
        (saved if args.resume and saved.exists() else args.manifest).read_text("utf-8")
    )
    context = BenchmarkContext(args.output)
    with existing_edge(args.profile) as session:
        browser = session._ensure_started()
        page = browser.new_page()
        try:
            for case in manifest["cases"]:
                if case["reference"]["files"]:
                    continue
                context.case, context.stage = case["id"], "reference_capture"
                context.state("RUNNING", doi=case["doi"])
                page.goto(
                    case["article_url"], wait_until="domcontentloaded", timeout=45000
                )
                page.wait_for_timeout(1500)
                files, evidence = inspect(page, case)
                interaction = SIInteraction(context, case["doi"], 0)
                config = interaction.config(
                    session.config, session, "reference_capture"
                )
                report = None
                if not files:
                    report, _, _ = _resolve_page_challenge(
                        page,
                        config=config,
                        return_host=urlsplit(case["article_url"]).hostname,
                    )
                if report is not None and report.kind != ChallengeKind.NONE:
                    context.wait_interaction(
                        {
                            "source": str(page.url),
                            "challenge": report.kind.value,
                            "message": "请完成当前官方页面验证后继续采集参考清单。",
                        },
                        pump=session.pump_events,
                    )
                page.wait_for_timeout(2000)
                files, evidence = inspect(page, case)
                if not files and case["publisher"] == "MDPI":
                    parent_confirmed = evidence.get("parent_doi") == case["doi"]
                    directory = "https://www.mdpi.com/article/" + case["doi"] + "/s1"
                    downloads = []

                    def handler(download):
                        downloads.append(download)

                    page.on("download", handler)
                    try:
                        try:
                            page.goto(
                                directory, wait_until="domcontentloaded", timeout=45000
                            )
                        except Exception as exc:
                            if "Download is starting" not in str(exc):
                                raise
                        page.wait_for_timeout(1500)
                        if downloads and parent_confirmed:
                            download = downloads[0]
                            filename = download.suggested_filename
                            reference = file_reference(download.url, filename)
                            reference["extension"] = Path(filename).suffix.lower()
                            reference["urls"] = list(
                                dict.fromkeys([download.url, directory])
                            )
                            files = [reference]
                            evidence = {
                                "parent_doi": case["doi"],
                                "official_directory": directory,
                                "download_filename": filename,
                                "count_unit": "delivered_file_not_archive_members",
                            }
                            download.cancel()
                        else:
                            _resolve_page_challenge(
                                page, config=config, return_host="www.mdpi.com"
                            )
                            files, evidence = inspect(
                                page, case, confirmed_parent=parent_confirmed
                            )
                    finally:
                        page.remove_listener("download", handler)
                while not files:
                    action = context.wait_interaction(
                        {
                            "source": str(page.url),
                            "challenge": "REFERENCE_REVIEW",
                            "message": "未形成独立参考文件清单；请在同一窗口打开该文完整 SI 列表后继续。不会将数量记为 0。",
                        },
                        pump=session.pump_events,
                    )
                    if action == "skip":
                        break
                    # Read a user-opened same-DOI tab, without navigating it.
                    for candidate in reversed(browser.pages):
                        files, evidence = inspect(candidate, case)
                        if files:
                            break
                if files:
                    case["reference"] = {
                        "status": "KNOWN_POSITIVE",
                        "scope": "OBSERVED_OFFICIAL_PAGE_LINKS",
                        "files": files,
                        "evidence": [evidence],
                        "errors": [],
                        "complete_article_gold": False,
                        "label_author": "assistant_independent_rendered_listing",
                    }
                save_reference(args.output / "working-manifest.json", manifest)
                save_reference(args.output / (case["id"] + ".json"), case)
            context.state("REFERENCE_CAPTURE_FINISHED")
        finally:
            # Do not close an unresolved human handoff on interruption.
            if context.wait_started is None and not page.is_closed():
                page.close()
    save_reference(args.output / "manifest.json", manifest)


if __name__ == "__main__":
    main()
