import json

import phonenumbers

from kudo_agent.application.config import Settings
from kudo_agent.research_core.http import HttpExecutor, QueryConnectionError, QueryTargetBlocked
from kudo_agent.research_core.models import Artifact, RequestSpec, SiteProtocolError
from kudo_agent.research_core.search import build_phone_queries, configured_search_providers

OVH_COUNTRY_MAP: dict[int, str] = {33: "fr", 32: "be", 44: "gb", 34: "es", 41: "ch"}


async def ovh_lookup(http: HttpExecutor, e164: str) -> tuple[dict, list[Artifact]]:
    """查询 OVH 公开号段归属；仅适用于法/比/英/西/瑞号码，其余国家直接返回不适用。"""
    number = phonenumbers.parse(e164, None)
    country = OVH_COUNTRY_MAP.get(number.country_code)
    if country is None:
        return {
            "provider": "ovh",
            "status": "not_applicable",
            "reason": f"OVH 号段接口仅支持法国/比利时/英国/西班牙/瑞士号码，+{number.country_code} 不适用",
        }, []
    artifact = await http.fetch(RequestSpec(
        url="https://api.ovh.com/1.0/telephony/number/detailedZones",
        params={"country": country},
        headers={"Accept": "application/json"},
    ))
    if artifact.status_code != 200:
        raise SiteProtocolError(f"OVH 号段接口返回 HTTP {artifact.status_code}")
    try:
        zones = json.loads(http.text(artifact))
    except json.JSONDecodeError as error:
        raise SiteProtocolError(f"OVH 号段接口返回非 JSON 响应：{error}") from error
    if not isinstance(zones, list):
        raise SiteProtocolError("OVH 号段接口必须返回数组")
    national = phonenumbers.normalize_digits_only(
        phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.NATIONAL)
    )
    matched = [
        zone for zone in zones
        if isinstance(zone, dict) and isinstance(zone.get("number"), str)
        and national.startswith(zone["number"].rstrip("xX"))
    ]
    return {
        "provider": "ovh",
        "status": "matched" if matched else "not_found",
        "country": country,
        "observed_at": artifact.observed_at,
        "artifact_id": artifact.artifact_id,
        "zones": matched[:5],
    }, [artifact]


async def numverify_lookup(http: HttpExecutor, e164: str, api_key: str) -> tuple[dict, list[Artifact]]:
    """通过 Numverify HTTPS 接口获取外部号码资料，与本地 phonenumbers 规则分别保存。"""
    artifact = await http.fetch(RequestSpec(
        url="https://apilayer.net/api/validate",
        params={"access_key": api_key, "number": e164.lstrip("+"), "format": "1"},
        headers={"Accept": "application/json"},
    ))
    if artifact.status_code != 200:
        raise SiteProtocolError(f"Numverify 返回 HTTP {artifact.status_code}")
    try:
        payload = json.loads(http.text(artifact))
    except json.JSONDecodeError as error:
        raise SiteProtocolError(f"Numverify 返回非 JSON 响应：{error}") from error
    if not isinstance(payload, dict):
        raise SiteProtocolError("Numverify 响应必须为 JSON 对象")
    if payload.get("success") is False and isinstance(payload.get("error"), dict):
        info = payload["error"].get("info") or payload["error"].get("type") or "请求失败"
        raise SiteProtocolError(f"Numverify 接口拒绝：{info}")
    return {
        "provider": "numverify",
        "status": "completed",
        "observed_at": artifact.observed_at,
        "artifact_id": artifact.artifact_id,
        "valid": payload.get("valid"),
        "country_code": payload.get("country_code"),
        "country_name": payload.get("country_name"),
        "location": payload.get("location"),
        "carrier": payload.get("carrier"),
        "line_type": payload.get("line_type"),
    }, [artifact]


def phone_provider_status(settings: Settings | None, country_code: int) -> dict[str, str]:
    """明确报告各项外部号码与搜索能力的配置及适用状态。"""
    return {
        "serpapi_baidu": "configured" if (settings and settings.serpapi_api_key.get_secret_value()) else "not_configured",
        "brave_search": "configured" if (settings and settings.brave_api_key.get_secret_value()) else "not_configured",
        "numverify": "configured" if (settings and settings.numverify_api_key.get_secret_value()) else "not_configured",
        "ovh": (
            "not_applicable" if country_code not in OVH_COUNTRY_MAP
            else ("configured" if (settings and settings.phone_ovh_enabled) else "not_configured")
        ),
    }


async def enrich_phone(http: HttpExecutor, metadata: dict, settings: Settings | None) -> tuple[dict, list[Artifact]]:
    """当用户配置了搜索或外部号码提供方时，执行真实查询并保留全部原始证据与错误状态。"""
    if settings is None or not settings.has_phone_network_providers:
        return {}, []
    artifacts: list[Artifact] = []
    external_lookups: list[dict] = []
    e164 = metadata["e164"]
    country_code = metadata["country_code"]

    if api_key := settings.numverify_api_key.get_secret_value():
        try:
            record, used = await numverify_lookup(http, e164, api_key)
            external_lookups.append(record)
            artifacts.extend(used)
        except (QueryConnectionError, QueryTargetBlocked, SiteProtocolError) as error:
            external_lookups.append({"provider": "numverify", "status": "failed", "error": str(error)})

    if settings.phone_ovh_enabled:
        try:
            record, used = await ovh_lookup(http, e164)
            external_lookups.append(record)
            artifacts.extend(used)
        except (QueryConnectionError, QueryTargetBlocked, SiteProtocolError) as error:
            external_lookups.append({"provider": "ovh", "status": "failed", "error": str(error)})

    providers = configured_search_providers(settings, metadata.get("region", ""))
    search_runs: list[dict] = []
    search_hits: list[dict] = []
    seen_urls: set[str] = set()
    if providers:
        queries = build_phone_queries(metadata)
        for provider in providers:
            for query in queries:
                try:
                    hits, art = await provider.search(http, query, limit=10)
                    artifacts.append(art)
                    search_runs.append({
                        "provider": provider.provider_id,
                        "engine": provider.name,
                        "query": query.query,
                        "category": query.category,
                        "note": query.note,
                        "status": "completed",
                        "hit_count": len(hits),
                        "artifact_id": art.artifact_id,
                    })
                    for hit in hits:
                        record = hit.model_dump()
                        if hit.url not in seen_urls:
                            seen_urls.add(hit.url)
                            search_hits.append(record)
                except (QueryConnectionError, QueryTargetBlocked, SiteProtocolError) as error:
                    search_runs.append({
                        "provider": provider.provider_id,
                        "engine": provider.name,
                        "query": query.query,
                        "category": query.category,
                        "note": query.note,
                        "status": "failed",
                        "hit_count": 0,
                        "error": str(error),
                    })

    return {
        "external_providers": phone_provider_status(settings, country_code),
        "external_lookups": external_lookups,
        "search_runs": search_runs,
        "search_hits": search_hits,
    }, artifacts
