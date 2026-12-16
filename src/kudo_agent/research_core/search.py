import json
from dataclasses import dataclass
from typing import Protocol

from kudo_agent.application.config import Settings
from kudo_agent.research_core.http import HttpExecutor
from kudo_agent.research_core.models import (
    Artifact,
    Model,
    RequestSpec,
    SiteProtocolError,
    canonical_url,
)

# 拆分为百度友好的 3~4 站小分组，优先覆盖国内主流社交与内容平台。
DOMESTIC_SEARCH_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("短视频与种草社交（小红书/抖音/快手）", ("xiaohongshu.com", "douyin.com", "kuaishou.com")),
    ("综合社交与问答（微博/知乎/豆瓣）", ("weibo.com", "zhihu.com", "douban.com")),
    ("社区与视频（贴吧/B站/虎扑/酷安）", ("tieba.baidu.com", "bilibili.com", "hupu.com", "coolapk.com")),
    ("创作者与技术社区（LOFTER/简书/Gitee/CSDN）", ("lofter.com", "jianshu.com", "gitee.com", "blog.csdn.net")),
)


class SearchHit(Model):
    engine: str
    query: str
    category: str
    rank: int
    title: str
    snippet: str
    url: str
    artifact_id: str
    observed_at: str


@dataclass(frozen=True)
class SearchQuery:
    query: str
    category: str
    number_format: str = ""
    note: str = ""


class SearchProvider(Protocol):
    name: str
    provider_id: str

    async def search(self, http: HttpExecutor, query: SearchQuery, limit: int = 10) -> tuple[list[SearchHit], Artifact]:
        ...


def build_phone_queries(metadata: dict) -> list[SearchQuery]:
    """依据标准化号码格式生成去重的公开精确搜索与国内平台限定搜索语句。"""
    queries: list[SearchQuery] = []
    seen: set[str] = set()
    formats = metadata.get("number_formats") or []
    for item in formats[:2]:
        expr = f'"{item["value"]}"'
        if expr not in seen:
            seen.add(expr)
            queries.append(SearchQuery(query=expr, category="exact_number", number_format=item["kind"]))
    if metadata.get("region") == "CN" and metadata.get("national_digits"):
        primary = metadata["national_digits"]
        for label, group in DOMESTIC_SEARCH_GROUPS:
            domains = " OR ".join(f"site:{domain}" for domain in group)
            expr = f'"{primary}" ({domains})'
            if expr not in seen:
                seen.add(expr)
                queries.append(SearchQuery(
                    query=expr,
                    category="domain_scoped_search",
                    number_format="national_digits",
                    note=f"{label}：限定公开网页索引域名范围，不代表已接通平台手机号账户接口",
                ))
    return queries


class SerpApiBaiduProvider:
    name = "Baidu (SerpApi)"
    provider_id = "serpapi_baidu"

    def __init__(self, api_key: str):
        self._api_key = api_key

    async def search(self, http: HttpExecutor, query: SearchQuery, limit: int = 10) -> tuple[list[SearchHit], Artifact]:
        artifact = await http.fetch(RequestSpec(
            url="https://serpapi.com/search.json",
            params={"engine": "baidu", "q": query.query, "rn": str(limit), "api_key": self._api_key},
            headers={"Accept": "application/json"},
        ))
        text = http.text(artifact)
        if artifact.status_code in {401, 403}:
            raise SiteProtocolError(f"SerpApi Baidu 认证失败（HTTP {artifact.status_code}）")
        if artifact.status_code == 429:
            raise SiteProtocolError("SerpApi Baidu 请求达到限流或配额上限（HTTP 429）")
        if artifact.status_code != 200:
            raise SiteProtocolError(f"SerpApi Baidu 返回异常状态 HTTP {artifact.status_code}")
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as error:
            raise SiteProtocolError(f"SerpApi Baidu 返回非 JSON 响应：{error}") from error
        if not isinstance(payload, dict):
            raise SiteProtocolError("SerpApi Baidu 响应必须为 JSON 对象")
        if error_message := payload.get("error"):
            if "hasn't returned any results" in str(error_message).lower():
                return [], artifact
            raise SiteProtocolError(f"SerpApi Baidu 返回错误：{error_message}")
        hits: list[SearchHit] = []
        for idx, item in enumerate(payload.get("organic_results") or [], start=1):
            if not isinstance(item, dict) or not isinstance(item.get("link"), str):
                continue
            try:
                url = canonical_url(item["link"])
            except ValueError:
                continue
            hits.append(SearchHit(
                engine=self.name,
                query=query.query,
                category=query.category,
                rank=item.get("position") if isinstance(item.get("position"), int) else idx,
                title=str(item.get("title") or "")[:300],
                snippet=str(item.get("snippet") or "")[:600],
                url=url,
                artifact_id=artifact.artifact_id,
                observed_at=artifact.observed_at,
            ))
        return hits[:limit], artifact


class BraveWebSearchProvider:
    name = "Brave Web Search"
    provider_id = "brave_search"

    def __init__(self, api_key: str):
        self._api_key = api_key

    async def search(self, http: HttpExecutor, query: SearchQuery, limit: int = 10) -> tuple[list[SearchHit], Artifact]:
        artifact = await http.fetch(RequestSpec(
            url="https://api.search.brave.com/res/v1/web/search",
            params={"q": query.query, "count": str(min(limit, 20))},
            headers={"Accept": "application/json", "X-Subscription-Token": self._api_key},
        ))
        text = http.text(artifact)
        if artifact.status_code in {401, 403}:
            raise SiteProtocolError(f"Brave Web Search 认证失败（HTTP {artifact.status_code}）")
        if artifact.status_code == 429:
            raise SiteProtocolError("Brave Web Search 请求达到限流或配额上限（HTTP 429）")
        if artifact.status_code != 200:
            raise SiteProtocolError(f"Brave Web Search 返回异常状态 HTTP {artifact.status_code}")
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as error:
            raise SiteProtocolError(f"Brave Web Search 返回非 JSON 响应：{error}") from error
        if not isinstance(payload, dict):
            raise SiteProtocolError("Brave Web Search 响应必须为 JSON 对象")
        web = payload.get("web") or {}
        results = web.get("results") if isinstance(web, dict) else []
        hits: list[SearchHit] = []
        for idx, item in enumerate(results or [], start=1):
            if not isinstance(item, dict) or not isinstance(item.get("url"), str):
                continue
            try:
                url = canonical_url(item["url"])
            except ValueError:
                continue
            hits.append(SearchHit(
                engine=self.name,
                query=query.query,
                category=query.category,
                rank=idx,
                title=str(item.get("title") or "")[:300],
                snippet=str(item.get("description") or "")[:600],
                url=url,
                artifact_id=artifact.artifact_id,
                observed_at=artifact.observed_at,
            ))
        return hits[:limit], artifact


def configured_search_providers(settings: Settings | None, region: str) -> list[SearchProvider]:
    """按地区优先返回已配置的公开搜索提供方；中国号码优先百度搜索。"""
    if settings is None:
        return []
    providers: list[SearchProvider] = []
    serpapi_key = settings.serpapi_api_key.get_secret_value()
    brave_key = settings.brave_api_key.get_secret_value()
    if region == "CN":
        if serpapi_key:
            providers.append(SerpApiBaiduProvider(serpapi_key))
        if brave_key:
            providers.append(BraveWebSearchProvider(brave_key))
    else:
        if brave_key:
            providers.append(BraveWebSearchProvider(brave_key))
        if serpapi_key:
            providers.append(SerpApiBaiduProvider(serpapi_key))
    return providers
