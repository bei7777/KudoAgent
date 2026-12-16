import json
import re
from dataclasses import dataclass, field
from importlib.resources import files
from urllib.parse import quote, urlsplit

from kudo_agent import __version__
from kudo_agent.research_core.models import RequestSpec, canonical_url, digest
from kudo_agent.research_core.site_categories import (
    SiteCategory,
    checked_categories,
    username_category,
)
from kudo_agent.upstream import maigret, sherlock

DOMESTIC_PRIORITY = {name: position for position, name in enumerate((
    "Gitee", "CSDN", "Zhihu", "Douban", "Baidu", "v2ex.com", "cnblogs.com", "Juejin",
    "Yuque", "GitCode", "Afdian", "LOFTER", "sspai", "Jianshu", "Huya", "Douyu",
    "Douban Site", "NGA", "Bangumi", "Tuchong", "Coolapk", "AcFun", "Duitang", "ZCOOL",
    "MissEvan", "Ximalaya", "Huxiu", "Bilibili", "Weibo", "LeetCode CN", "NetEase Music",
    "Sina Blog", "Plurk", "Honor Club", "Chiphell", "CNode.js", "Ruby China", "StudyGolang",
    "Moegirl", "Appinn", "Bahamut", "OpenI", "openKylin",
))}
# 屏蔽上游自动采集混入的疑似博彩/灰产垃圾域名，避免污染国内社交查询结果。
EXCLUDED_SPAM_HOSTS = frozenset({
    "baijiale234.com", "baijiale678.com", "bocai456.com", "wangdupingtai.com",
    "taiguyule.com", "uc8088.com", "waihui8.biz", "majiangame.com",
})
INPUT_HINTS = {
    "Juejin": "填写掘金数字用户 ID，或完整公开主页链接。",
    "NetEase Music": "填写网易云音乐数字用户 ID，或完整公开主页链接。",
    "Bilibili": "该规则需要哔哩哔哩数字 UID；请提供包含 UID 的完整公开主页链接。",
    "QQ": "该规则需要 QQ 号码；请提供完整公开空间链接。",
    "Weibo": "用户名查询需要微博访客会话激活；当前可提供完整公开主页链接进行资料分析。",
    "Zhihu": "填写知乎个人主页地址中的标识符，或完整公开主页链接。",
    "Baidu": "填写百度用户名，或完整公开主页链接。",
    "Afdian": "填写爱发电主页 slug（/a/ 后的标识），或完整公开主页链接。",
    "LOFTER": "填写网易 LOFTER 博客前缀（xxx.lofter.com 中的 xxx），或完整公开主页链接。",
    "sspai": "填写少数派个人主页 slug（/u/ 后的标识），或完整公开主页链接。",
    "Jianshu": "填写简书个人主页标识（/u/ 后的字符），或完整公开主页链接。",
    "Coolapk": "填写酷安数字 UID（/u/ 后的数字），或完整公开主页链接。",
    "AcFun": "填写 AcFun（A站）数字 UID，或完整公开主页链接。",
    "Duitang": "填写堆糖数字用户 ID，或完整公开主页链接。",
    "ZCOOL": "填写站酷数字用户 ID，或完整公开主页链接。",
    "MissEvan": "填写猫耳FM 数字用户 ID，或完整公开主页链接。",
    "Ximalaya": "填写喜马拉雅主播数字 ID，或完整公开主页链接。",
    "Huxiu": "填写虎嗅数字用户 ID，或完整公开主页链接。",
}


@dataclass
class Rule:
    origin: str
    name: str
    data: dict
    unsupported: str = ""

    @property
    def rule_id(self):
        if self.origin == "kudo_cn":
            return f"kudo_cn:{self.name}@{__version__}"
        version = maigret.COMMIT if self.origin == "maigret" else sherlock.COMMIT
        return f"{self.origin}:{self.name}@{version}"

    @property
    def profile_template(self):
        return self.data.get("url", "").replace("{}", "{username}")

    def profile_url(self, username: str):
        url = self.profile_template.replace("{username}", quote(username, safe=""))
        try:
            return canonical_url(url)
        except ValueError:
            return url

    def valid_username(self, username: str):
        expression = self.data.get("regexCheck")
        return not expression or re.search(expression, username) is not None

    def request(self, username: str) -> RequestSpec:
        value = quote(username, safe="")
        template = self.data.get("urlProbe") or self.profile_template
        url = sherlock.interpolate_string(template, value).replace("{username}", value)
        method = self.data.get("request_method", "GET").upper() or "GET"
        check = self.data.get("checkType", self.data.get("errorType"))
        checks = [check] if isinstance(check, str) else check
        return RequestSpec(
            method=method,
            url=url,
            headers=self.data.get("headers", {}),
            params={key: str(value).replace("{username}", username).replace("{}", username)
                    for key, value in self.data.get("getParams", {}).items()},
            follow_redirects="response_url" not in checks,
        )


@dataclass
class Site:
    site_id: str
    name: str
    template: str
    rank: int
    rules: list[Rule] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    category: SiteCategory = "other"

    @property
    def region(self):
        return "CN" if any("cn" in rule.data.get("tags", []) for rule in self.rules) else ""

    @property
    def sort_key(self) -> tuple[bool, int, int, int, str]:
        host = (urlsplit(self.template).hostname or "").lower()
        # 私人/企业自建 Git 实例压到国内站点尾部，避免排在主流中文社交社区之前。
        private_git = int(self.region == "CN" and host.startswith(("git.", "gitlab.", "gitea.")))
        return (self.region != "CN", DOMESTIC_PRIORITY.get(self.name, len(DOMESTIC_PRIORITY)),
                private_git, self.rank, self.site_id)

    @property
    def input_hint(self) -> str:
        return INPUT_HINTS.get(self.name, "填写该站点用户名，或完整公开主页链接。")

    def matches(self, query: str):
        terms = query.casefold().strip().split()
        text = " ".join([self.site_id, self.name, self.template, *self.aliases,
                         *(rule.name for rule in self.rules),
                         "中国 国内 中文 cn" if self.region == "CN" else ""]).casefold()
        return all(term in text for term in terms)

    @property
    def supported(self):
        return any(not rule.unsupported for rule in self.rules)

    def public(self):
        return {
            "site_id": self.site_id, "name": self.name, "profile_template": self.template,
            "supported": self.supported,
            "aliases": self.aliases, "region": self.region, "category": self.category,
            "input_types": sorted({rule.data.get("type", "username") for rule in self.rules}),
            "input_hint": self.input_hint,
            "rules": [{"rule_id": r.rule_id, "unsupported": r.unsupported} for r in self.rules],
        }


def unsupported_reason(data: dict, origin: str) -> str:
    if data.get("disabled"):
        return "上游禁用的站点"
    if data.get("type", "username") != "username":
        identifier = {"bilibili_id": "哔哩哔哩数字 UID", "qq_id": "QQ 号码"}.get(data["type"], data["type"])
        return f"该规则需要 {identifier}，可提供完整公开主页地址进行资料查询"
    if data.get("similarSearch"):
        return "规则使用模糊检索"
    if data.get("activation"):
        return "规则需要专门的会话激活"
    if any(key.lower() in {"authorization", "cookie", "x-api-key"} for key in data.get("headers", {})):
        return "规则需要站点身份凭据"
    if data.get("protocol", "") not in {"", "http", "https"}:
        return "规则需要独立协议环境"
    if (data.get("request_method") or "GET").upper() not in {"GET", "HEAD"}:
        return "公开用户名查询仅执行 GET 或 HEAD"
    if data.get("request_payload") or data.get("requestPayload"):
        return "规则需要额外请求载荷"
    template = data.get("urlProbe") or data.get("url", "")
    if not template.startswith(("http://", "https://")):
        return "规则缺少公共 HTTP 地址"
    host = (urlsplit(template).hostname or "").lower().removeprefix("www.")
    if host in EXCLUDED_SPAM_HOSTS:
        return "上游非主流或疑似博彩/垃圾站点，已排除"
    remaining = template.replace("{username}", "").replace("{}", "")
    if "{" in remaining or "}" in remaining:
        return "规则包含未支持的模板参数"
    check = data.get("checkType", "status_code") if origin in {"maigret", "kudo_cn"} else data.get("errorType")
    checks = [check] if isinstance(check, str) else check
    if not checks or any(c not in {"message", "status_code", "response_url"} for c in checks):
        return "规则包含未支持的检测方式"
    return ""


class Catalog:
    def __init__(self):
        resources = files("kudo_agent.upstream").joinpath("data")
        database = json.loads(resources.joinpath("maigret.json").read_text(encoding="utf-8"))
        rules = [Rule("maigret", s.name, s.data) for s in maigret.load_sites(database)]
        sherlock_data = json.loads(resources.joinpath("sherlock.json").read_text(encoding="utf-8"))
        rules += [Rule("sherlock", name, data) for name, data in sherlock_data.items() if name != "$schema"]
        domestic_social = json.loads(
            files("kudo_agent.research_core").joinpath("data/domestic-social-sites.json").read_text(encoding="utf-8")
        )
        rules += [Rule("kudo_cn", name, data) for name, data in domestic_social.items()]
        groups = {}
        for rule in rules:
            rule.unsupported = unsupported_reason(rule.data, rule.origin)
            template = rule.profile_template
            parts = urlsplit(template)
            key = (parts.netloc.lower().removeprefix("www."), parts.path.rstrip("/"), parts.query,
                   rule.data.get("type", "username"))
            rank = rule.data.get("alexaRank") or 2**63 - 1
            if key not in groups:
                slug = re.sub(r"[^a-z0-9]+", "-", rule.name.lower()).strip("-") or "site"
                groups[key] = Site(f"{slug}-{digest(key)[:8]}", rule.name, template, rank)
            site = groups[key]
            site.rank = min(site.rank, rank)
            site.rules.append(rule)
        self.sites = {site.site_id: site for site in groups.values()}
        self._sites_by_name: dict[str, dict[str, Site]] = {}
        aliases = json.loads(files("kudo_agent.research_core").joinpath("data/site-aliases.json").read_text(encoding="utf-8"))
        for (host, *_), site in groups.items():
            site.aliases = sorted({alias for rule in site.rules for alias in aliases.get(rule.name, [])})
            tags = {tag for rule in site.rules for tag in rule.data.get("tags", [])}
            site.category = username_category(host, tags)
            for rule in site.rules:
                self._sites_by_name.setdefault(rule.name.casefold(), {})[site.site_id] = site
        self._supported_sites = sorted((s for s in self.sites.values() if s.supported), key=lambda s: s.sort_key)
        self._sites_by_host: dict[str, list[tuple[Site, re.Pattern]]] = {}
        for site in self.sites.values():
            if site.template.count("{username}") != 1:
                continue
            host = (urlsplit(site.template).hostname or "").lower().removeprefix("www.")
            if not host:
                continue
            self._sites_by_host.setdefault(host, []).append(
                (site, maigret.make_profile_url_regexp(site.template))
            )
        self.version = digest([__version__, maigret.COMMIT, sherlock.COMMIT, database, sherlock_data, domestic_social])

    def match_profile_url(self, url: str, allowed_ids: set[str] | None = None) -> list[tuple[Site, str]]:
        """按规范化主机名 O(1) 匹配站点模板，同时兼容带/不带 www. 的链接。"""
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower().removeprefix("www.")
        candidates = self._sites_by_host.get(host)
        if not candidates:
            return []
        trimmed = url.rstrip("/")
        matches = []
        for site, pattern in candidates:
            if allowed_ids is not None and site.site_id not in allowed_ids:
                continue
            # 模板与链接可能存在 www. 前缀差异，统一按模板主机名对齐后再做完整路径匹配。
            template_netloc = urlsplit(site.template).netloc.lower()
            target = trimmed
            if parsed.netloc.lower() != template_netloc:
                target = parsed._replace(netloc=template_netloc).geturl().rstrip("/")
            matched = pattern.fullmatch(target)
            if matched:
                matches.append((site, matched.group("_maigret_username")))
        return matches

    def select(self, names: list[str], maximum: int | None = None) -> list[Site]:
        if not names:
            return self._supported_sites[:maximum]
        selected = {}
        for name in names:
            matches = self._sites_by_name.get(name.casefold(), {}).copy()
            if name in self.sites:
                matches[name] = self.sites[name]
            if len(matches) != 1:
                raise ValueError(f"站点名称无法唯一识别：{name}；请使用 sites 列出的 site_id")
            selected.update(matches)
        if maximum is not None and len(selected) > maximum:
            raise ValueError("指定站点数量超过 max_sites")
        return list(selected.values())

    def select_categories(self, categories: list[SiteCategory], maximum: int | None = None) -> list[Site]:
        selected = checked_categories(categories)
        return [site for site in self._supported_sites if site.category in selected][:maximum]
