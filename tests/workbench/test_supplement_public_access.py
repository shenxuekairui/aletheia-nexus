"""Public SI is independent of main-text subscription; real gates still wait."""

import pytest

from aletheia_nexus.acquire.access.models import ChallengeKind
from aletheia_nexus.workbench.supplements import discover_attachments
from aletheia_nexus.workbench.supplements_browser import _public_si_discovery

DOI = "10.1000/public-si"
PAGE = "https://journal.example/article/123"
HTML = f'<meta name="citation_doi" content="{DOI}"><h2>Supporting Information</h2><a href="/files/si.pdf">PDF</a>'


@pytest.mark.parametrize(
    "challenge", [ChallengeKind.AUTHENTICATION, ChallengeKind.ENTITLEMENT]
)
def test_public_binary_links_on_doi_confirmed_abstract_do_not_need_main_subscription(
    challenge,
):
    result = _public_si_discovery(
        HTML + "<p>Access through your institution</p>",
        PAGE,
        doi=DOI,
        title=None,
        visible_text="Access through your institution Supporting Information PDF",
        challenge=challenge,
    )
    assert [item["url"] for item in result["items"]] == [
        "https://journal.example/files/si.pdf"
    ]


@pytest.mark.parametrize(
    "challenge",
    [
        ChallengeKind.CAPTCHA,
        ChallengeKind.BOT_CHALLENGE,
        ChallengeKind.SSO,
        ChallengeKind.MFA,
        ChallengeKind.ACCESS_DENIED,
        ChallengeKind.UNKNOWN,
    ],
)
def test_public_link_markup_does_not_clear_actual_access_or_verification_gates(
    challenge,
):
    assert (
        _public_si_discovery(
            HTML,
            PAGE,
            doi=DOI,
            title=None,
            visible_text="Supporting Information PDF",
            challenge=challenge,
        )
        is None
    )


@pytest.mark.parametrize(
    "body,page",
    [
        (HTML.replace(DOI, "10.1000/other"), PAGE),
        (HTML + '<meta name="citation_doi" content="10.1000/other">', PAGE),
        (HTML + '<input type="password">', PAGE),
        (HTML + "<input TYPE='PASSWORD'>", PAGE),
        (HTML, "https://journal.example/login"),
        (HTML.replace("/files/si.pdf", PAGE + "#supporting"), PAGE),
    ],
)
def test_no_public_si_clearance_for_login_forms_mismatched_or_ambiguous_identity_or_toc(
    body, page
):
    assert (
        _public_si_discovery(
            body,
            page,
            doi=DOI,
            title=None,
            visible_text="Supporting Information",
            challenge=ChallengeKind.AUTHENTICATION,
        )
        is None
    )


@pytest.mark.parametrize("fragment", ["#supplementary-information", "#source-data", ""])
def test_absolute_document_navigation_never_becomes_an_attachment(fragment):
    body = HTML + f'<a href="{PAGE}{fragment}">Supplementary information</a>'
    result = discover_attachments(body, PAGE, doi=DOI)
    assert [item["url"] for item in result["items"]] == [
        "https://journal.example/files/si.pdf"
    ]


def test_query_selectors_for_different_real_files_remain_distinct():
    result = discover_attachments(
        f'<meta name="citation_doi" content="{DOI}"><h2>Supporting Information</h2>'
        '<a href="/files/download?id=one">Supplementary dataset</a><a href="/files/download?id=two">Supplementary dataset</a>',
        PAGE,
        doi=DOI,
    )
    assert len(result["items"]) == 2


def test_public_silverchair_abstract_keeps_the_same_parent_article_id_gate():
    doi = "10.1021/fixture.42"
    page = "https://pubs.acs.org/jacs/article-abstract/10/2/30/12345/Public"
    file = "https://pubs.acs.org/jacs/article-supplement/12345/pdf/fixture.42_si_001/"
    html = f'<meta name="citation_doi" content="{doi}"><a href="{file}">PDF</a>'
    assert (
        _public_si_discovery(
            html,
            page,
            doi=doi,
            title=None,
            visible_text="Access through your institution",
            challenge=ChallengeKind.AUTHENTICATION,
        )["items"][0]["url"]
        == file
    )
    assert (
        _public_si_discovery(
            html.replace("article-supplement/12345", "article-supplement/99999"),
            page,
            doi=doi,
            title=None,
            visible_text="Access through your institution",
            challenge=ChallengeKind.AUTHENTICATION,
        )
        is None
    )


@pytest.mark.parametrize("pii", ["S1234567890", "S1234567X26000001"])
def test_exact_parent_mmc_endpoint_is_si_even_without_a_semantic_heading(pii):
    page = "https://www.sciencedirect.com/science/article/pii/" + pii
    file = f"https://ars.els-cdn.com/content/image/1-s2.0-{pii}-mmc1.docx"
    html = f'<meta name="citation_doi" content="{DOI}"><h2>References</h2><a href="{file}">Download Word document</a>'
    assert discover_attachments(html, page, doi=DOI)["items"][0]["role"] == "SUPPLEMENT"
    assert not discover_attachments(
        html.replace("-" + pii + "-", "-S9999999999-"), page, doi=DOI
    )["items"]


def test_si_section_does_not_authorize_sign_in_purchase_or_citation_controls():
    body = (
        HTML
        + '<a href="/ExternalAuthentication/OIDCLogin?returnUrl=x">Sign in or register</a>'
    )
    body += '<a href="/store/add/123/3">Buy This Article</a><a href="/crossref-citedby/123">3</a>'
    result = discover_attachments(body, PAGE, doi=DOI)
    assert [item["url"] for item in result["items"]] == [
        "https://journal.example/files/si.pdf"
    ]


def test_explicit_untyped_si_entry_is_probed_as_resource_instead_of_assuming_file():
    result = discover_attachments(
        f'<meta name="citation_doi" content="{DOI}"><a href="/resources/123">Supporting Information</a>',
        PAGE,
        doi=DOI,
    )
    assert result["items"][0]["kind"] == "page"


def test_rendered_clearance_prevents_licensing_footer_from_blocking_real_si():
    body = (
        HTML
        + "<footer>Licensing: you do not have permission to reuse this content.</footer>"
    )
    assert discover_attachments(body, PAGE, doi=DOI)["status"] == "INTERACTION_REQUIRED"
    result = discover_attachments(
        body,
        PAGE,
        doi=DOI,
        visible_text="Article Supporting Information Licensing: you do not have permission to reuse this content.",
        browser_access_clear=True,
    )
    assert result["status"] == "DISCOVERED"
    assert not discover_attachments(
        body.replace(DOI, "10.1000/other"), PAGE, doi=DOI, browser_access_clear=True
    )["items"]


@pytest.mark.parametrize(
    "mutation,expected",
    [("", True), ("parent", False), ("host", False), ("doi", False)],
)
def test_typed_bundle_requires_exact_parent_and_doi(mutation, expected):
    doi = "10.1000/journal.42"
    page = "https://journal.example/journal/article/12/3/42/12345/Title"
    file = "https://journal.example/journal/article-supplement/12345/zip/journal.42/"
    if mutation == "parent":
        file = file.replace("12345", "99999")
    if mutation == "host":
        file = file.replace("journal.example", "other.example")
    if mutation == "doi":
        file = file.replace("journal.42/", "journal.43/")
    result = discover_attachments(
        f'<meta name="citation_doi" content="{doi}"><a href="{file}">Supplementary information</a>',
        page,
        doi=doi,
    )
    assert bool(result["items"]) is expected
    if expected:
        assert result["items"][0]["extension"] == ".zip"
