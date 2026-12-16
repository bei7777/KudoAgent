import hashlib
import json
import re
from importlib.metadata import version
from urllib.parse import unquote, urlencode, urljoin, urlsplit

import phonenumbers
from bs4 import BeautifulSoup
from phonenumbers import carrier, geocoder, timezone
from socid_extractor import extract

from kudo_agent.application.config import Settings
from kudo_agent.evidence.store import Store
from kudo_agent.research_core.browser import BrowserFetcher, should_use_browser_fallback
from kudo_agent.research_core.catalog import Catalog
from kudo_agent.research_core.email import EmailCollector
from kudo_agent.research_core.http import HttpExecutor, QueryConnectionError, QueryTargetBlocked
from kudo_agent.research_core.models import (
    Action,
    Artifact,
    Detection,
    Evidence,
    Identifier,
    Relation,
    RequestSpec,
    ResearchRequest,
    SiteProtocolError,
    canonical_url,
    digest,
    timestamp,
)
from kudo_agent.research_core.phone import enrich_phone
from kudo_agent.upstream import maigret, sherlock

DOMESTIC_PHONE_SOCIAL_PLATFORMS: tuple[tuple[str, str, tuple[tuple[str, str, str], ...]], ...] = (
    ("小红书", "xiaohongshu.com", (("Baidu", "https://www.baidu.com/s", "wd"), ("Bing", "https://www.bing.com/search", "q"))),
    ("抖音", "douyin.com", (("Baidu", "https://www.baidu.com/s", "wd"), ("Bing", "https://www.bing.com/search", "q"))),
    ("快手", "kuaishou.com", (("Baidu", "https://www.baidu.com/s", "wd"), ("Bing", "https://www.bing.com/search", "q"))),
    ("微博", "weibo.com", (("Baidu", "https://www.baidu.com/s", "wd"), ("Bing", "https://www.bing.com/search", "q"))),
    ("知乎", "zhihu.com", (("Baidu", "https://www.baidu.com/s", "wd"),)),
    ("哔哩哔哩", "bilibili.com", (("Baidu", "https://www.baidu.com/s", "wd"),)),
    ("豆瓣", "douban.com", (("Baidu", "https://www.baidu.com/s", "wd"),)),
    ("百度贴吧", "tieba.baidu.com", (("Baidu", "https://www.baidu.com/s", "wd"),)),
    ("虎扑", "hupu.com", (("Baidu", "https://www.baidu.com/s", "wd"),)),
    ("酷安", "coolapk.com", (("Baidu", "https://www.baidu.com/s", "wd"),)),
    ("网易 LOFTER", "lofter.com", (("Baidu", "https://www.baidu.com/s", "wd"),)),
    ("简书", "jianshu.com", (("Baidu", "https://www.baidu.com/s", "wd"),)),
    ("掘金", "juejin.cn", (("Baidu", "https://www.baidu.com/s", "wd"),)),
    ("CSDN", "blog.csdn.net", (("Baidu", "https://www.baidu.com/s", "wd"),)),
    ("Gitee", "gitee.com", (("Baidu", "https://www.baidu.com/s", "wd"),)),
)
GLOBAL_PHONE_SOCIAL_PLATFORMS: tuple[tuple[str, str], ...] = (
    ("X / Twitter", "x.com"),
    ("Facebook", "facebook.com"),
    ("Instagram", "instagram.com"),
    ("LinkedIn", "linkedin.com"),
    ("Reddit", "reddit.com"),
    ("GitHub", "github.com"),
)


def phone_metadata(value: str) -> dict:
    number = phonenumbers.parse(value, None)
    region = phonenumbers.region_code_for_number(number)
    formats = {
        "e164": phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164),
        "international": phonenumbers.format_number(
            number, phonenumbers.PhoneNumberFormat.INTERNATIONAL),
        "national": phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.NATIONAL),
    }
    formats["national_digits"] = phonenumbers.normalize_digits_only(formats["national"])
    order = ("national_digits", "national", "e164", "international") if region == "CN" else (
        "e164", "international", "national", "national_digits")
    number_formats = []
    for kind in order:
        if formats[kind] not in {item["value"] for item in number_formats}:
            number_formats.append({"kind": kind, "value": formats[kind]})
    engines = [("Google", "https://www.google.com/search", "q"),
               ("Bing", "https://www.bing.com/search", "q")]
    if region == "CN":
        engines.insert(0, ("Baidu", "https://www.baidu.com/s", "wd"))
    suggestions = []
    for engine, endpoint, parameter in engines:
        for item in number_formats:
            query = f'"{item["value"]}"'
            suggestions.append({
                "engine": engine, "category": "exact_number", "number_format": item["kind"],
                "query": query, "url": endpoint + "?" + urlencode({parameter: query}),
                "state": "not_executed",
            })
    social_suggestions = []
    if region == "CN":
        primary_num = formats["national_digits"]
        # 微信公众文章通过搜狗微信公开检索，其余国内社交平台使用搜索引擎限定域名检索。
        wx_query = f'"{primary_num}"'
        social_suggestions.append({
            "platform": "微信公众文章（搜狗微信）", "domain": "weixin.sogou.com", "engine": "Sogou Weixin",
            "category": "domestic_social_search", "query": wx_query,
            "url": "https://weixin.sogou.com/weixin?" + urlencode({"type": "2", "query": wx_query}),
            "state": "not_executed",
            "note": "仅检索公开微信公众号文章索引，不涉及微信个人账号内部查询",
        })
        for platform, domain, platform_engines in DOMESTIC_PHONE_SOCIAL_PLATFORMS:
            query = f'site:{domain} "{primary_num}"'
            for engine, endpoint, parameter in platform_engines:
                social_suggestions.append({
                    "platform": platform, "domain": domain, "engine": engine,
                    "category": "domestic_social_search", "query": query,
                    "url": endpoint + "?" + urlencode({parameter: query}),
                    "state": "not_executed",
                    "note": "限定公开网页索引域名，不代表已接通平台手机号账户接口",
                })
    else:
        primary_num = formats["e164"]
        for platform, domain in GLOBAL_PHONE_SOCIAL_PLATFORMS:
            query = f'site:{domain} "{primary_num}"'
            social_suggestions.append({
                "platform": platform, "domain": domain, "engine": "Google",
                "category": "social_search", "query": query,
                "url": "https://www.google.com/search?" + urlencode({"q": query}),
                "state": "not_executed",
                "note": "限定公开网页索引域名，不代表已接通平台手机号账户接口",
            })
    return {
        **formats,
        "country_code": number.country_code,
        "country_name": geocoder.country_name_for_number(number, "zh"),
        "possible_number": phonenumbers.is_possible_number(number),
        "possibility_reason": phonenumbers.ValidationResult.to_string(
            phonenumbers.is_possible_number_with_reason(number)),
        "valid_range": phonenumbers.is_valid_number(number),
        "region": region,
        "prefix_description": geocoder.description_for_number(number, "zh"),
        "prefix_carrier": carrier.name_for_number(number, "en"),
        "mobile_number_portability": phonenumbers.is_mobile_number_portable_region(region),
        "time_zones": list(timezone.time_zones_for_number(number)),
        "number_type": phonenumbers.PhoneNumberType.to_string(phonenumbers.number_type(number)),
        "number_formats": number_formats,
        "search_suggestions": suggestions,
        "social_search_suggestions": social_suggestions,
        "limitations": [
            "号码有效性表示长度和号段符合规则，当前启用及可接通状态尚未核实。",
            "地区来自号码分配规则；运营商资料表示号段原始运营商，携号转网可能改变当前运营商。",
            "定向社交搜索建议基于公开网页索引（非平台内部手机号查号接口），打开链接或配置搜索 API 后查看实际结果。",
        ],
    }


def phone_mentions(page_text: str, tel_links: list[dict], identifiers: list[Identifier],
                   source_url: str) -> list[dict]:
    regions = {}
    for identifier in identifiers:
        if identifier.kind != "phone":
            continue
        number = phonenumbers.parse(identifier.value, None)
        region = phonenumbers.region_code_for_number(number)
        regions.setdefault(region, {})[identifier.value] = number
    mentions = []
    for region, targets in regions.items():
        for match in phonenumbers.PhoneNumberMatcher(page_text, region):
            for normalized, number in targets.items():
                if phonenumbers.is_number_match(number, match.number) == phonenumbers.MatchType.EXACT_MATCH:
                    mentions.append({
                        "location": "body", "coordinate_space": "extracted_body",
                        "normalized": normalized, "raw": match.raw_string,
                        "start": match.start, "end": match.end,
                        "context": page_text[max(0, match.start - 48):match.end + 48],
                        "source_url": source_url, "assumed_region": region, "match": "exact",
                    })
    for link in tel_links:
        text = unquote(link["href"])
        parsed = urlsplit(text)
        # RFC 3966 的局部 phone-context 仅表示作用域，无法据此确认全球号码。
        if parsed.scheme != "tel" or not parsed.path.startswith("+"):
            continue
        if not phonenumbers.is_possible_number_string(text, None):
            continue
        uri_number = phonenumbers.parse(text, None)
        if not phonenumbers.is_valid_number(uri_number):
            continue
        for targets in regions.values():
            for normalized, number in targets.items():
                if phonenumbers.is_number_match(number, uri_number) == phonenumbers.MatchType.EXACT_MATCH:
                    mentions.append({
                        **link, "location": "tel", "coordinate_space": "decoded_href",
                        "normalized": normalized, "raw": text, "start": 0, "end": len(text),
                        "context": text, "source_url": source_url, "assumed_region": None, "match": "exact",
                    })
    return mentions


LOGIN_HOST_PREFIXES = ("passport.", "login.", "signin.", "accounts.", "auth.", "sso.")
LOGIN_PATH_MARKERS = (
    "/login", "/signin", "/sign_in", "/accounts/login", "/authwall",
    "/checkpoint", "/captcha", "/verify", "/user/login", "/passport/",
)
VERIFICATION_TITLE_MARKERS = (
    "安全验证", "人机验证", "滑动验证", "验证码", "captcha", "access denied", "verify you are human",
)
JS_SHELL_MARKERS = (
    "javascript is not available", "please enable javascript",
    "enable javascript to run this app", "you need to enable javascript",
)
LOGIN_TITLE_MARKERS = ("登录", "注册", "sign in", "log in", "login")
PROFILE_TITLE_HINTS = ("主页", "空间", "博客", "profile", "的个人主页", "的微博")
SOFT_404_TITLE_MARKERS = (
    "404", "page not found", "not found", "页面不存在", "找不到该页面", "找不到页面",
    "用户不存在", "该用户不存在", "账号已注销", "账号不存在", "account suspended",
)

PLATFORM_URL_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("哔哩哔哩", re.compile(r"^https?://space\.bilibili\.com/(?P<id>\d+)(?:/|$)", re.IGNORECASE)),
    ("抖音", re.compile(r"^https?://(?:www\.)?douyin\.com/user/(?P<id>[^/?#]+)", re.IGNORECASE)),
    ("小红书", re.compile(r"^https?://(?:www\.)?xiaohongshu\.com/user/profile/(?P<id>[^/?#]+)", re.IGNORECASE)),
    ("微博", re.compile(r"^https?://(?:www\.|m\.)?weibo\.com/(?:u/|profile/)?(?P<id>[^/?#]+)", re.IGNORECASE)),
    ("快手", re.compile(r"^https?://(?:www\.)?kuaishou\.com/profile/(?P<id>[^/?#]+)", re.IGNORECASE)),
    ("知乎", re.compile(r"^https?://(?:www\.)?zhihu\.com/people/(?P<id>[^/?#]+)", re.IGNORECASE)),
    ("豆瓣", re.compile(r"^https?://(?:www\.)?douban\.com/people/(?P<id>[^/?#]+)", re.IGNORECASE)),
    ("CSDN", re.compile(r"^https?://blog\.csdn\.net/(?P<id>[^/?#]+)", re.IGNORECASE)),
    ("Gitee", re.compile(r"^https?://(?:www\.)?gitee\.com/(?P<id>[^/?#]+)", re.IGNORECASE)),
    ("掘金", re.compile(r"^https?://juejin\.cn/user/(?P<id>\d+)", re.IGNORECASE)),
    ("V2EX", re.compile(r"^https?://(?:www\.)?v2ex\.com/member/(?P<id>[^/?#]+)", re.IGNORECASE)),
    ("爱发电", re.compile(r"^https?://(?:www\.)?afdian\.com/a/(?P<id>[^/?#]+)", re.IGNORECASE)),
    ("网易 LOFTER", re.compile(r"^https?://(?P<id>[a-z0-9][a-z0-9-]+)\.lofter\.com/?", re.IGNORECASE)),
    ("少数派", re.compile(r"^https?://(?:www\.)?sspai\.com/u/(?P<id>[^/?#]+)", re.IGNORECASE)),
    ("简书", re.compile(r"^https?://(?:www\.)?jianshu\.com/u/(?P<id>[^/?#]+)", re.IGNORECASE)),
    ("虎牙直播", re.compile(r"^https?://(?:www\.)?huya\.com/(?P<id>[^/?#]+)", re.IGNORECASE)),
    ("斗鱼直播", re.compile(r"^https?://(?:www\.)?douyu\.com/(?P<id>[^/?#]+)", re.IGNORECASE)),
    ("酷安", re.compile(r"^https?://(?:www\.)?coolapk\.com/u/(?P<id>\d+)", re.IGNORECASE)),
    ("AcFun", re.compile(r"^https?://(?:www\.)?acfun\.cn/u/(?P<id>\d+)", re.IGNORECASE)),
    ("站酷", re.compile(r"^https?://(?:www\.)?zcool\.com\.cn/u/(?P<id>\d+)", re.IGNORECASE)),
    ("喜马拉雅", re.compile(r"^https?://(?:www\.)?ximalaya\.com/zhubo/(?P<id>\d+)", re.IGNORECASE)),
    ("GitHub", re.compile(r"^https?://(?:www\.)?github\.com/(?P<id>[^/?#]+)", re.IGNORECASE)),
)


def classify_profile_page(requested_url: str, final_url: str, title: str,
                          page_text: str, candidates: list[str]) -> tuple[str, str, str] | None:
    """区分真实公开资料页、登录/验证墙、纯脚本空壳页与软 404 页面。"""
    req_parts = urlsplit(requested_url)
    fin_parts = urlsplit(final_url)
    final_host = (fin_parts.hostname or "").lower()
    req_path = req_parts.path.lower()
    final_path = fin_parts.path.lower()
    if final_host == "passport.weibo.com" or title == "Sina Visitor System":
        return "blocked", "微博主页要求访客会话激活，尚未取得主页内容", "login_wall"
    req_is_login = any(marker in req_path for marker in LOGIN_PATH_MARKERS)
    if not req_is_login and (
        final_host.startswith(LOGIN_HOST_PREFIXES)
        or any(marker in final_path for marker in LOGIN_PATH_MARKERS)
    ):
        return "blocked", f"目标主页跳转至登录或验证页面（{final_host}），尚未取得主页内容", "login_wall"
    lowered_title = title.casefold()
    lowered_text = page_text.casefold()
    if any(marker in lowered_title for marker in VERIFICATION_TITLE_MARKERS):
        return "blocked", f"目标主页要求安全验证（{title or final_host}），尚未取得主页内容", "verification"
    if len(page_text) < 260 and any(marker in lowered_text for marker in JS_SHELL_MARKERS):
        return "blocked", "目标主页依赖前端脚本渲染，当前静态抓取未取得公开正文", "js_shell"
    has_candidate_in_title = any(name.casefold() in lowered_title for name in candidates)
    if (len(page_text) < 400 and not has_candidate_in_title
            and any(marker in lowered_title for marker in LOGIN_TITLE_MARKERS)
            and not any(hint in lowered_title for hint in PROFILE_TITLE_HINTS)):
        return "blocked", f"目标主页返回登录引导页（{title}），尚未取得公开资料", "login_wall"
    if final_host == "space.bilibili.com" and title == "的个人空间-个人主页-哔哩哔哩视频":
        return "not_detected", "哔哩哔哩空间未返回对应用户（该 UID 不存在）", "soft_404"
    if (len(page_text) < 800 and not has_candidate_in_title
            and any(marker in lowered_title for marker in SOFT_404_TITLE_MARKERS)):
        return "not_detected", f"目标页面提示不存在或已注销（{title}）", "soft_404"
    return None


def extract_profile_fields(final_url: str, soup: BeautifulSoup, metadata: dict) -> tuple[dict, set[str]]:
    """提取主流国内/国际平台的结构化主页字段与 JSON-LD 外链。"""
    fields: dict = {}
    extra_links: set[str] = set()
    for platform, pattern in PLATFORM_URL_PATTERNS:
        if matched := pattern.match(final_url):
            fields["platform"] = platform
            fields["platform_id"] = matched.group("id")
            break
    for prop, key in (("og:title", "og_title"), ("og:description", "og_description"),
                      ("og:image", "avatar_url"), ("profile:username", "username")):
        tag = soup.find("meta", attrs={"property": prop}) or soup.find("meta", attrs={"name": prop})
        if tag and (val := (tag.get("content") or "").strip()):
            fields[key] = val[:500]
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = (script.string or script.get_text() or "").strip()
        if not raw:
            continue
        try:
            payload = json.loads(raw)
        except ValueError:
            continue
        nodes = payload if isinstance(payload, list) else [payload]
        for node in nodes:
            if not isinstance(node, dict):
                continue
            target = node.get("mainEntity") if isinstance(node.get("mainEntity"), dict) else node
            kind = target.get("@type")
            kinds = kind if isinstance(kind, list) else [kind]
            if not any(item in {"Person", "ProfilePage", "Organization"} for item in kinds):
                continue
            for src, dst in (("name", "display_name"), ("alternateName", "username"),
                             ("description", "bio"), ("identifier", "ld_identifier")):
                val = target.get(src)
                if isinstance(val, str) and val.strip() and dst not in fields:
                    fields[dst] = val.strip()[:500]
            same_as = target.get("sameAs")
            urls = same_as if isinstance(same_as, list) else ([same_as] if isinstance(same_as, str) else [])
            for link in urls:
                if isinstance(link, str) and link.startswith(("http://", "https://")):
                    try:
                        extra_links.add(canonical_url(link))
                    except ValueError:
                        pass
    if "display_name" not in fields and fields.get("og_title"):
        fields["display_name"] = fields["og_title"]
    elif "display_name" not in fields and metadata.get("title"):
        fields["display_name"] = metadata["title"][:200]
    if "bio" not in fields and (fields.get("og_description") or metadata.get("description")):
        fields["bio"] = (fields.get("og_description") or metadata["description"])[:500]
    return fields, extra_links


class Collectors:
    def __init__(self, catalog: Catalog, store: Store, run_id: str, http: HttpExecutor,
                 settings: Settings | None = None, browser: BrowserFetcher | None = None):
        self.catalog, self.store, self.run_id, self.http = catalog, store, run_id, http
        self.settings = settings
        self.browser = browser

    async def collect(self, action: Action) -> list[Evidence]:
        handlers = {"username": self.username, "profile": self.profile, "email": self.email,
                    "phone": self.phone, "ip": self.ip}
        if action.capability not in handlers:
            raise ValueError("该动作不属于网络采集能力")
        normalized = Identifier(kind=action.capability, value=action.value)
        if normalized.value != action.value:
            raise ValueError("采集动作必须使用已经标准化的输入")
        return [await handlers[action.capability](action)]

    def item(self, action: Action, kind: str, state: str, summary: str,
             source: str, artifacts: list[Artifact], **values) -> Evidence:
        return Evidence(
            evidence_id=digest([action.key, kind]), action_id=action.key, kind=kind,
            subject=action.value, source_url=source, state=state, summary=summary,
            observed_at=max((a.observed_at for a in artifacts), default=timestamp()),
            artifact_ids=list(dict.fromkeys(a.artifact_id for a in artifacts)), **values,
        )

    def local_artifact(self, action: Action, source: str, data: dict) -> Artifact:
        key = digest([action.key, source])
        existing = self.store.artifact(self.run_id, key)
        if existing:
            return existing
        body = json.dumps(data, ensure_ascii=False, sort_keys=True).encode()
        artifact = Artifact(
            artifact_id=key, request_key=key, method="LOCAL", url=source, final_url=source,
            status_code=0, headers={"content-type": "application/json"}, observed_at=timestamp(),
            sha256=hashlib.sha256(body).hexdigest(), body_path=f"artifacts/{key}.json", encoding="utf-8",
        )
        self.store.save_artifact(self.run_id, artifact, body)
        return artifact

    async def username(self, action: Action) -> Evidence:
        site = self.catalog.sites[action.site]
        detections, artifacts = [], []
        primary = next((r for r in site.rules if not r.unsupported), site.rules[0])
        source = primary.profile_url(action.value)
        rule_errors: list[Exception] = []
        for rule in site.rules:
            if rule.unsupported:
                detections.append(Detection(rule_id=rule.rule_id, state="unsupported", reason=rule.unsupported))
                continue
            if not rule.valid_username(action.value):
                detections.append(Detection(
                    rule_id=rule.rule_id, state="unsupported",
                    reason="输入不符合该站点查询格式，请提供对应标识符或完整主页链接",
                ))
                continue
            spec = rule.request(action.value)
            try:
                artifact = await self.http.fetch(spec)
            except (QueryConnectionError, QueryTargetBlocked) as error:
                rule_errors.append(error)
                state_name = "blocked" if isinstance(error, QueryTargetBlocked) else "unknown"
                detections.append(Detection(rule_id=rule.rule_id, state=state_name, reason=str(error)))
                continue
            artifacts.append(artifact)
            text = self.http.text(artifact)
            expected = tuple(rule.data.get("expectedStatuses", ())) + (
                (301, 302, 303, 307, 308) if not spec.follow_redirects else ()
            )
            problem = maigret.detect_error_page(text, artifact.status_code, rule.data.get("errors"), expected)
            if problem:
                detections.append(Detection(rule_id=rule.rule_id, state=problem,
                                            reason=f"HTTP {artifact.status_code} 或错误页面标记"))
            elif rule.origin in {"maigret", "kudo_cn"}:
                detections.append(maigret.process_site_result(
                    rule.rule_id, rule.data, action.value, text, artifact.status_code))
            else:
                detections.append(sherlock.evaluate(rule.rule_id, rule.data, text, artifact.status_code))
        # 若该站点全部可执行规则都未能建立连接或被目标规则拦截，保留原有不可达/受限动作语义。
        if not artifacts and rule_errors:
            if any(isinstance(error, QueryTargetBlocked) for error in rule_errors):
                raise next(error for error in rule_errors if isinstance(error, QueryTargetBlocked))
            raise rule_errors[0]
        decisions = {d.state for d in detections if d.state in {"detected", "not_detected"}}
        state = next(iter(decisions)) if len(decisions) == 1 else "unknown"
        if not decisions:
            states = {d.state for d in detections}
            state = next(iter(states)) if len(states) == 1 else "unknown"
        conflict = len(decisions) > 1
        item = self.item(
            action, "account", state, f"{site.name}：{'检测规则存在冲突' if conflict else state}",
            source, artifacts, detections=detections, rule_versions=[r.rule_id for r in site.rules],
            attributes={"site_id": site.site_id, "site": site.name, "conflict": conflict},
        )
        if state == "detected":
            item.relations.append(Relation(source=f"username:{action.value}", target=source,
                                           kind="same_username", evidence_ids=[item.evidence_id]))
        return item

    async def profile(self, action: Action) -> Evidence:
        artifact = await self.http.fetch(RequestSpec(url=action.value))
        text = self.http.text(artifact)
        problem = maigret.detect_error_page(text, artifact.status_code)
        if problem or not 200 <= artifact.status_code < 300:
            return self.item(action, "profile", problem or "not_detected", f"HTTP {artifact.status_code}",
                             action.value, [artifact])
        artifacts = [artifact]
        final_url = artifact.final_url
        render_mode = "http"
        ocr_data = None

        def parse_html(raw_html: str, page_url: str):
            parsed_soup = BeautifulSoup(raw_html, "html.parser")
            page_title = parsed_soup.title.get_text(" ", strip=True) if parsed_soup.title else ""
            desc_tag = parsed_soup.find("meta", attrs={"name": "description"})
            meta = {"title": page_title, "description": desc_tag.get("content", "") if desc_tag else "",
                    "language": parsed_soup.html.get("lang", "") if parsed_soup.html else ""}
            p_fields, extra_ld_links = extract_profile_fields(page_url, parsed_soup, meta)
            canon_tag = parsed_soup.find("link", rel="canonical")
            decl_url = urljoin(page_url, canon_tag.get("href", "")) if canon_tag else ""
            body_root = parsed_soup.find("main") or parsed_soup.find(attrs={"role": "main"}) or parsed_soup.body or parsed_soup
            for tag in body_root.select("script,style,noscript,nav,header,footer,[role=navigation],[role=banner],[role=contentinfo]"):
                tag.decompose()
            found_links, found_tel = set(extra_ld_links), []
            for idx, anchor in enumerate(body_root.find_all("a", href=True)):
                resolved = urljoin(page_url, anchor["href"])
                parsed_url = urlsplit(resolved)
                if parsed_url.scheme in {"http", "https"} and parsed_url.hostname and not parsed_url.username and not parsed_url.password:
                    found_links.add(canonical_url(resolved))
                elif parsed_url.scheme == "tel":
                    found_tel.append({"href": anchor["href"], "link_index": idx,
                                      "source_line": anchor.sourceline, "source_column": anchor.sourcepos})
            visible_text = body_root.get_text(" ", strip=True)
            cands = [name for _, name in self.catalog.match_profile_url(page_url)]
            if p_fields.get("platform_id"):
                cands.append(p_fields["platform_id"])
            return page_title, meta, p_fields, decl_url, found_links, found_tel, visible_text, cands

        title, metadata, profile_fields, declared_url, links, tel_links, page_text, candidates = parse_html(text, final_url)
        classified = classify_profile_page(action.value, final_url, title, page_text, candidates)
        initial_kind = classified[2] if classified else "profile"

        # 静态抓取遇到纯前端空壳页或重动态平台正文缺失，且已启用浏览器回退时，使用只读 Playwright 渲染。
        if self.browser is not None and should_use_browser_fallback(final_url, initial_kind, page_text):
            try:
                capture = await self.browser.fetch_profile(action.value)
            except (QueryConnectionError, QueryTargetBlocked):
                capture = None
            if capture is not None:
                render_mode = "browser"
                final_url = capture.final_url
                text = capture.html
                artifacts.extend([capture.html_artifact, capture.screenshot_artifact])
                if capture.ocr_artifact is not None:
                    artifacts.append(capture.ocr_artifact)
                ocr_data = capture.ocr_data
                title, metadata, profile_fields, declared_url, links, tel_links, page_text, candidates = parse_html(
                    text, final_url
                )
                classified = classify_profile_page(action.value, final_url, title, page_text, candidates)

        if classified is not None:
            page_state, page_summary, page_kind = classified
            extra_attrs = {"title": title, "access_url": final_url, "page_kind": page_kind}
            if render_mode == "browser":
                extra_attrs["render_mode"] = render_mode
            if profile_fields:
                extra_attrs["profile_fields"] = profile_fields
            if ocr_data:
                extra_attrs["ocr"] = ocr_data
            return self.item(action, "profile", page_state, page_summary, action.value, artifacts, attributes=extra_attrs)

        signals = {
            "canonical_url": declared_url,
            "canonical_matches": bool(declared_url) and declared_url.rstrip("/") == final_url.rstrip("/"),
            "username_in_title": any(name.casefold() in title.casefold() for name in candidates),
            "username_in_description": any(name.casefold() in metadata["description"].casefold() for name in candidates),
            "username_in_text": any(name.casefold() in page_text.casefold() for name in candidates),
        }
        attributes = {**metadata, "page_kind": "profile", "render_mode": render_mode,
                      "profile_fields": profile_fields,
                      "text_signals": signals, "text_excerpt": page_text[:8000],
                      "text_sha256": hashlib.sha256(page_text.encode()).hexdigest(),
                      "links": sorted(links)[:1000], "extracted": extract(text)}
        if ocr_data:
            attributes["ocr"] = ocr_data
        item = self.item(action, "profile", "detected", title or "公开页面已取得", final_url,
                         artifacts, attributes=attributes, rule_versions=[f"socid-extractor@{version('socid-extractor')}"])
        item.relations = [Relation(source=final_url, target=url, kind="links_to",
                                   evidence_ids=[item.evidence_id]) for url in attributes["links"]]
        request = ResearchRequest.model_validate(self.store.run(self.run_id)["request"])
        searchable_text = page_text + ("\n" + ocr_data["text"] if ocr_data and ocr_data.get("text") else "")
        mentions = phone_mentions(searchable_text, tel_links, request.identifiers, final_url)
        item.attributes["phone_mentions"] = mentions
        if any(identifier.kind == "phone" for identifier in request.identifiers):
            item.rule_versions.append(f"phonenumbers@{version('phonenumbers')}")
        for identifier in request.identifiers:
            if identifier.kind == "phone":
                mentioned = any(hit["normalized"] == identifier.value for hit in mentions)
            else:
                pattern = re.compile(r"(?<!\w)" + re.escape(identifier.value) + r"(?!\w)", re.IGNORECASE)
                mentioned = bool(pattern.search(searchable_text))
            if mentioned:
                item.relations.append(Relation(
                    source=final_url, target=f"{identifier.kind}:{identifier.value}",
                    kind="mentions_identifier", evidence_ids=[item.evidence_id],
                ))
        return item

    async def phone(self, action: Action) -> Evidence:
        data = phone_metadata(action.value)
        source = f"phonenumbers://{version('phonenumbers')}/phone-metadata/2"
        local_art = self.local_artifact(action, source, data)
        artifacts = [local_art]
        enriched, extra_artifacts = await enrich_phone(self.http, data, self.settings)
        if not enriched:
            return self.item(action, "phone", "metadata", "号码规则与号段资料；搜索链接为待执行建议",
                             source, artifacts, attributes=data, rule_versions=[source])
        artifacts.extend(extra_artifacts)
        executed_queries = {run["query"] for run in enriched.get("search_runs", []) if run["status"] == "completed"}
        updated_suggestions = [
            {**suggestion, "state": "executed"} if suggestion["query"] in executed_queries else suggestion
            for suggestion in data["search_suggestions"]
        ]
        attributes = {**data, "search_suggestions": updated_suggestions, **enriched}
        hit_count = len(enriched.get("search_hits", []))
        lookup_count = sum(1 for item in enriched.get("external_lookups", [])
                           if item.get("status") in {"completed", "matched"})
        parts = ["号码规则与号段资料"]
        if lookup_count:
            parts.append(f"{lookup_count} 项外部号码资料")
        if enriched.get("search_runs"):
            parts.append(f"已执行 {len(enriched['search_runs'])} 次公开搜索并命中 {hit_count} 条结果")
        return self.item(action, "phone", "metadata", "；".join(parts),
                         source, artifacts, attributes=attributes, rule_versions=[source])

    async def ip(self, action: Action) -> Evidence:
        artifact = await self.http.fetch(RequestSpec(url=f"https://ipwho.is/{action.value}"))
        text = self.http.text(artifact)
        problem = maigret.detect_error_page(text, artifact.status_code)
        if problem:
            return self.item(action, "ip", problem, f"IP 服务返回 HTTP {artifact.status_code}", artifact.url, [artifact])
        try:
            data = json.loads(text)
        except json.JSONDecodeError as error:
            raise SiteProtocolError(f"IP 服务返回非 JSON 响应：{error}") from error
        if not isinstance(data, dict) or not isinstance(data.get("success"), bool):
            raise SiteProtocolError("IP 服务响应缺少 success 布尔字段")
        state = "metadata" if data["success"] else "unknown"
        return self.item(action, "ip", state, "IP 网络资料与估算地理位置", artifact.url, [artifact], attributes=data)

    async def email(self, action: Action) -> Evidence:
        result = await EmailCollector(self.http, action.site, action.value, action.key).collect()
        return self.item(action, "email", result.state, result.summary, result.source, result.artifacts,
                         attributes=result.attributes, rule_versions=[f"email:{action.site}@1"])
