import time
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote, urlsplit

from aletheia_nexus.acquire.access.artifact import finalize_access_resource
from aletheia_nexus.acquire.access.browser import (
    BrowserCapabilityUnavailable,
    BrowserSession,
    acquire_with_browser,
    acquire_with_browser_provider,
)
from aletheia_nexus.acquire.access.cnki_provider import CNKIProvider
from aletheia_nexus.acquire.access.cnki_routing import cnki_route_reason
from aletheia_nexus.acquire.access.cnki_runtime import CNKI_RATE_LIMITED
from aletheia_nexus.acquire.access.elsevier import acquire_elsevier_pdf
from aletheia_nexus.acquire.access.manual import resolve_user_operated_access
from aletheia_nexus.acquire.access.models import (
    BrowserAccessAttempt,
    BrowserAccessConfig,
    BrowserAttemptStatus,
    ElsevierAccessConfig,
    ElsevierAccessStatus,
    MaximizedAcquisitionResult,
    MaximizedAcquisitionStatus,
)
from aletheia_nexus.acquire.access.provider_registry import (
    applicable_browser_providers,
)
from aletheia_nexus.acquire.access.publisher_routes import (
    canonical_pdf_route,
)
from aletheia_nexus.acquire.discovery.crossref import discover_crossref_supplement
from aletheia_nexus.acquire.discovery.hosts import refine_host_type
from aletheia_nexus.acquire.discovery.models import (
    CandidateUrlType,
    DiscoveryResult,
    FullTextCandidate,
    HostType,
)
from aletheia_nexus.acquire.discovery.ranking import canonicalize_candidate_url
from aletheia_nexus.acquire.fulltext.exceptions import (
    AcquisitionError,
    AcquisitionNetworkError,
    AcquisitionUnsafeUrlError,
)
from aletheia_nexus.acquire.fulltext.models import AcquisitionResult, AcquisitionStatus
from aletheia_nexus.acquire.fulltext.orchestration.models import (
    FileAttempt,
    FileCandidateOrigin,
    FullTextAcquisitionStatus,
    MultiRouteAcquisitionResult,
    RouteAttempt,
    RouteCandidateOrigin,
)
from aletheia_nexus.acquire.fulltext.orchestration.service import (
    DEFAULT_MAX_FILE_ATTEMPTS,
    DEFAULT_MAX_ROUTE_ATTEMPTS,
    DEFAULT_MAX_ROUTE_DEPTH,
    DEFAULT_MAX_ROUTE_EXPANSIONS_PER_PAGE,
    acquire_full_text,
)
from aletheia_nexus.acquire.fulltext.resolution.models import (
    ResolutionStatus,
    RouteResolutionResult,
)
from aletheia_nexus.acquire.fulltext.resolution.service import resolve_full_text_route
from aletheia_nexus.acquire.fulltext.safety import validate_safe_url
from aletheia_nexus.acquire.fulltext.service import _status_for_error
from aletheia_nexus.acquire.fulltext.storage import output_metadata
from aletheia_nexus.acquire.fulltext.transport import retrieve_to_temp
from aletheia_nexus.core.identifiers.doi import normalize_doi
from aletheia_nexus.core.paper_request import PaperRequest


def _url_key(url: str) -> str:
    try:
        return canonicalize_candidate_url(url)
    except (TypeError, ValueError):
        return url.strip().split("#", 1)[0]


def _resolver_candidate(doi: str) -> FullTextCandidate:
    return FullTextCandidate(
        doi=doi,
        url=f"https://doi.org/{quote(doi, safe='/')}",
        provenance=(),
        url_type=CandidateUrlType.LANDING_PAGE,
        host_type=HostType.RESOLVER,
        source_name="DOI resolver browser fallback",
    )


def _canonical_publisher_pdf_candidate(
    candidate: FullTextCandidate,
) -> FullTextCandidate | None:
    """Derive a documented same-publisher DOI PDF route for supported hosts."""

    route = canonical_pdf_route(candidate.doi, candidate.url)
    if route is None:
        return None
    url, source_name = route
    return replace(
        candidate,
        url=url,
        url_type=CandidateUrlType.PDF,
        host_type=HostType.PUBLISHER,
        source_name=source_name,
    )


def _is_auxiliary_route(candidate: FullTextCandidate) -> bool:
    path = urlsplit(candidate.url).path.casefold()
    return any(marker in path for marker in ("_si_", "/supp", "supplement"))


def _browser_route_score(
    candidate: FullTextCandidate,
    *,
    explicit_access_barrier: bool,
) -> int:
    """Prioritize routes where a real browser can add capability over v0.5."""

    score = 0
    if explicit_access_barrier:
        score += 1000
    if candidate.host_type == HostType.PUBLISHER:
        score += 200
    elif candidate.host_type == HostType.RESOLVER:
        score += 100
    elif candidate.host_type == HostType.REPOSITORY:
        score += 50
    if candidate.url_type == CandidateUrlType.LANDING_PAGE:
        score += 40
    elif candidate.url_type == CandidateUrlType.PDF:
        # An authenticated browser can add the most value to a concrete
        # publisher PDF endpoint that public HTTP retrieval could not access.
        score += 300
    elif candidate.url_type == CandidateUrlType.UNKNOWN:
        score += 20
    if urlsplit(candidate.url).scheme.lower() == "https":
        score += 5
    if candidate.source_name and candidate.source_name.startswith(
        "Publisher canonical"
    ):
        score += 700
    if _is_auxiliary_route(candidate):
        score -= 800
    return score


def browser_recovery_routes(
    base_result: MultiRouteAcquisitionResult,
    *,
    limit: int,
) -> tuple[FullTextCandidate, ...]:
    """Build a bounded browser recovery plan from the complete v0.5 trace."""

    if not isinstance(base_result, MultiRouteAcquisitionResult):
        raise TypeError("base_result must be a MultiRouteAcquisitionResult")
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError("limit must be a positive integer")

    scored: dict[str, tuple[int, int, FullTextCandidate]] = {}
    order = 0

    def add(candidate: FullTextCandidate, *, barrier: bool) -> None:
        nonlocal order
        candidate = replace(
            candidate, host_type=refine_host_type(candidate.url, candidate.host_type)
        )
        key = _url_key(candidate.url)
        score = _browser_route_score(
            candidate,
            explicit_access_barrier=barrier,
        )
        existing = scored.get(key)
        if existing is None or score > existing[0]:
            scored[key] = (score, order, candidate)
        order += 1

    for attempt in base_result.route_attempts:
        add(
            attempt.candidate,
            barrier=attempt.result.status
            in {ResolutionStatus.AUTH_REQUIRED, ResolutionStatus.ACCESS_BLOCKED},
        )
        if attempt.result.page is not None and attempt.result.page.final_url:
            try:
                final = replace(attempt.candidate, url=attempt.result.page.final_url)
            except Exception:
                final = None
            if final is not None:
                add(
                    final,
                    barrier=attempt.result.status
                    in {
                        ResolutionStatus.AUTH_REQUIRED,
                        ResolutionStatus.ACCESS_BLOCKED,
                    },
                )

    for attempt in base_result.file_attempts:
        add(
            attempt.candidate,
            barrier=attempt.result.status
            in {AcquisitionStatus.AUTH_REQUIRED, AcquisitionStatus.ACCESS_BLOCKED},
        )
        if attempt.result.retrieved is not None:
            final_url = attempt.result.retrieved.final_url
            if final_url:
                add(
                    replace(attempt.candidate, url=final_url),
                    barrier=attempt.result.status
                    in {
                        AcquisitionStatus.AUTH_REQUIRED,
                        AcquisitionStatus.ACCESS_BLOCKED,
                    },
                )

    for candidate in base_result.discovery.candidates:
        add(candidate, barrier=False)

    # Concrete PDF evidence must survive route limits before inferred fallback
    # URLs, including files on a CDN whose publisher type is not known yet.
    observed_pdf_urls = {
        key
        for key, (_, _, candidate) in scored.items()
        if candidate.url_type == CandidateUrlType.PDF
        and not _is_auxiliary_route(candidate)
    }

    # Supported publishers expose stable, official PDF paths even when their
    # rendered entitlement page omits the PDF anchor. These are legitimate
    # publisher endpoints, not access-control bypasses; any login, CAPTCHA, or
    # subscription response is still handled by the normal browser workflow.
    source_candidates = list(base_result.discovery.candidates)
    source_candidates.append(_resolver_candidate(base_result.doi))
    source_candidates.extend(
        attempt.candidate for attempt in base_result.route_attempts
    )
    for attempt in base_result.route_attempts:
        if attempt.result.page is None or not attempt.result.page.final_url:
            continue
        try:
            source_candidates.append(
                replace(attempt.candidate, url=attempt.result.page.final_url)
            )
        except (TypeError, ValueError):
            continue
    for candidate in source_candidates:
        canonical_pdf = _canonical_publisher_pdf_candidate(candidate)
        if canonical_pdf is not None and _url_key(canonical_pdf.url) not in scored:
            add(canonical_pdf, barrier=False)

    add(_resolver_candidate(base_result.doi), barrier=False)

    ranked = sorted(
        scored.values(),
        key=lambda item: (
            # Public repository delivery already ran above. Browser recovery
            # should reach publisher institutional access before a repository's
            # unrelated staff/account login, even for an observed file URL.
            item[2].host_type == HostType.REPOSITORY,
            _url_key(item[2].url) not in observed_pdf_urls,
            -item[0],
            item[1],
        ),
    )
    return tuple(item[2] for item in ranked[:limit])


def _should_try_elsevier_api(base_result: MultiRouteAcquisitionResult) -> bool:
    doi = base_result.doi.lower()
    if doi.startswith("10.1016/"):
        return True

    if base_result.metadata is not None:
        publisher = (base_result.metadata.publisher or "").lower()
        if "elsevier" in publisher or "cell press" in publisher:
            return True

    candidates = list(base_result.discovery.candidates)
    candidates.extend(attempt.candidate for attempt in base_result.route_attempts)
    candidates.extend(attempt.candidate for attempt in base_result.file_attempts)
    for candidate in candidates:
        host = (urlsplit(candidate.url).hostname or "").lower()
        if (
            host == "sciencedirect.com"
            or host.endswith(".sciencedirect.com")
            or host == "elsevier.com"
            or host.endswith(".elsevier.com")
        ):
            return True
    return False


def _attempted_urls(base, attempts) -> set[str]:
    """Include observed redirects and nested files when excluding repeat work."""

    urls = set()
    for attempt in base.route_attempts:
        urls.add(attempt.candidate.url)
        if attempt.result.page is not None:
            urls.add(attempt.result.page.final_url)
    for attempt in base.file_attempts:
        urls.add(attempt.candidate.url)
        if attempt.result.retrieved is not None:
            urls.add(attempt.result.retrieved.final_url)
    for attempt in attempts:
        urls.add(attempt.source_candidate.url)
        if attempt.final_url:
            urls.add(attempt.final_url)
        for file in attempt.file_attempts:
            urls.add(file.candidate.url)
            if file.result is not None and file.result.retrieved is not None:
                urls.add(file.result.retrieved.final_url)
    return urls


def _has_human_verification(
    base_result: MultiRouteAcquisitionResult,
    attempts,
    *,
    elsevier_attempt=None,
) -> bool:
    if base_result.status == FullTextAcquisitionStatus.NEEDS_HUMAN_VERIFICATION:
        return True
    if any(
        attempt.result.status == AcquisitionStatus.NEEDS_HUMAN_VERIFICATION
        for attempt in base_result.file_attempts
    ):
        return True
    if any(
        attempt.status == BrowserAttemptStatus.NEEDS_HUMAN_VERIFICATION
        or any(
            file.result is not None
            and file.result.status == AcquisitionStatus.NEEDS_HUMAN_VERIFICATION
            for file in attempt.file_attempts
        )
        for attempt in attempts
    ):
        return True
    if (
        elsevier_attempt is not None
        and elsevier_attempt.result is not None
        and elsevier_attempt.result.status == AcquisitionStatus.NEEDS_HUMAN_VERIFICATION
    ):
        return True
    return False


def _has_ambiguous_403(
    base_result: MultiRouteAcquisitionResult,
    attempts=(),
) -> bool:
    for attempt in attempts:
        if attempt.status != BrowserAttemptStatus.ACCESS_DENIED:
            continue
        if attempt.error == "ACCESS_RESTRICTED_403" or "ACCESS_RESTRICTED_403" in attempt.evidence:
            return True
        if any(file.error == "ACCESS_RESTRICTED_403" for file in attempt.file_attempts):
            return True
    if base_result.status != FullTextAcquisitionStatus.ACCESS_BLOCKED:
        return False
    if "ACCESS_RESTRICTED_403" in (base_result.message or ""):
        return True
    for attempt in base_result.route_attempts:
        if attempt.result.status != ResolutionStatus.ACCESS_BLOCKED:
            continue
        err = (attempt.result.error or "").lower()
        if "403" in err or "access was blocked" in err:
            return True
        if attempt.result.page is not None and attempt.result.page.http_status == 403:
            return True
    for attempt in base_result.file_attempts:
        if attempt.result.status != AcquisitionStatus.ACCESS_BLOCKED:
            continue
        err = (attempt.result.error or "").lower()
        if "403" in err or "access was blocked" in err:
            return True
    return False


def _final_status_from_browser(
    base_result: MultiRouteAcquisitionResult,
    attempts,
    *,
    elsevier_attempt=None,
) -> tuple[MaximizedAcquisitionStatus, str]:
    statuses = {attempt.status for attempt in attempts}

    if BrowserAttemptStatus.AMBIGUOUS in statuses:
        return (
            MaximizedAcquisitionStatus.AMBIGUOUS,
            "Several candidates remain plausible; provide author/publication fields or a CNKI record ID.",
        )
    if _has_human_verification(
        base_result, attempts, elsevier_attempt=elsevier_attempt
    ):
        return (
            MaximizedAcquisitionStatus.NEEDS_HUMAN_VERIFICATION,
            "A PDF was retrieved and queued for human verification; inspect the retained evidence.",
        )
    retained_unverified = any(
        file.result is not None
        and file.result.status == AcquisitionStatus.RETRIEVED_UNVERIFIED
        and file.result.file_path is not None
        for attempt in attempts
        for file in attempt.file_attempts
    )
    challenge_pending = bool(
        statuses.intersection(
            {
                BrowserAttemptStatus.INTERACTION_REQUIRED,
                BrowserAttemptStatus.ENTITLEMENT_REQUIRED,
                BrowserAttemptStatus.ACCESS_DENIED,
            }
        )
    )
    if BrowserAttemptStatus.RETRIEVED_UNVERIFIED in statuses or (
        retained_unverified and not challenge_pending
    ):
        return (
            MaximizedAcquisitionStatus.RETRIEVED_UNVERIFIED,
            "A PDF was retrieved but its requested identity was not verified; inspect the retained evidence.",
        )

    if BrowserAttemptStatus.INTERACTION_REQUIRED in statuses:
        return (
            MaximizedAcquisitionStatus.INTERACTION_REQUIRED,
            "Browser recovery reached an unresolved login, SSO, MFA, CAPTCHA, "
            "or browser challenge that requires user interaction.",
        )
    if BrowserAttemptStatus.ENTITLEMENT_REQUIRED in statuses:
        return (
            MaximizedAcquisitionStatus.ENTITLEMENT_REQUIRED,
            "Browser recovery reached an explicit subscription/entitlement boundary.",
        )
    if BrowserAttemptStatus.ACCESS_DENIED in statuses:
        if _has_ambiguous_403(base_result, attempts):
            return (
                MaximizedAcquisitionStatus.ACCESS_DENIED,
                "ACCESS_RESTRICTED_403: Browser recovery encountered an HTTP 403 "
                "access-denied restriction and no route obtained a verified article.",
            )
        return (
            MaximizedAcquisitionStatus.ACCESS_DENIED,
            "Browser recovery encountered an explicit access-denied boundary "
            "and no route obtained a verified article.",
        )

    if BrowserAttemptStatus.AUTH_REQUIRED in statuses:
        return (
            MaximizedAcquisitionStatus.AUTH_REQUIRED,
            "A repository requires its own account; no publisher or public route "
            "obtained a verified article. Repository login was not requested.",
        )

    if elsevier_attempt is not None:
        if elsevier_attempt.status == ElsevierAccessStatus.AUTH_REQUIRED:
            return (
                MaximizedAcquisitionStatus.AUTH_REQUIRED,
                "The configured Elsevier API credentials were rejected or missing, "
                "and browser recovery did not obtain a verified article.",
            )
        if elsevier_attempt.status == ElsevierAccessStatus.ENTITLEMENT_REQUIRED:
            return (
                MaximizedAcquisitionStatus.ENTITLEMENT_REQUIRED,
                "Elsevier reported an entitlement boundary and browser recovery "
                "did not obtain a verified article.",
            )
        if elsevier_attempt.status == ElsevierAccessStatus.ACCESS_DENIED:
            return (
                MaximizedAcquisitionStatus.ACCESS_DENIED,
                "Elsevier denied API access and browser recovery did not obtain "
                "a verified article.",
            )

    if statuses and statuses <= {BrowserAttemptStatus.UNSAFE_URL}:
        return (
            MaximizedAcquisitionStatus.UNSAFE_URL,
            "All browser recovery routes were rejected by browser URL safety preflight.",
        )

    base_is_not_found = base_result.status == FullTextAcquisitionStatus.NOT_FOUND
    base_has_no_conflict = (
        base_is_not_found
        or base_result.status == FullTextAcquisitionStatus.NO_CANDIDATES
        or (
            base_result.status == FullTextAcquisitionStatus.EXHAUSTED
            and not base_result.route_attempts
            and not base_result.file_attempts
        )
    )
    elsevier_not_blocking = (
        elsevier_attempt is None
        or elsevier_attempt.status == ElsevierAccessStatus.NOT_FOUND
    )
    if elsevier_not_blocking and (
        (
            statuses
            and statuses <= {BrowserAttemptStatus.NOT_FOUND}
            and base_has_no_conflict
        )
        or (not statuses and base_is_not_found)
    ):
        return (
            MaximizedAcquisitionStatus.NOT_FOUND,
            "All checked public and browser routes returned HTTP 404 (not found).",
        )

    if statuses and statuses <= {
        BrowserAttemptStatus.ERROR,
        BrowserAttemptStatus.NAVIGATION_ERROR,
        BrowserAttemptStatus.BROWSER_UNAVAILABLE,
    }:
        return (
            MaximizedAcquisitionStatus.ERROR,
            "All browser recovery routes failed with browser/navigation errors.",
        )

    if (
        base_result.status == FullTextAcquisitionStatus.ACCESS_BLOCKED
        and _has_ambiguous_403(base_result, attempts)
    ):
        return (
            MaximizedAcquisitionStatus.ACCESS_DENIED,
            "ACCESS_RESTRICTED_403: Direct HTTP returned HTTP 403 access "
            "restriction and browser recovery did not resolve access.",
        )

    return (
        MaximizedAcquisitionStatus.EXHAUSTED,
        "Public/direct and browser-backed routes were exhausted without a verified "
        "main-article PDF.",
    )


def acquire_full_text_maximized(
    doi: str | PaperRequest,
    *,
    output_dir: str | Path,
    browser_config: BrowserAccessConfig | None = None,
    browser_session: BrowserSession | None = None,
    elsevier_config: ElsevierAccessConfig | None = None,
    auto_official_api: bool = True,
    public_only: bool = False,
    expected_title: str | None = None,
    local_pdf_path: str | Path | None = None,
    unpaywall_email: str | None = None,
    openalex_api_key: str | None = None,
    metadata_mailto: str | None = None,
    auto_metadata: bool = True,
    max_route_attempts: int | None = DEFAULT_MAX_ROUTE_ATTEMPTS,
    max_file_attempts: int | None = DEFAULT_MAX_FILE_ATTEMPTS,
    max_route_depth: int = DEFAULT_MAX_ROUTE_DEPTH,
    max_route_expansions_per_page: int = DEFAULT_MAX_ROUTE_EXPANSIONS_PER_PAGE,
    discovery_max_attempts: int = 3,
    metadata_max_attempts: int = 2,
    max_attempts_per_route: int = 2,
    max_attempts_per_file: int = 2,
    backoff_base: float = 0.5,
    timeout: float = 30.0,
    keep_unverified: bool = False,
    skip_supplement_hints: bool = True,
    use_doi_resolver_fallback: bool = True,
    source_preference: str = "auto",
    allow_fake_ip: bool = False,
) -> MaximizedAcquisitionResult:
    """Maximize legitimate full-text acquisition across all supported access layers.

    v0.5 remains the first stage because it is cheap, deterministic and hardened.
    Configured official-provider credentials are discovered from the environment by
    default, or may be supplied explicitly. An applicable authenticated API is tried
    next. Only remaining non-VERIFIED outcomes escalate to persistent browser
    recovery.
    No access mechanism may weaken scientific validation.
    """

    if browser_config is not None and not isinstance(
        browser_config, BrowserAccessConfig
    ):
        raise TypeError("browser_config must be a BrowserAccessConfig or None")
    if elsevier_config is not None and not isinstance(
        elsevier_config, ElsevierAccessConfig
    ):
        raise TypeError("elsevier_config must be an ElsevierAccessConfig or None")
    if not isinstance(auto_official_api, bool):
        raise TypeError("auto_official_api must be a boolean")
    if not isinstance(public_only, bool):
        raise TypeError("public_only must be a boolean")
    if not isinstance(allow_fake_ip, bool):
        raise TypeError("allow_fake_ip must be a boolean")
    if browser_session is not None and not isinstance(browser_session, BrowserSession):
        raise TypeError("browser_session must be a BrowserSession or None")
    if browser_session is not None and browser_config is not None:
        raise ValueError("browser_config and browser_session are mutually exclusive")

    if source_preference not in {"auto", "cnki", "exclude_cnki"}:
        raise ValueError("source_preference must be auto, cnki or exclude_cnki")
    if public_only and source_preference == "cnki":
        raise ValueError("public_only cannot enable CNKI browser access")
    request = doi if isinstance(doi, PaperRequest) else None
    normalized_doi = (request.doi or "") if request else normalize_doi(doi)
    if public_only and not normalized_doi:
        raise ValueError("public_only requires a DOI")
    if request and expected_title and request.title and expected_title != request.title:
        raise ValueError("Conflicting expected_title and PaperRequest.title")
    expected_title = expected_title or (request.title if request else None)
    started_at = time.perf_counter()
    config = (
        browser_session.config
        if browser_session is not None
        else browser_config or BrowserAccessConfig()
    )
    if allow_fake_ip and not config.allow_fake_ip and browser_session is None:
        config = replace(config, allow_fake_ip=True)
    effective_allow_fake_ip = allow_fake_ip or bool(config.allow_fake_ip)

    # An explicitly supplied file takes precedence over network acquisition.
    if local_pdf_path is not None:
        return replace(
            resolve_user_operated_access(
                request or normalized_doi,
                output_dir=output_dir,
                expected_title=expected_title,
                local_pdf_path=local_pdf_path,
                max_bytes=config.max_bytes,
                keep_unverified=keep_unverified,
            ),
            elapsed_seconds=time.perf_counter() - started_at,
        )
    if not normalized_doi or source_preference == "cnki":
        direct_request = request or PaperRequest(
            doi=normalized_doi, title=expected_title
        )
        seed_route_attempts: list[RouteAttempt] = []
        seed_file_attempts: list[FileAttempt] = []
        seed_verified: AcquisitionResult | None = None

        if (
            not normalized_doi
            and request is not None
            and request.seed_urls
            and source_preference != "cnki"
        ):
            for raw_url in request.seed_urls:
                try:
                    is_pdf = urlsplit(raw_url).path.lower().endswith(".pdf")
                except ValueError:
                    is_pdf = False
                seed_candidate = FullTextCandidate(
                    doi="",
                    article_id=request.article_id,
                    url=raw_url,
                    provenance=(),
                    url_type=(
                        CandidateUrlType.PDF
                        if is_pdf
                        else CandidateUrlType.LANDING_PAGE
                    ),
                    host_type=HostType.UNKNOWN,
                    source_name="User seed URL",
                    is_best=True,
                )
                try:
                    safe_url = (
                        validate_safe_url(raw_url, allow_fake_ip=True)
                        if effective_allow_fake_ip
                        else validate_safe_url(raw_url)
                    )
                except AcquisitionUnsafeUrlError as exc:
                    seed_route_attempts.append(
                        RouteAttempt(
                            candidate=seed_candidate,
                            origin=RouteCandidateOrigin.DISCOVERY,
                            result=RouteResolutionResult(
                                source_candidate=seed_candidate,
                                status=ResolutionStatus.UNSAFE_URL,
                                error=str(exc),
                                attempts=0,
                            ),
                            evidence=(
                                "Seed URL rejected by SSRF validation before transport",
                            ),
                        )
                    )
                    continue
                except AcquisitionNetworkError as exc:
                    seed_route_attempts.append(
                        RouteAttempt(
                            candidate=seed_candidate,
                            origin=RouteCandidateOrigin.DISCOVERY,
                            result=RouteResolutionResult(
                                source_candidate=seed_candidate,
                                status=ResolutionStatus.NETWORK_ERROR,
                                error=str(exc),
                                attempts=0,
                            ),
                            evidence=(
                                "Seed URL failed network validation before transport",
                            ),
                        )
                    )
                    continue

                safe_is_pdf = urlsplit(safe_url).path.lower().endswith(".pdf")
                seed_candidate = replace(
                    seed_candidate,
                    url=safe_url,
                    url_type=(
                        CandidateUrlType.PDF
                        if safe_is_pdf
                        else CandidateUrlType.LANDING_PAGE
                    ),
                )

                def _fetch_and_finalize(target_candidate: FullTextCandidate) -> AcquisitionResult:
                    try:
                        resource = retrieve_to_temp(
                            target_candidate.url,
                            output_dir=output_dir,
                            max_bytes=config.max_bytes,
                            timeout=timeout,
                            max_redirects=config.max_request_redirects,
                            **(
                                {"allow_fake_ip": True}
                                if effective_allow_fake_ip
                                else {}
                            ),
                        )
                    except AcquisitionError as exc:
                        return AcquisitionResult(
                            candidate=target_candidate,
                            status=_status_for_error(exc),
                            error=str(exc),
                            attempts=1,
                        )
                    return finalize_access_resource(
                        candidate=target_candidate,
                        resource=resource,
                        output_dir=output_dir,
                        expected_title=expected_title,
                        keep_unverified=keep_unverified,
                        transport="seed_url_http",
                        access_details={
                            "source": "seed_url",
                            "requested_url": target_candidate.url,
                        },
                        target_identity=request,
                    )

                if seed_candidate.url_type == CandidateUrlType.PDF:
                    file_result = _fetch_and_finalize(seed_candidate)
                    seed_file_attempts.append(
                        FileAttempt(
                            candidate=seed_candidate,
                            origin=FileCandidateOrigin.DISCOVERY,
                            result=file_result,
                        )
                    )
                    if file_result.status == AcquisitionStatus.VERIFIED:
                        seed_verified = file_result
                        break
                else:
                    resolution = resolve_full_text_route(
                        seed_candidate,
                        expected_title=expected_title,
                        timeout=timeout,
                        max_attempts=max_attempts_per_route,
                        backoff_base=backoff_base,
                        **(
                            {"allow_fake_ip": True}
                            if effective_allow_fake_ip
                            else {}
                        ),
                    )
                    seed_route_attempts.append(
                        RouteAttempt(
                            candidate=seed_candidate,
                            origin=RouteCandidateOrigin.DISCOVERY,
                            result=resolution,
                        )
                    )
                    if resolution.status == ResolutionStatus.RESOLVED:
                        for derived in resolution.candidates:
                            derived_candidate = replace(
                                derived.candidate,
                                doi="",
                                article_id=request.article_id,
                            )
                            try:
                                safe_derived_url = (
                                    validate_safe_url(
                                        derived_candidate.url, allow_fake_ip=True
                                    )
                                    if effective_allow_fake_ip
                                    else validate_safe_url(derived_candidate.url)
                                )
                            except AcquisitionUnsafeUrlError as exc:
                                seed_route_attempts.append(
                                    RouteAttempt(
                                        candidate=derived_candidate,
                                        origin=RouteCandidateOrigin.PAGE_EXPANSION,
                                        result=RouteResolutionResult(
                                            source_candidate=derived_candidate,
                                            status=ResolutionStatus.UNSAFE_URL,
                                            error=str(exc),
                                            attempts=0,
                                        ),
                                        parent_url=seed_candidate.url,
                                    )
                                )
                                continue
                            except AcquisitionNetworkError as exc:
                                seed_route_attempts.append(
                                    RouteAttempt(
                                        candidate=derived_candidate,
                                        origin=RouteCandidateOrigin.PAGE_EXPANSION,
                                        result=RouteResolutionResult(
                                            source_candidate=derived_candidate,
                                            status=ResolutionStatus.NETWORK_ERROR,
                                            error=str(exc),
                                            attempts=0,
                                        ),
                                        parent_url=seed_candidate.url,
                                    )
                                )
                                continue
                            derived_candidate = replace(
                                derived_candidate, url=safe_derived_url
                            )
                            file_result = _fetch_and_finalize(derived_candidate)
                            seed_file_attempts.append(
                                FileAttempt(
                                    candidate=derived_candidate,
                                    origin=FileCandidateOrigin.DERIVED,
                                    result=file_result,
                                    parent_url=seed_candidate.url,
                                    derivation_method=derived.method,
                                    role_hint=derived.role_hint,
                                    evidence=derived.evidence,
                                )
                            )
                            if file_result.status == AcquisitionStatus.VERIFIED:
                                seed_verified = file_result
                                break
                        if seed_verified is not None:
                            break

        seed_human = any(
            fa.result.status == AcquisitionStatus.NEEDS_HUMAN_VERIFICATION
            and fa.result.file_path is not None
            for fa in seed_file_attempts
        )
        base_status = (
            FullTextAcquisitionStatus.VERIFIED
            if seed_verified is not None
            else FullTextAcquisitionStatus.NEEDS_HUMAN_VERIFICATION
            if seed_human
            else FullTextAcquisitionStatus.NO_CANDIDATES
        )
        base = MultiRouteAcquisitionResult(
            doi=normalized_doi,
            status=base_status,
            discovery=DiscoveryResult(doi=normalized_doi, candidates=(), providers=()),
            route_attempts=tuple(seed_route_attempts),
            file_attempts=tuple(seed_file_attempts),
            verified_result=seed_verified,
            expected_title=expected_title,
        )
        if seed_verified is not None:
            return MaximizedAcquisitionResult(
                doi=normalized_doi,
                status=MaximizedAcquisitionStatus.VERIFIED,
                base_result=base,
                verified_result=seed_verified,
                elapsed_seconds=time.perf_counter() - started_at,
                message="Seed URL acquired a verified article.",
            )
        if seed_human:
            return MaximizedAcquisitionResult(
                doi=normalized_doi,
                status=MaximizedAcquisitionStatus.NEEDS_HUMAN_VERIFICATION,
                base_result=base,
                elapsed_seconds=time.perf_counter() - started_at,
                message="Seed URL retrieved a PDF queued for human verification.",
            )
        provider = CNKIProvider(request=direct_request, authors=direct_request.authors)
        applicable = source_preference == "cnki" or provider.is_applicable(
            doi=normalized_doi,
            metadata=None,
            expected_title=expected_title,
            config=config,
        )
        if (
            source_preference == "exclude_cnki"
            or not config.cnki_enabled
            or not applicable
        ):
            if (
                seed_route_attempts
                and not seed_file_attempts
                and all(
                    attempt.result.status == ResolutionStatus.UNSAFE_URL
                    for attempt in seed_route_attempts
                )
            ):
                return MaximizedAcquisitionResult(
                    doi=normalized_doi,
                    status=MaximizedAcquisitionStatus.UNSAFE_URL,
                    base_result=base,
                    elapsed_seconds=time.perf_counter() - started_at,
                    message="All seed URLs were rejected by SSRF validation before transport.",
                )
            return MaximizedAcquisitionResult(
                doi=normalized_doi,
                status=MaximizedAcquisitionStatus.EXHAUSTED,
                base_result=base,
                elapsed_seconds=time.perf_counter() - started_at,
                message='CNKI is disabled/excluded or lacks routing evidence; use source_preference="cnki" only for a known CNKI article with the provider enabled.',
            )
        try:
            if browser_session:
                direct_attempt = browser_session.acquire_provider(
                    provider,
                    doi=normalized_doi,
                    output_dir=output_dir,
                    expected_title=expected_title,
                    metadata_mailto=metadata_mailto,
                )
            else:
                direct_attempt = acquire_with_browser_provider(
                    provider,
                    doi=normalized_doi,
                    output_dir=output_dir,
                    expected_title=expected_title,
                    metadata_mailto=metadata_mailto,
                    config=config,
                )
        except BrowserCapabilityUnavailable as exc:
            return MaximizedAcquisitionResult(
                doi=normalized_doi,
                status=MaximizedAcquisitionStatus.BROWSER_UNAVAILABLE,
                base_result=base,
                message=str(exc),
            )
        verified = (
            direct_attempt.result
            if direct_attempt.status == BrowserAttemptStatus.VERIFIED
            else None
        )
        statuses = {status.value: status for status in MaximizedAcquisitionStatus}
        return MaximizedAcquisitionResult(
            doi=direct_attempt.source_candidate.doi or normalized_doi,
            status=statuses.get(
                direct_attempt.status.value, MaximizedAcquisitionStatus.EXHAUSTED
            ),
            base_result=base,
            browser_attempts=(direct_attempt,),
            verified_result=verified,
            elapsed_seconds=time.perf_counter() - started_at,
        )

    base = acquire_full_text(
        normalized_doi,
        output_dir=output_dir,
        expected_title=expected_title,
        unpaywall_email=unpaywall_email,
        openalex_api_key=openalex_api_key,
        metadata_mailto=metadata_mailto,
        auto_metadata=auto_metadata,
        max_route_attempts=max_route_attempts,
        max_file_attempts=max_file_attempts,
        max_route_depth=max_route_depth,
        max_route_expansions_per_page=max_route_expansions_per_page,
        discovery_max_attempts=discovery_max_attempts,
        metadata_max_attempts=metadata_max_attempts,
        max_attempts_per_route=max_attempts_per_route,
        max_attempts_per_file=max_attempts_per_file,
        backoff_base=backoff_base,
        timeout=timeout,
        keep_unverified=keep_unverified,
        skip_supplement_hints=skip_supplement_hints,
        use_doi_resolver_fallback=use_doi_resolver_fallback,
        seed_urls=request.seed_urls if request is not None else (),
        **({"allow_fake_ip": True} if effective_allow_fake_ip else {}),
    )

    if (
        base.status == FullTextAcquisitionStatus.VERIFIED
        and base.verified_result is not None
    ):
        return MaximizedAcquisitionResult(
            doi=normalized_doi,
            status=MaximizedAcquisitionStatus.VERIFIED,
            base_result=base,
            verified_result=base.verified_result,
            elapsed_seconds=time.perf_counter() - started_at,
            message=(
                "v0.5 acquired and verified the article; authenticated escalation "
                "was unnecessary."
            ),
        )

    if public_only:
        statuses = {status.value: status for status in MaximizedAcquisitionStatus}
        mapped_status = (
            MaximizedAcquisitionStatus.ACCESS_DENIED
            if base.status == FullTextAcquisitionStatus.ACCESS_BLOCKED
            else statuses.get(
                base.status.value, MaximizedAcquisitionStatus.EXHAUSTED
            )
        )
        message = "Public acquisition finished; authenticated APIs and browser recovery were not enabled."
        if mapped_status == MaximizedAcquisitionStatus.NOT_FOUND:
            message = "All checked public routes returned HTTP 404 (not found)."
        elif (
            base.status == FullTextAcquisitionStatus.ACCESS_BLOCKED
            and _has_ambiguous_403(base)
        ):
            message = (
                "ACCESS_RESTRICTED_403: Public acquisition encountered HTTP 403 "
                "access restriction; browser recovery was not enabled."
            )
        return MaximizedAcquisitionResult(
            doi=normalized_doi,
            status=mapped_status,
            base_result=base,
            elapsed_seconds=time.perf_counter() - started_at,
            message=message,
        )

    if elsevier_config is None and auto_official_api:
        elsevier_config = ElsevierAccessConfig.from_env()

    elsevier_attempt = None
    if elsevier_config is not None and _should_try_elsevier_api(base):
        with output_metadata(base.metadata):
            elsevier_attempt = acquire_elsevier_pdf(
                normalized_doi,
                config=elsevier_config,
                output_dir=output_dir,
                expected_title=base.expected_title,
            )
        if (
            elsevier_attempt.status == ElsevierAccessStatus.VERIFIED
            and elsevier_attempt.result is not None
        ):
            return MaximizedAcquisitionResult(
                doi=normalized_doi,
                status=MaximizedAcquisitionStatus.VERIFIED,
                base_result=base,
                elsevier_attempt=elsevier_attempt,
                verified_result=elsevier_attempt.result,
                elapsed_seconds=time.perf_counter() - started_at,
                message="Official Elsevier API acquired a verified main article.",
            )

    # Site-specific browser providers run only after public discovery/direct
    # retrieval and applicable official APIs. CNKI is registered here with a
    # Chinese-title predicate by default, so ordinary foreign literature keeps
    # the existing route plan unless the caller explicitly opts into all titles.
    provider_attempts = []
    source_urls = tuple(candidate.url for candidate in base.discovery.candidates)
    source_urls += tuple(
        attempt.result.page.final_url
        for attempt in base.route_attempts
        if attempt.result.page is not None and attempt.result.page.final_url
    )
    if base.metadata is not None and getattr(base.metadata, "url", None):
        source_urls += (base.metadata.url,)
    providers = applicable_browser_providers(
        doi=normalized_doi,
        metadata=base.metadata,
        expected_title=base.expected_title,
        config=replace(config, cnki_enabled=False)
        if source_preference == "exclude_cnki"
        else config,
        source_urls=source_urls,
        request=request,
    )
    route_reason = cnki_route_reason(
        doi=normalized_doi,
        metadata=base.metadata,
        expected_title=base.expected_title,
        config=config,
        source_urls=source_urls,
        request=request,
    )
    deferred_providers = tuple(
        p
        for p in providers
        if p.name == "cnki" and route_reason == "chinese_title_fallback"
    )

    def run_provider(provider):
        if request and provider.name == "cnki":
            provider = CNKIProvider(request=request, authors=request.authors)
        options = dict(
            doi=normalized_doi,
            output_dir=output_dir,
            metadata=base.metadata,
            expected_title=(expected_title or base.expected_title)
            if provider.name == "cnki"
            else base.expected_title,
            metadata_mailto=metadata_mailto,
        )
        with output_metadata(base.metadata):
            if browser_session is not None:
                attempt = browser_session.acquire_provider(provider, **options)
            else:
                attempt = acquire_with_browser_provider(
                    provider, config=config, **options
                )
        if provider.name == "cnki" and route_reason:
            attempt = replace(
                attempt,
                evidence=(*attempt.evidence, f"CNKI routing decision: {route_reason}"),
            )
        return attempt

    for provider in providers:
        if provider in deferred_providers:
            continue
        try:
            provider_attempt = run_provider(provider)
        except BrowserCapabilityUnavailable as exc:
            return MaximizedAcquisitionResult(
                doi=normalized_doi,
                status=MaximizedAcquisitionStatus.BROWSER_UNAVAILABLE,
                base_result=base,
                browser_attempts=tuple(provider_attempts),
                elsevier_attempt=elsevier_attempt,
                elapsed_seconds=time.perf_counter() - started_at,
                message=str(exc),
            )
        provider_attempts.append(provider_attempt)
        if (
            provider_attempt.result is not None
            and provider_attempt.result.status == AcquisitionStatus.VERIFIED
        ):
            return MaximizedAcquisitionResult(
                doi=normalized_doi,
                status=MaximizedAcquisitionStatus.VERIFIED,
                base_result=base,
                browser_attempts=tuple(provider_attempts),
                elsevier_attempt=elsevier_attempt,
                verified_result=provider_attempt.result,
                elapsed_seconds=time.perf_counter() - started_at,
                message=(
                    f"{provider.name.upper()} browser provider acquired a verified "
                    "main article."
                ),
            )
        if (
            provider_attempt.status
            in {
                BrowserAttemptStatus.INTERACTION_REQUIRED,
                BrowserAttemptStatus.AMBIGUOUS,
                BrowserAttemptStatus.RETRIEVED_UNVERIFIED,
                BrowserAttemptStatus.NEEDS_HUMAN_VERIFICATION,
            }
            or any(
                file.result is not None
                and file.result.status == AcquisitionStatus.NEEDS_HUMAN_VERIFICATION
                for file in provider_attempt.file_attempts
            )
            or provider_attempt.download_started
            or provider_attempt.error == CNKI_RATE_LIMITED
        ):
            # Once a site-specific provider issued a download, do not re-enter
            # that transaction through generic routes or hide its transport
            # failure behind an unrelated later login page.
            status, message = _final_status_from_browser(
                base,
                provider_attempts,
                elsevier_attempt=elsevier_attempt,
            )
            return MaximizedAcquisitionResult(
                doi=normalized_doi,
                status=status,
                base_result=base,
                browser_attempts=tuple(provider_attempts),
                elsevier_attempt=elsevier_attempt,
                elapsed_seconds=time.perf_counter() - started_at,
                message=message,
            )

    routes = browser_recovery_routes(
        base,
        limit=config.max_source_routes,
    )

    try:
        with output_metadata(base.metadata):
            if browser_session is not None:
                recovery = browser_session.acquire(
                    doi=normalized_doi,
                    routes=routes,
                    output_dir=output_dir,
                    expected_title=base.expected_title,
                )
            else:
                recovery = acquire_with_browser(
                    doi=normalized_doi,
                    routes=routes,
                    output_dir=output_dir,
                    expected_title=base.expected_title,
                    config=config,
                )
    except BrowserCapabilityUnavailable as exc:
        return MaximizedAcquisitionResult(
            doi=normalized_doi,
            status=MaximizedAcquisitionStatus.BROWSER_UNAVAILABLE,
            base_result=base,
            browser_attempts=tuple(provider_attempts),
            elsevier_attempt=elsevier_attempt,
            elapsed_seconds=time.perf_counter() - started_at,
            message=str(exc),
        )
    except Exception as exc:
        return MaximizedAcquisitionResult(
            doi=normalized_doi,
            status=MaximizedAcquisitionStatus.ERROR,
            base_result=base,
            browser_attempts=tuple(provider_attempts),
            elsevier_attempt=elsevier_attempt,
            elapsed_seconds=time.perf_counter() - started_at,
            message=(f"Browser recovery failed unexpectedly: {type(exc).__name__}"),
        )

    if recovery.verified_result is not None:
        return MaximizedAcquisitionResult(
            doi=normalized_doi,
            status=MaximizedAcquisitionStatus.VERIFIED,
            base_result=base,
            browser_attempts=(*provider_attempts, *recovery.attempts),
            elsevier_attempt=elsevier_attempt,
            verified_result=recovery.verified_result,
            elapsed_seconds=time.perf_counter() - started_at,
            message="Browser-backed recovery acquired a verified main article.",
        )

    # A user-supplied Chinese title alone is weak routing evidence. Preserve
    # all original publisher routes first, and never abandon a manual gate.
    deferred_attempts = []
    if not any(
        a.status == BrowserAttemptStatus.INTERACTION_REQUIRED or a.download_started
        for a in recovery.attempts
    ):
        for provider in deferred_providers:
            try:
                attempt = run_provider(provider)
            except BrowserCapabilityUnavailable:
                break
            deferred_attempts.append(attempt)
            if (
                attempt.status == BrowserAttemptStatus.VERIFIED
                and attempt.result is not None
            ):
                return MaximizedAcquisitionResult(
                    doi=normalized_doi,
                    status=MaximizedAcquisitionStatus.VERIFIED,
                    base_result=base,
                    browser_attempts=(
                        *provider_attempts,
                        *recovery.attempts,
                        *deferred_attempts,
                    ),
                    elsevier_attempt=elsevier_attempt,
                    verified_result=attempt.result,
                    elapsed_seconds=time.perf_counter() - started_at,
                    message="CNKI title fallback verified the article after existing publisher routes.",
                )
    all_attempts = (*provider_attempts, *recovery.attempts, *deferred_attempts)
    status, message = _final_status_from_browser(
        base,
        all_attempts,
        elsevier_attempt=elsevier_attempt,
    )
    # Supplement only after the existing routes have finished. Successful or
    # pending interactive paths pay no additional network cost and retain their
    # original order. New routes share, rather than reset, the browser budget.
    remaining_routes = config.max_source_routes - len(recovery.attempts)
    pending = (
        _has_human_verification(base, all_attempts, elsevier_attempt=elsevier_attempt)
        or any(
            attempt.download_started
            or attempt.status
            in {
                BrowserAttemptStatus.INTERACTION_REQUIRED,
                BrowserAttemptStatus.AMBIGUOUS,
                BrowserAttemptStatus.RETRIEVED_UNVERIFIED,
                BrowserAttemptStatus.NEEDS_HUMAN_VERIFICATION,
            }
            or any(
                file.result is not None
                and file.result.status
                in {
                    AcquisitionStatus.RETRIEVED_UNVERIFIED,
                    AcquisitionStatus.NEEDS_HUMAN_VERIFICATION,
                }
                for file in attempt.file_attempts
            )
            for attempt in all_attempts
        )
        or any(
            attempt.result.status
            in {
                AcquisitionStatus.RETRIEVED_UNVERIFIED,
                AcquisitionStatus.NEEDS_HUMAN_VERIFICATION,
            }
            for attempt in base.file_attempts
        )
        or (
            elsevier_attempt is not None
            and elsevier_attempt.status == ElsevierAccessStatus.RETRIEVED_UNVERIFIED
        )
    )
    if (
        remaining_routes > 0
        and not pending
        and status
        in {
            MaximizedAcquisitionStatus.EXHAUSTED,
            MaximizedAcquisitionStatus.AUTH_REQUIRED,
            MaximizedAcquisitionStatus.ENTITLEMENT_REQUIRED,
            MaximizedAcquisitionStatus.ACCESS_DENIED,
        }
    ):
        supplement, supplement_metadata = discover_crossref_supplement(
            normalized_doi,
            metadata=base.metadata,
            metadata_error=base.metadata_error,
            allow_lookup=auto_metadata,
            mailto=metadata_mailto,
            excluded_urls=_attempted_urls(base, all_attempts),
            limit=remaining_routes,
        )
        base = replace(
            base,
            discovery=replace(
                base.discovery,
                candidates=(*base.discovery.candidates, *supplement.candidates),
                providers=(*base.discovery.providers, supplement),
            ),
            metadata=base.metadata
            or (supplement_metadata if supplement.candidates else None),
        )
        if supplement.candidates:
            try:
                with output_metadata(base.metadata):
                    options = dict(
                        doi=normalized_doi,
                        routes=supplement.candidates,
                        output_dir=output_dir,
                        expected_title=base.expected_title,
                    )
                    if browser_session is not None:
                        extra = browser_session.acquire(**options)
                    else:
                        extra = acquire_with_browser(config=config, **options)
                all_attempts = (*all_attempts, *extra.attempts)
                if extra.verified_result is not None:
                    return MaximizedAcquisitionResult(
                        doi=normalized_doi,
                        status=MaximizedAcquisitionStatus.VERIFIED,
                        base_result=base,
                        browser_attempts=all_attempts,
                        elsevier_attempt=elsevier_attempt,
                        verified_result=extra.verified_result,
                        elapsed_seconds=time.perf_counter() - started_at,
                        message="Crossref resource fallback acquired a verified article.",
                    )
            except Exception as exc:
                # Keep the original outcome and a trace of a failed optional
                # route, rather than replacing it with a discovery error.
                all_attempts = (
                    *all_attempts,
                    BrowserAccessAttempt(
                        source_candidate=supplement.candidates[0],
                        final_url=None,
                        status=BrowserAttemptStatus.ERROR,
                        error=f"Crossref fallback: {type(exc).__name__}",
                    ),
                )
            status, message = _final_status_from_browser(
                base, all_attempts, elsevier_attempt=elsevier_attempt
            )
    return MaximizedAcquisitionResult(
        doi=normalized_doi,
        status=status,
        base_result=base,
        browser_attempts=all_attempts,
        elsevier_attempt=elsevier_attempt,
        elapsed_seconds=time.perf_counter() - started_at,
        message=message,
    )
