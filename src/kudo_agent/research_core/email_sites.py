import json
from dataclasses import asdict, dataclass
from functools import lru_cache
from importlib.resources import files
from typing import Literal

from pydantic import StrictBool, model_validator

from kudo_agent.research_core.email_communities import COMMUNITIES
from kudo_agent.research_core.models import EMAIL_SITES, EmailSite, Identifier, Model
from kudo_agent.research_core.site_categories import SiteCategory

EmailSignalTier = Literal["high", "medium", "low"]
EMAIL_TIER_LABELS: dict[EmailSignalTier, str] = {
    "high": "高价值·可判定/含资料",
    "medium": "常规·受限或待重试",
    "low": "扩展社区·常隐藏占用",
}
EMAIL_SITE_INDEX = {site: index for index, site in enumerate(EMAIL_SITES)}


@dataclass(frozen=True)
class EmailProvider:
    name: str
    interaction: str
    source: str
    meaning: str
    category: SiteCategory
    region: str = "global"


EMAIL_PROVIDERS = {
    "gitee": EmailProvider("Gitee", "account_status", "https://gitee.com/login",
                           "邮箱登录流程中的独立账户状态检查", "technology", region="CN"),
    "tencent_cloud": EmailProvider("腾讯云", "registration_check", "https://cloud.tencent.com/register",
                                   "注册表单的邮箱账户检查，保留腾讯云及 DNSPod 账户体系说明", "technology", region="CN"),
    "huawei_cloud": EmailProvider("华为云", "registration_check", "https://reg.huaweicloud.com/registerui/register.html",
                                  "邮箱注册字段检查；分别保留邮箱是否已使用与是否允许注册", "technology", region="CN"),
    "cnblogs": EmailProvider("博客园", "registration_check", "https://account.cnblogs.com/signup",
                             "注册表单的独立邮箱字段校验", "technology", region="CN"),
    "jd": EmailProvider("京东", "registration_check", "https://reg.jd.com/reg/person",
                        "注册表单的独立邮箱字段校验", "commerce", region="CN"),
    "jianguoyun": EmailProvider("坚果云", "registration_check", "https://www.jianguoyun.com/d/signup",
                                "注册表单的独立邮箱检查；需要人工验证码时停止检查", "technology", region="CN"),
    "zoho_cn": EmailProvider("Zoho 中国站", "registration_check", "https://accounts.zoho.com.cn/register",
                             "注册表单的独立邮箱字段检查；校验失败时保留账户状态未知", "commerce", region="CN"),
    "adobe": EmailProvider("Adobe", "authentication_options", "https://auth.services.adobe.com/",
                            "查询邮箱关联的账户类型与登录方式，保留个人及组织账户的区别", "media"),
    "microsoft": EmailProvider("Microsoft", "authentication_options", "https://login.live.com/",
                                "查询 Microsoft 身份记录与登录方式，保留身份提供方的范围", "technology"),
    "ebay": EmailProvider("eBay", "authentication_options", "https://signin.ebay.com/signin",
                           "登录首步的标识符检查，保留账户类型及访问限制", "commerce"),
    "flickr": EmailProvider("Flickr", "authentication_options", "https://identity.flickr.com/login",
                             "查询登录与账户迁移路径，注册状态保留为未知", "media"),
    "plurk": EmailProvider("Plurk（噗浪）", "registration_check", "https://www.plurk.com/",
                            "注册表单的独立邮箱字段校验", "social"),
    "komoot": EmailProvider("Komoot", "authentication_options", "https://www.komoot.com/signin",
                             "邮箱首步查询选择登录或注册表单，不提交后续表单", "leisure"),
    "archive": EmailProvider("Internet Archive", "registration_check", "https://archive.org/signup",
                              "注册表单的独立邮箱可用性检查", "knowledge"),
    "twitter": EmailProvider("X", "registration_check", "https://api.x.com/i/users/email_available.json",
                             "独立邮箱可用性接口；taken 表示已占用，valid 表示允许继续注册", "social"),
    "soundcloud": EmailProvider("SoundCloud", "account_status", "https://soundcloud.com/signin",
                                "登录页面的邮箱标识符检查，区分 available、in_use 和验证码限制", "media"),
    "github": EmailProvider("GitHub", "registration_check", "https://github.com/signup",
                            "注册表单的邮箱字段校验", "technology"),
    "pinterest": EmailProvider("Pinterest", "registration_check", "https://www.pinterest.com/signup/",
                               "注册页面的邮箱存在性查询", "media"),
    "spotify": EmailProvider("Spotify", "registration_check", "https://www.spotify.com/signup",
                             "注册接口的邮箱字段校验", "media"),
    "mozilla": EmailProvider("Mozilla", "account_status", "https://mozilla.github.io/ecosystem-platform/api",
                             "Mozilla 账户状态接口返回的存在性", "technology"),
    "wordpress": EmailProvider("WordPress.com", "authentication_options", "https://wordpress.com/log-in",
                               "WordPress.com 登录方式查询中的账户记录", "media"),
    "gravatar": EmailProvider("Gravatar", "public_avatar", "https://docs.gravatar.com/sdk/images/",
                              "仅检查邮箱摘要关联的公开头像，未发现头像时账户注册状态仍未知", "social"),
    "duolingo": EmailProvider("Duolingo", "public_profile", "https://www.duolingo.com/",
                              "按邮箱查询返回的可访问用户记录", "knowledge"),
    "replit": EmailProvider("Replit", "account_status", "https://replit.com/signup",
                             "账户存在性接口的明确结果", "technology"),
    "imgur": EmailProvider("Imgur", "registration_check", "https://imgur.com/register",
                            "注册页面的邮箱可用性校验", "media"),
    "lastfm": EmailProvider("Last.fm", "registration_check", "https://www.last.fm/join",
                             "注册表单的独立邮箱字段校验", "media"),
    "freelancer": EmailProvider("Freelancer", "registration_check", "https://www.freelancer.com/signup",
                                "用户字段检查接口返回的邮箱可用性", "commerce"),
}

COMMUNITY_TOPICS: dict[SiteCategory, tuple[str, ...]] = {
    "social": ("flyert",),
    "leisure": ("a9vg", "erji", "keylol", "mountblade", "newwise", "tsdm", "clashfarmer", "thecardboard"),
    "knowledge": ("biotech", "blitzortung", "d2l", "freecodecamp", "marginnote", "pinggu"),
    "media": ("jellyfin", "nextpvr"),
    "technology": (
        "21ic", "52pojie", "elecfans", "enshan", "hostloc", "kafan", "mydigit", "rd16", "asus52", "znds",
        "firebbs", "hasscn", "openedv", "eefocus", "biosmods", "mybb", "ocaml", "appinn", "asktug",
        "oceanbase", "haskell", "trae", "susecn", "nvidiacn", "jittor", "openubmc", "ranchercn",
        "quectelcn", "ruyisdk", "python", "julia", "ubuntu", "nixos", "homeassistant", "openwrt",
        "huggingface", "pytorch", "elastic", "gradle", "arduino", "rubyonrails", "django", "hashicorp",
        "kubernetes", "discourse", "rust", "swift", "kotlin", "golang", "gnome", "kde", "fedora",
        "nextcloud", "syncthing", "godot", "blender", "joplin", "obsidian",
    ),
}
COMMUNITY_CATEGORIES = {key: category for category, keys in COMMUNITY_TOPICS.items() for key in keys}

EMAIL_PROVIDERS.update({
    key: EmailProvider(site.name, "registration_check", site.url,
                       {"discuz": "社区邮箱字段校验；区分已占用、校验通过与邮箱限制",
                        "mybb": "社区邮箱字段校验；字段可用时仍保留账户注册状态未知",
                        "discourse": "社区邮箱字段校验；未公开占用状态的站点返回未知"}[site.engine],
                       COMMUNITY_CATEGORIES[key], region=site.region)
    for key, site in COMMUNITIES.items()
})


@lru_cache(maxsize=1)
def _verification_snapshot() -> dict:
    checks = json.loads(
        files("kudo_agent.research_core").joinpath("data/email-verification.json").read_text(encoding="utf-8")
    )
    if checks["providers"].keys() != EMAIL_PROVIDERS.keys():
        raise ValueError("邮箱提供方与验证记录不一致")
    return checks


def email_signal_tier(site: str) -> EmailSignalTier:
    """结合交互类型与实测观察将邮箱目标分为高价值、常规和低信号扩展社区三档。"""
    provider = EMAIL_PROVIDERS[site]
    check = _verification_snapshot()["providers"][site]
    community = COMMUNITIES.get(site)
    if provider.interaction in {"public_avatar", "public_profile"}:
        return "high"
    if community is None and check["state"] in {"detected", "not_detected", "mixed"}:
        return "high"
    if community is not None and community.engine == "discuz" and check["state"] in {"detected", "not_detected", "mixed"}:
        return "high"
    if community is not None and community.engine in {"discourse", "mybb"} and check["state"] == "unknown":
        return "low"
    return "medium"


def email_priority_key(site: str) -> tuple[int, int]:
    """默认邮箱查询顺序：高价值国内/国际主站优先，国内大众/社交社区次于主站、先于硬件电子论坛，常隐藏占用的社区殿后。"""
    provider = EMAIL_PROVIDERS[site]
    tier = email_signal_tier(site)
    is_community = site in COMMUNITIES
    is_cn = provider.region == "CN"
    is_lifestyle = provider.category in {"social", "leisure", "knowledge", "media"}
    if tier == "high" and not is_community and is_cn:
        group = 0
    elif tier == "high" and not is_community:
        group = 1
    elif tier == "high" and is_cn and is_lifestyle:
        group = 2
    elif tier == "high":
        group = 3 if is_cn else 4
    elif tier == "medium":
        group = 5 if is_cn else 6
    else:
        group = 7 if is_cn else 8
    return (group, EMAIL_SITE_INDEX[site])


def email_capabilities() -> list[dict]:
    checks = _verification_snapshot()
    return [
        {
            "site": site,
            **asdict(EMAIL_PROVIDERS[site]),
            "signal_tier": (tier := email_signal_tier(site)),
            "tier_label": EMAIL_TIER_LABELS[tier],
            "last_check": {
                "checked_on": checks["checked_on"],
                "accuracy": checks["accuracy"],
                **checks["providers"][site],
            },
        }
        for site in EMAIL_SITES
    ]


class EmailSample(Model):
    site: EmailSite
    email: str
    owned: StrictBool
    registered: StrictBool | None = None
    observed: StrictBool | None = None

    @model_validator(mode="after")
    def validate_sample(self):
        if not self.owned:
            raise ValueError("样本必须明确声明为自有邮箱")
        self.email = Identifier(kind="email", value=self.email).value
        return self

    @property
    def expected_presence(self) -> bool | None:
        if EMAIL_PROVIDERS[self.site].interaction in {"public_avatar", "public_profile"}:
            return self.observed
        return self.registered
