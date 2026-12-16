import re
from dataclasses import dataclass
from html import escape, unescape
from html.parser import HTMLParser

from aletheia_nexus.acquire.access.models import ChallengeKind, ChallengeReport

_WS = re.compile(r"\s+")
_IGNORED_HTML_TAGS = frozenset({"script", "style", "noscript", "template"})
_VOID_NON_RENDERED_TAGS = frozenset({"link", "meta", "base"})
_VOID_HTML_TAGS = frozenset(
    {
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
)
_STRIP_BLOCKS_RE = re.compile(
    r"<!--.*?-->|<(script|style|noscript|template)\b[^>]*>.*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_NON_STYLE_BLOCKS_RE = re.compile(
    r"<!--.*?-->|<(script|noscript|template)\b[^>]*>.*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_STYLE_BLOCK_RE = re.compile(
    r"<style\b([^>]*)>(.*?)</style\s*>",
    re.IGNORECASE | re.DOTALL,
)
_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_EXTERNAL_STYLESHEET_RE = re.compile(
    r"<link\b[^>]*\brel\s*=\s*(?:\"[^\"]*\bstylesheet\b[^\"]*\"|'[^']*\bstylesheet\b[^']*'|stylesheet\b)",
    re.IGNORECASE,
)
_MEDIA_ATTR_RE = re.compile(
    r"""\bmedia\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""",
    re.IGNORECASE,
)
_SIMPLE_ATTR_RE = re.compile(
    r"""^\[([a-zA-Z_:][a-zA-Z0-9_.:-]*)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\]]*)))?\]"""
)
_IDENT_RE = re.compile(r"^[a-zA-Z_*-][a-zA-Z0-9_*-]*")
_CLASS_OR_ID_RE = re.compile(r"^([.#])([a-zA-Z_-][a-zA-Z0-9_-]*)")


@dataclass(frozen=True)
class _SimpleCssSelector:
    tag: str | None
    classes: tuple[str, ...]
    elem_id: str | None
    attrs: tuple[tuple[str, str | None], ...]
    specificity: tuple[int, int, int]

    def matches(
        self,
        tag: str,
        attrs_map: dict[str, str | None],
        classes: set[str],
    ) -> bool:
        if self.tag and self.tag != "*" and self.tag != tag:
            return False
        if self.elem_id and (attrs_map.get("id") or "") != self.elem_id:
            return False
        if self.classes and not all(item in classes for item in self.classes):
            return False
        for attr_name, attr_val in self.attrs:
            if attr_name not in attrs_map:
                return False
            if attr_val is not None and (attrs_map[attr_name] or "") != attr_val:
                return False
        return True


@dataclass(frozen=True)
class _CssStyleRule:
    selector: _SimpleCssSelector
    order: int
    display: str | None = None
    visibility: str | None = None
    opacity: str | None = None


@dataclass(frozen=True)
class _ExtractedChallengeHTML:
    html: str
    has_external_stylesheet: bool
    dom_hit_has_css_selector: bool
    dom_hit_plain: bool


def _is_print_only_media(media_query: str) -> bool:
    parts = [part.strip() for part in media_query.split(",") if part.strip()]
    return bool(parts) and all(
        re.match(r"^(?:only\s+)?print\b", part, re.IGNORECASE) for part in parts
    )


def _split_outside(text: str, sep: str) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    quote: str | None = None
    bracket_depth = 0
    i = 0
    while i < len(text):
        ch = text[i]
        if quote is not None:
            current.append(ch)
            if ch == "\\" and i + 1 < len(text):
                i += 1
                current.append(text[i])
            elif ch == quote:
                quote = None
        else:
            if ch in {"'", '"'}:
                quote = ch
                current.append(ch)
            elif ch == "[":
                bracket_depth += 1
                current.append(ch)
            elif ch == "]" and bracket_depth > 0:
                bracket_depth -= 1
                current.append(ch)
            elif ch == sep and bracket_depth == 0:
                parts.append("".join(current))
                current = []
                i += 1
                continue
            else:
                current.append(ch)
        i += 1
    parts.append("".join(current))
    return parts


def _parse_style_declarations(decls: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for item in _split_outside(decls, ";"):
        if ":" not in item:
            continue
        prop, val = item.split(":", 1)
        prop_name = prop.strip().lower()
        if prop_name not in {"display", "visibility", "opacity"}:
            continue
        cleaned = re.sub(r"\s*!important\s*$", "", val.strip(), flags=re.IGNORECASE)
        if cleaned:
            parsed[prop_name] = cleaned.lower()
    return parsed


def _is_zero_opacity(value: str | None) -> bool:
    if not value:
        return False
    raw = value.strip().lower()
    if raw.endswith("%"):
        raw = raw[:-1].strip()
    try:
        return float(raw) == 0.0
    except ValueError:
        return False


def _parse_simple_selector(selector: str) -> _SimpleCssSelector | None:
    text = selector.strip()
    if (
        not text
        or any(ch in text for ch in (":", ">", "+", "~"))
        or re.search(r"\s", text)
    ):
        return None
    pos = 0
    tag: str | None = None
    classes: list[str] = []
    elem_id: str | None = None
    attrs: list[tuple[str, str | None]] = []

    tag_match = _IDENT_RE.match(text[pos:])
    if tag_match:
        tag = tag_match.group(0).lower()
        pos += tag_match.end()

    while pos < len(text):
        sub = text[pos:]
        cid_match = _CLASS_OR_ID_RE.match(sub)
        if cid_match:
            prefix, ident = cid_match.group(1), cid_match.group(2)
            if prefix == ".":
                classes.append(ident)
            else:
                if elem_id is not None and elem_id != ident:
                    return None
                elem_id = ident
            pos += cid_match.end()
            continue
        attr_match = _SIMPLE_ATTR_RE.match(sub)
        if attr_match:
            attr_name = attr_match.group(1).lower()
            attr_val = (
                attr_match.group(2)
                if attr_match.group(2) is not None
                else attr_match.group(3)
                if attr_match.group(3) is not None
                else attr_match.group(4)
            )
            attrs.append((attr_name, attr_val))
            pos += attr_match.end()
            continue
        return None

    if tag is None and not classes and elem_id is None and not attrs:
        return None
    specificity = (
        1 if elem_id else 0,
        len(classes) + len(attrs),
        1 if (tag and tag != "*") else 0,
    )
    return _SimpleCssSelector(
        tag=tag,
        classes=tuple(classes),
        elem_id=elem_id,
        attrs=tuple(attrs),
        specificity=specificity,
    )


def _iter_css_rules(css_text: str):
    i = 0
    n = len(css_text)
    while i < n:
        while i < n and css_text[i].isspace():
            i += 1
        if i >= n:
            break
        header_start = i
        quote: str | None = None
        while i < n:
            ch = css_text[i]
            if quote is not None:
                if ch == "\\" and i + 1 < n:
                    i += 2
                    continue
                if ch == quote:
                    quote = None
            else:
                if ch in {"'", '"'}:
                    quote = ch
                elif ch in {"{", ";"}:
                    break
            i += 1
        if i >= n:
            break
        if css_text[i] == ";":
            i += 1
            continue
        header = css_text[header_start:i].strip()
        i += 1  # consume '{'
        body_start = i
        depth = 1
        quote = None
        while i < n and depth > 0:
            ch = css_text[i]
            if quote is not None:
                if ch == "\\" and i + 1 < n:
                    i += 2
                    continue
                if ch == quote:
                    quote = None
            else:
                if ch in {"'", '"'}:
                    quote = ch
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        break
            i += 1
        body = css_text[body_start:i]
        if i < n and css_text[i] == "}":
            i += 1
        if header.startswith("@"):
            if header.lower().startswith("@media"):
                query = header[6:].strip()
                if not _is_print_only_media(query):
                    yield from _iter_css_rules(body)
            continue
        yield header, body


def _parse_stylesheet_rules(html: str) -> tuple[_CssStyleRule, ...]:
    cleaned = _NON_STYLE_BLOCKS_RE.sub(" ", html)
    rules: list[_CssStyleRule] = []
    order = 0
    for match in _STYLE_BLOCK_RE.finditer(cleaned):
        attrs_raw, css_raw = match.group(1), match.group(2)
        media_match = _MEDIA_ATTR_RE.search(attrs_raw or "")
        if media_match:
            media_val = (
                media_match.group(1)
                or media_match.group(2)
                or media_match.group(3)
                or ""
            )
            if _is_print_only_media(media_val):
                continue
        css_clean = _CSS_COMMENT_RE.sub("", css_raw)
        for selector_group, decls in _iter_css_rules(css_clean):
            props = _parse_style_declarations(decls)
            if not props:
                continue
            for raw_sel in _split_outside(selector_group, ","):
                parsed_sel = _parse_simple_selector(raw_sel)
                if parsed_sel is None:
                    continue
                rules.append(
                    _CssStyleRule(
                        selector=parsed_sel,
                        order=order,
                        display=props.get("display"),
                        visibility=props.get("visibility"),
                        opacity=props.get("opacity"),
                    )
                )
                order += 1
    return tuple(rules)


class _VisibleChallengeHTMLCollector(HTMLParser):
    """Retain only potentially rendered DOM fragments for challenge matching."""

    def __init__(self, style_rules: tuple[_CssStyleRule, ...] = ()) -> None:
        super().__init__(convert_charrefs=False)
        self.parts: list[str] = []
        self._style_rules = style_rules
        self._stack: list[tuple[str, bool, bool, str, bool, bool]] = []
        self._ignored_depth = 0
        self._hard_hidden_depth = 0
        self._current_visibility = "visible"
        self.has_external_stylesheet = False
        self.dom_hit_has_css_selector = False
        self.dom_hit_plain = False

    def _effective_styles(
        self, tag: str, attrs_map: dict[str, str | None]
    ) -> tuple[bool, str | None, bool]:
        if "hidden" in attrs_map:
            hidden_val = (attrs_map["hidden"] or "").strip().lower()
            if hidden_val != "false":
                return True, None, False
        if (attrs_map.get("aria-hidden") or "").strip().lower() == "true":
            return True, None, False

        css_display: str | None = None
        css_visibility: str | None = None
        css_opacity: str | None = None
        matched_css_rule = False
        if self._style_rules:
            classes = {part for part in (attrs_map.get("class") or "").split() if part}
            matched = [
                rule
                for rule in self._style_rules
                if rule.selector.matches(tag, attrs_map, classes)
            ]
            if matched:
                matched_css_rule = True
                matched.sort(key=lambda r: (r.selector.specificity, r.order))
                for rule in matched:
                    if rule.display is not None:
                        css_display = rule.display
                    if rule.visibility is not None:
                        css_visibility = rule.visibility
                    if rule.opacity is not None:
                        css_opacity = rule.opacity

        inline_props = _parse_style_declarations(attrs_map.get("style") or "")
        eff_display = inline_props.get("display", css_display)
        eff_visibility = inline_props.get("visibility", css_visibility)
        eff_opacity = inline_props.get("opacity", css_opacity)

        hard_hidden = eff_display == "none" or _is_zero_opacity(eff_opacity)
        own_visibility = (
            eff_visibility
            if eff_visibility in {"visible", "hidden", "collapse"}
            else None
        )
        return hard_hidden, own_visibility, matched_css_rule

    def _record_dom_terms(
        self,
        text: str,
        *,
        own_css_selector: bool,
        own_resolved: bool = False,
        explicitly_visible: bool = False,
    ) -> None:
        lowered = text.lower()
        if any(term in lowered for term in _CAPTCHA_DOM_TERMS):
            unresolved_ancestor = any(
                entry[4] and not entry[5] for entry in self._stack
            )
            unresolved_own = own_css_selector and not own_resolved
            if explicitly_visible and not unresolved_ancestor and not unresolved_own:
                self.dom_hit_plain = True
            elif own_css_selector or any(entry[4] for entry in self._stack):
                self.dom_hit_has_css_selector = True
            else:
                self.dom_hit_plain = True

    def _emit_tag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
        *,
        closing: bool = False,
        own_css_selector: bool = False,
        own_resolved: bool = False,
        explicitly_visible: bool = False,
    ) -> None:
        if not attrs:
            rendered = f"<{tag}{'/' if closing else ''}>"
            self.parts.append(rendered)
            return
        rendered_attrs: list[str] = []
        for key, value in attrs:
            if not key:
                continue
            if value is None:
                rendered_attrs.append(key.lower())
            else:
                quote = "'" if '"' in value and "'" not in value else '"'
                escaped = escape(value, quote=False).replace(
                    quote, "&quot;" if quote == '"' else "&#x27;"
                )
                rendered_attrs.append(f"{key.lower()}={quote}{escaped}{quote}")
        suffix = "/>" if closing else ">"
        rendered = f"<{tag} {' '.join(rendered_attrs)}{suffix}"
        self._record_dom_terms(
            rendered,
            own_css_selector=own_css_selector,
            own_resolved=own_resolved,
            explicitly_visible=explicitly_visible,
        )
        self.parts.append(rendered)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lowered = tag.lower()
        attrs_map = {k.lower(): v for k, v in attrs if k}
        if (
            lowered == "link"
            and self._ignored_depth == 0
            and "stylesheet" in (attrs_map.get("rel") or "").lower().split()
        ):
            self.has_external_stylesheet = True
        if lowered in _VOID_NON_RENDERED_TAGS:
            return
        ignored = lowered in _IGNORED_HTML_TAGS
        hard_hidden, own_visibility, matched_css_rule = self._effective_styles(
            lowered, attrs_map
        )
        effective_visibility = (
            own_visibility if own_visibility is not None else self._current_visibility
        )
        own_css_selector = "class" in attrs_map or "id" in attrs_map
        own_resolved = matched_css_rule or own_visibility == "visible"
        explicitly_visible = own_visibility == "visible"
        if lowered in _VOID_HTML_TAGS:
            if (
                self._ignored_depth == 0
                and self._hard_hidden_depth == 0
                and not hard_hidden
                and effective_visibility == "visible"
            ):
                self._emit_tag(
                    lowered,
                    attrs,
                    closing=True,
                    own_css_selector=own_css_selector,
                    own_resolved=own_resolved,
                    explicitly_visible=explicitly_visible,
                )
            return
        self._stack.append(
            (
                lowered,
                ignored,
                hard_hidden,
                self._current_visibility,
                own_css_selector,
                own_resolved,
            )
        )
        if ignored:
            self._ignored_depth += 1
        if hard_hidden:
            self._hard_hidden_depth += 1
        self._current_visibility = effective_visibility
        if (
            self._ignored_depth == 0
            and self._hard_hidden_depth == 0
            and self._current_visibility == "visible"
        ):
            self._emit_tag(
                lowered,
                attrs,
                own_css_selector=own_css_selector,
                own_resolved=own_resolved,
                explicitly_visible=explicitly_visible,
            )

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lowered = tag.lower()
        attrs_map = {k.lower(): v for k, v in attrs if k}
        if (
            lowered == "link"
            and self._ignored_depth == 0
            and "stylesheet" in (attrs_map.get("rel") or "").lower().split()
        ):
            self.has_external_stylesheet = True
        if lowered in _IGNORED_HTML_TAGS or lowered in _VOID_NON_RENDERED_TAGS:
            return
        hard_hidden, own_visibility, matched_css_rule = self._effective_styles(
            lowered, attrs_map
        )
        effective_visibility = (
            own_visibility if own_visibility is not None else self._current_visibility
        )
        own_css_selector = "class" in attrs_map or "id" in attrs_map
        own_resolved = matched_css_rule or own_visibility == "visible"
        explicitly_visible = own_visibility == "visible"
        if (
            self._ignored_depth == 0
            and self._hard_hidden_depth == 0
            and not hard_hidden
            and effective_visibility == "visible"
        ):
            self._emit_tag(
                lowered,
                attrs,
                closing=True,
                own_css_selector=own_css_selector,
                own_resolved=own_resolved,
                explicitly_visible=explicitly_visible,
            )

    def handle_endtag(self, tag: str) -> None:
        lowered = tag.lower()
        for idx in range(len(self._stack) - 1, -1, -1):
            open_tag, _, _, prev_visibility, _, _ = self._stack[idx]
            if open_tag == lowered:
                closing_visible = (
                    self._ignored_depth == 0
                    and self._hard_hidden_depth == 0
                    and self._current_visibility == "visible"
                )
                for _, rem_ignored, rem_hard_hidden, _, _, _ in reversed(
                    self._stack[idx:]
                ):
                    if rem_ignored and self._ignored_depth > 0:
                        self._ignored_depth -= 1
                    if rem_hard_hidden and self._hard_hidden_depth > 0:
                        self._hard_hidden_depth -= 1
                self._current_visibility = prev_visibility
                del self._stack[idx:]
                if closing_visible:
                    self.parts.append(f"</{lowered}>")
                return

    def handle_data(self, data: str) -> None:
        if (
            self._ignored_depth == 0
            and self._hard_hidden_depth == 0
            and self._current_visibility == "visible"
        ):
            self._record_dom_terms(data, own_css_selector=False)
            self.parts.append(data)

    def handle_entityref(self, name: str) -> None:
        if (
            self._ignored_depth == 0
            and self._hard_hidden_depth == 0
            and self._current_visibility == "visible"
        ):
            self.parts.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if (
            self._ignored_depth == 0
            and self._hard_hidden_depth == 0
            and self._current_visibility == "visible"
        ):
            self.parts.append(f"&#{name};")


def _collect_visible_challenge_html(html: str) -> _ExtractedChallengeHTML:
    if not html:
        return _ExtractedChallengeHTML("", False, False, False)
    style_rules = _parse_stylesheet_rules(html)
    collector = _VisibleChallengeHTMLCollector(style_rules=style_rules)
    try:
        collector.feed(html)
        collector.close()
        return _ExtractedChallengeHTML(
            html="".join(collector.parts),
            has_external_stylesheet=collector.has_external_stylesheet,
            dom_hit_has_css_selector=collector.dom_hit_has_css_selector,
            dom_hit_plain=collector.dom_hit_plain,
        )
    except Exception:
        stripped = _STRIP_BLOCKS_RE.sub(" ", html)
        has_ext = bool(_EXTERNAL_STYLESHEET_RE.search(stripped))
        return _ExtractedChallengeHTML(
            html=stripped,
            has_external_stylesheet=has_ext,
            dom_hit_has_css_selector=has_ext,
            dom_hit_plain=not has_ext,
        )


def _extract_visible_challenge_html(html: str) -> str:
    return _collect_visible_challenge_html(html).html


_MAX_TITLE = 4_096
_MAX_URL = 16_384
_MAX_VISIBLE_TEXT = 100_000
_MAX_HTML = 500_000


def _normalize(value: str) -> str:
    value = unescape(value or "").lower()
    return _WS.sub(" ", value).strip()


def _contains_any(text: str, terms: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(term for term in terms if term in text)


_CAPTCHA_VISIBLE_TERMS = (
    "verify you are human",
    "verify that you are human",
    "prove you are human",
    "human verification required",
    "are you a robot",
    "please confirm you are a human",
    "captcha challenge below",
    "请完成人机验证",
    "人机验证",
    "图形验证码",
    "drag the slider to verify",
    "slide to verify",
    "slider verification",
    "请拖动滑块",
    "拖动滑块完成验证",
    "滑块验证",
)
_CAPTCHA_WIDGET_TERMS = (
    'class="g-recaptcha',
    "class='g-recaptcha",
    'class="h-captcha',
    "class='h-captcha",
    'class="cf-turnstile',
    "class='cf-turnstile",
    'class="geetest_',
    "class='geetest_",
)
_CAPTCHA_DOM_TERMS = (
    "recaptcha/api2/anchor",
    "hcaptcha.com/captcha",
    "turnstile/v0/",
    "challenges.cloudflare.com/cdn-cgi/challenge-platform",
    "/turnstile/",
    "geetest_slider_button",
    "geetest_panel",
)
_MFA_TERMS = (
    "enter the verification code",
    "enter your verification code",
    "enter the security code",
    "enter your security code",
    "enter the one-time password",
    "enter your one-time password",
    "enter the one time password",
    "code from your authenticator app",
    "open your authenticator app",
    "multi-factor authentication required",
    "multifactor authentication required",
    "two-factor authentication required",
    "2-factor authentication required",
    "请输入短信验证码",
    "请输入手机验证码",
    "请输入动态验证码",
    "短信验证码",
    "手机验证码",
    "动态验证码",
    "二次验证",
    "approve sign in request",
    "approve the sign-in request",
    "approve the sign in request",
    "check your authenticator app",
    "we sent a notification to your mobile device",
    "批准登录请求",
    "请批准登录请求",
    "请在身份验证器应用中批准",
    "请在 authenticator 中批准",
)
_BOT_TERMS = (
    "checking your browser",
    "checking if the site connection is secure",
    "performing security verification",
    "security check",
    "enable javascript and cookies to continue",
    "please wait while we verify",
    "browser verification",
    "正在进行安全验证",
    "请稍候，我们正在验证",
    "正在验证您的浏览器",
)
_BOT_URL_MARKERS = (
    "__cf_chl_",
    "/cdn-cgi/challenge-platform/",
)
INSTITUTIONAL_ACCESS_OFFER = "Institutional access option on a subscription page"
_SSO_TERMS = (
    "single sign-on",
    "single sign on",
    "institutional sign in",
    "institutional login",
    "sign in through your institution",
    "access through your institution",
    "access through your organization",
    "access through your organisation",
    "choose your institution",
    "select your institution",
    "find your institution",
    "shibboleth",
    "openathens",
    "统一身份认证",
    "机构登录",
    "机构认证",
    "选择机构",
    "选择您的机构",
    "查找您的机构",
    "选择组织",
    "选择您的组织",
    "查找您的组织",
    "组织登录",
    "组织认证",
    "使用中国科技云通行证登录",
    "中国科技云通行证账号登录",
    "carsi",
)
_SSO_CONSENT_TERMS = (
    "attribute release",
    "attribute-release",
    "information to be provided",
    "personal information to be released",
    "confirm attribute",
    "release of information",
    "data release consent",
    "同意并继续",
    "授权访问",
    "确认授权",
    "同意释放",
    "属性释放",
    "即将向以下服务提供",
)
_SSO_CONSENT_ACTIONS = (
    "i agree",
    "accept",
    "同意",
)
_AUTH_TERMS = (
    "sign in to access",
    "log in to access",
    "login to access",
    "sign in to continue",
    "log in to continue",
    "login to continue",
    "authentication required",
    "please sign in",
    "please log in",
    "请登录后访问",
    "请先登录",
    "登录后访问",
    "您正在登录",
)
_ENTITLEMENT_TERMS = (
    "your institution does not have access",
    "your organization does not have access",
    "your institution does not subscribe",
    "your organization does not subscribe",
    "does not subscribe",
    "not subscribed",
    "subscription required to access",
    "institutional access required",
    "purchase this article",
    "purchase pdf",
    "rent or buy",
    "buy this article",
    "sign in or purchase",
    "you do not have access to this pdf",
    "full text is not available",
    "no access to full text",
    "您的机构没有访问权限",
    "您的机构无权访问",
    "当前机构没有访问权限",
    "暂无访问权限",
    "贵校未订购",
    "贵校未购买",
    "所在机构未订阅",
    "您所在机构未订阅",
    "您所在机构未购买",
    "所在机构未购买",
    "无全文访问权限",
    "无权访问",
    "无权下载",
    "需购买",
    "购买本文",
    "购买此文",
    "订阅后查看",
    "订阅后下载",
)
_DENIED_TERMS = (
    "access denied",
    "request blocked",
    "request has been blocked",
    "you have been blocked",
    "403 forbidden",
    "unusual traffic detected",
    "unusual request pattern",
    "拒绝访问",
    "请求已被阻止",
)


def classify_access_challenge(
    *,
    title: str = "",
    url: str = "",
    visible_text: str = "",
    html: str = "",
    dom_visibility_verified: bool = False,
) -> ChallengeReport:
    """Classify strong browser-access signals without publisher-specific rules.

    Visible text drives semantic classification. Raw HTML is used only for strong
    structural CAPTCHA widget markers so harmless script bundles mentioning
    challenge libraries do not turn a normal article page into a false block.
    """

    # Bound normalization work before allocating normalized copies. Challenge
    # surfaces are small; scanning entire article/script payloads adds cost and
    # increases false-positive exposure without improving access classification.
    title_text = _normalize(title[:_MAX_TITLE])
    url_text = _normalize(url[:_MAX_URL])
    visible = _normalize(visible_text[:_MAX_VISIBLE_TEXT])
    extracted_html = _collect_visible_challenge_html(html[:_MAX_HTML])
    html_text = _normalize(extracted_html.html)
    # Challenge language should normally be near the access surface, not buried
    # deep inside a scholarly article. Bound visible text to reduce topical
    # false positives while retaining login/challenge content.
    semantic = " ".join((title_text, url_text, visible[:50_000]))

    visible_hits = _contains_any(semantic, _CAPTCHA_VISIBLE_TERMS)
    widget_hits = _contains_any(html_text, _CAPTCHA_WIDGET_TERMS)
    dom_hits = _contains_any(html_text, _CAPTCHA_DOM_TERMS)
    bot_hits = _contains_any(semantic, _BOT_TERMS)
    captcha_surface = any(
        marker in " ".join((title_text, url_text))
        for marker in (
            "captcha",
            "challenge",
            "security check",
            "security verification",
            "verify you are human",
            "verify that you are human",
            "human verification",
            "人机验证",
            "安全验证",
        )
    )
    proven_dom_hits = (
        dom_hits
        if (
            dom_visibility_verified
            or visible_hits
            or captcha_surface
            or bot_hits
            or not visible
            or (
                not extracted_html.has_external_stylesheet
                and extracted_html.dom_hit_plain
            )
        )
        else ()
    )
    if visible_hits or proven_dom_hits or (widget_hits and captcha_surface):
        evidence = [
            *(f"CAPTCHA visible signal: {term}" for term in visible_hits[:2]),
            *(
                f"CAPTCHA widget signal: {term}"
                for term in widget_hits[:2]
                if captcha_surface
            ),
            *(f"CAPTCHA DOM signal: {term}" for term in proven_dom_hits[:2]),
        ]
        return ChallengeReport(
            kind=ChallengeKind.CAPTCHA,
            evidence=tuple(evidence),
        )

    hits = _contains_any(semantic, _MFA_TERMS)
    if hits:
        return ChallengeReport(
            kind=ChallengeKind.MFA,
            evidence=tuple(f"MFA signal: {term}" for term in hits[:3]),
        )

    hits = bot_hits
    url_hits = _contains_any(url_text, _BOT_URL_MARKERS)
    url_is_challenge_surface = bool(url_hits) and not (
        title_text.endswith(".pdf") or (title_text and len(visible) > 50 and not hits)
    )
    if (
        hits
        or url_is_challenge_surface
        or title_text in {"just a moment", "just a moment..."}
    ):
        evidence = [f"Bot challenge signal: {term}" for term in hits[:3]]
        if url_is_challenge_surface:
            evidence.extend(
                f"Bot challenge URL marker: {term}" for term in url_hits[:2]
            )
        if title_text in {"just a moment", "just a moment..."}:
            evidence.append("Bot challenge title: just a moment")
        return ChallengeReport(
            kind=ChallengeKind.BOT_CHALLENGE,
            evidence=tuple(evidence),
        )

    hits = _contains_any(semantic, _DENIED_TERMS)
    if hits:
        return ChallengeReport(
            kind=ChallengeKind.ACCESS_DENIED,
            evidence=tuple(f"Access-denied signal: {term}" for term in hits[:3]),
        )

    # Prefer an explicit institutional/SSO path over a generic paywall marker.
    # Legitimate subscription pages frequently show both at the same time.
    sso_hits = _contains_any(semantic, _SSO_TERMS)
    consent_hits = _contains_any(semantic, _SSO_CONSENT_TERMS)
    consent_action_hits = _contains_any(semantic, _SSO_CONSENT_ACTIONS)
    entitlement_hits = _contains_any(semantic, _ENTITLEMENT_TERMS)
    login_url = any(
        marker in url_text
        for marker in (
            "/login",
            "/signin",
            "/sign-in",
            "/sso",
            "/shibboleth",
            "/openathens",
            "/oauth",
            "/authorize",
            "/saml",
            "/cas/",
            "/idp/",
            "/consent",
        )
    )
    auth_hits = _contains_any(semantic, _AUTH_TERMS)

    # Institutional terminology also appears in ordinary article chrome and in
    # scholarly content about authentication itself. Require evidence that the
    # text belongs to the current access surface rather than treating one keyword
    # as a challenge.
    sso_title_markers = (
        "institutional sign in",
        "institutional login",
        "choose your institution",
        "select your institution",
        "find your institution",
        "access through your organization",
        "access through your organisation",
        "选择机构",
        "选择您的机构",
        "查找您的机构",
        "选择组织",
        "选择您的组织",
        "查找您的组织",
        "组织登录",
        "组织认证",
        "single sign-on",
        "single sign on",
        "统一身份认证",
        "机构登录",
        "机构认证",
        "中国科技云通行证登录",
        "information to be provided",
        "attribute release",
        "授权访问",
        "属性释放",
        "同意并继续",
    )
    title_is_access_surface = any(
        title_text == marker
        or (title_text.startswith(marker) and len(title_text) <= len(marker) + 24)
        for marker in sso_title_markers
    )
    visible_is_access_surface = any(
        visible == term or (visible.startswith(term) and len(visible) <= len(term) + 80)
        for term in sso_hits
    )
    multiple_sso_signals = len(set(sso_hits)) >= 2

    if sso_hits and (
        login_url
        or entitlement_hits
        or auth_hits
        or consent_hits
        or consent_action_hits
        or title_is_access_surface
        or visible_is_access_surface
        or multiple_sso_signals
    ):
        evidence = [f"SSO signal: {term}" for term in sso_hits[:3]]
        if consent_hits:
            evidence.append(f"SSO consent signal: {consent_hits[0]}")
        if login_url:
            evidence.append("SSO/login-like URL")
        if entitlement_hits:
            evidence.append(
                "Institutional access option appears at an entitlement boundary"
            )
        if title_is_access_surface:
            evidence.append("Page title is an institutional authentication surface")
        # Keep the main-text SSO decision. SI discovery can independently
        # verify a public file link on a DOI-confirmed abstract.
        if (
            entitlement_hits
            and len(sso_hits) == 1
            and sso_hits[0]
            in {
                "access through your institution",
                "access through your organization",
                "access through your organisation",
            }
            and not (login_url or consent_hits or consent_action_hits)
            and not (title_is_access_surface or visible_is_access_surface)
        ):
            evidence.append(INSTITUTIONAL_ACCESS_OFFER)
        return ChallengeReport(
            kind=ChallengeKind.SSO,
            evidence=tuple(evidence),
        )

    if consent_hits and (
        login_url
        or consent_action_hits
        or title_is_access_surface
        or len(visible) < 8_000
    ):
        evidence = [f"SSO consent signal: {term}" for term in consent_hits[:3]]
        if consent_action_hits:
            evidence.append(f"SSO consent action: {consent_action_hits[0]}")
        if login_url:
            evidence.append("SSO/login-like URL")
        return ChallengeReport(
            kind=ChallengeKind.SSO,
            evidence=tuple(evidence),
        )

    if auth_hits or (
        login_url
        and (
            any(
                marker in title_text
                for marker in ("sign in", "log in", "login", "登录", "认证")
            )
            or any(
                marker in semantic
                for marker in (
                    "scegli il metodo di autenticazione",
                    "autenticazione esterna",
                    "autenticazione iris",
                    "choose an authentication method",
                    "select authentication method",
                    "选择认证方式",
                )
            )
        )
    ):
        evidence = [f"Authentication signal: {term}" for term in auth_hits[:3]]
        if login_url:
            evidence.append("Authentication-like URL")
        return ChallengeReport(
            kind=ChallengeKind.AUTHENTICATION,
            evidence=tuple(evidence),
        )

    if entitlement_hits:
        return ChallengeReport(
            kind=ChallengeKind.ENTITLEMENT,
            evidence=tuple(
                f"Entitlement signal: {term}" for term in entitlement_hits[:3]
            ),
        )

    return ChallengeReport(kind=ChallengeKind.NONE)
