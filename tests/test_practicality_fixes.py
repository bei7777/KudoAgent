import hashlib
import json
from importlib.resources import files

import phonenumbers
import pytest
from bs4 import BeautifulSoup

from kudo_agent.application.config import Settings
from kudo_agent.application.service import Application
from kudo_agent.evidence.browse import evidence_page
from kudo_agent.evidence.report import evidence_context, local_phone_report, select_evidence_for_llm
from kudo_agent.evidence.review import prioritize_observations, review_evidence
from kudo_agent.integrations.cli import _parse_phone_option
from kudo_agent.research_agent.planner import identifier_in_goal
from kudo_agent.research_agent.workflow import Workflow
from kudo_agent.research_core.browser import browser_status, should_use_browser_fallback
from kudo_agent.research_core.collectors import (
    Collectors,
    classify_profile_page,
    extract_profile_fields,
    phone_metadata,
)
from kudo_agent.research_core.email import EmailCollector
from kudo_agent.research_core.email_sites import (
    email_capabilities,
    email_priority_key,
    email_signal_tier,
)
from kudo_agent.research_core.http import HttpExecutor, redact_url
from kudo_agent.research_core.models import (
    Action,
    ActionPlan,
    Artifact,
    Budget,
    BudgetStop,
    Evidence,
    Identifier,
    PlannedAction,
    RequestSpec,
    ResearchRequest,
    RunStatus,
    SiteProtocolError,
    canonical_url,
    digest,
    timestamp,
)
from kudo_agent.research_core.phone import ovh_lookup
from kudo_agent.research_core.search import build_phone_queries
from kudo_agent.upstream import maigret, sherlock


def _save_http_artifact(store, run_id: str, spec: RequestSpec, body: bytes,
                        *, status: int = 200, content_type: str = "text/html; charset=utf-8",
                        final_url: str | None = None) -> Artifact:
    key = digest(spec.model_dump(mode="json"))
    artifact = Artifact(
        artifact_id=key, request_key=key, method=spec.method, url=spec.url,
        final_url=final_url or spec.url, status_code=status,
        headers={"content-type": content_type}, observed_at=timestamp(),
        sha256=hashlib.sha256(body).hexdigest(), body_path=f"artifacts/{key}.bin",
        encoding="utf-8",
    )
    store.save_artifact(run_id, artifact, body)
    return artifact


def test_generic_404_never_false_positives_on_message_rules(catalog):
    generic_404 = "<html><head><title>404 Not Found</title></head><body><h1>Not Found</h1></body></html>"
    for site in catalog._supported_sites:
        for rule in site.rules:
            if rule.unsupported:
                continue
            if rule.origin in {"maigret", "kudo_cn"}:
                result = maigret.process_site_result(rule.rule_id, rule.data, "alice", generic_404, 404)
            else:
                result = sherlock.evaluate(rule.rule_id, rule.data, generic_404, 404)
            assert result.state != "detected", f"{rule.rule_id} 在通用 HTTP 404 页面上误报为 detected"


def test_maigret_engine_dict_merge_preserves_site_override_and_soft_404():
    engine = maigret.MaigretEngine("XenForo", {
        "site": {
            "checkType": "message",
            "headers": {"X-Test": "engine", "Accept": "text/html"},
            "absenceStrs": ["The specified member cannot be found."],
            "presenseStrs": ["memberHeader-content"],
        },
    })
    site = maigret.MaigretSite("example", {
        "url": "https://example.com/members/{username}",
        "checkType": "status_code",
        "headers": {"X-Test": "site"},
    }, engine)
    assert site.data["headers"] == {"X-Test": "site", "Accept": "text/html"}
    # HTTP 404 不应触发正反冲突，必须直接判为 not_detected。
    not_found = maigret.process_site_result(
        "maigret:example@test", site.data, "alice",
        "memberHeader-content The specified member cannot be found.", 404,
    )
    assert not_found.state == "not_detected"
    # HTTP 200 但命中明确缺省标记且无正向标记，应判为 not_detected 避免软 404 误报。
    soft_404 = maigret.process_site_result(
        "maigret:example@test", site.data, "alice",
        "<html><body>The specified member cannot be found.</body></html>", 200,
    )
    assert soft_404.state == "not_detected"


def test_all_supported_site_profile_urls_are_canonical(catalog):
    for username in ("alice", "Alice"):
        for site in catalog._supported_sites:
            primary = next((r for r in site.rules if not r.unsupported), site.rules[0])
            url = primary.profile_url(username)
            assert url == canonical_url(url), f"{site.name} ({username}) 生成非规范 URL: {url}"


def test_catalog_host_index_matches_with_and_without_www(catalog):
    direct = catalog.match_profile_url("https://github.com/sherlock-project")
    with_www = catalog.match_profile_url("https://www.github.com/sherlock-project")
    assert any(site.name == "GitHub" and handle == "sherlock-project" for site, handle in direct)
    assert any(site.name == "GitHub" and handle == "sherlock-project" for site, handle in with_www)


def test_profile_page_classifier_distinguishes_walls_shells_and_soft_404():
    state, _, kind = classify_profile_page(
        "https://www.zhihu.com/people/example", "https://www.zhihu.com/signin?next=%2Fpeople%2Fexample",
        "知乎 - 有问题，就会有答案", "请登录", ["example"],
    )
    assert (state, kind) == ("blocked", "login_wall")

    state, _, kind = classify_profile_page(
        "https://x.com/example", "https://x.com/example",
        "X", "JavaScript is not available. Please enable JavaScript.", ["example"],
    )
    assert (state, kind) == ("blocked", "js_shell")

    state, _, kind = classify_profile_page(
        "https://example.com/u/missing", "https://example.com/u/missing",
        "404 - 页面不存在", "抱歉，您访问的页面不存在。", ["missing"],
    )
    assert (state, kind) == ("not_detected", "soft_404")

    assert classify_profile_page(
        "https://github.com/sherlock-project", "https://github.com/sherlock-project",
        "Sherlock Project · GitHub", "Hunt down social media accounts by username", ["sherlock-project"],
    ) is None


def test_extract_profile_fields_parses_domestic_url_og_and_json_ld():
    html = """
    <html lang="zh-CN"><head>
      <title>开源中国 - 哔哩哔哩</title>
      <meta property="og:title" content="开源中国官方号">
      <meta property="og:description" content="分享开源资讯与项目动态">
      <script type="application/ld+json">
        {"@type": "ProfilePage", "mainEntity": {"@type": "Person", "name": "开源中国",
         "sameAs": ["https://github.com/oschina", "https://gitee.com/oschina"]}}
      </script>
    </head><body></body></html>
    """
    soup = BeautifulSoup(html, "html.parser")
    fields, links = extract_profile_fields("https://space.bilibili.com/12345678", soup, {"title": "开源中国 - 哔哩哔哩"})
    assert fields["platform"] == "哔哩哔哩"
    assert fields["platform_id"] == "12345678"
    assert fields["display_name"] == "开源中国"
    assert fields["bio"] == "分享开源资讯与项目动态"
    assert links == {"https://github.com/oschina", "https://gitee.com/oschina"}


def test_discover_filters_nav_paths_uses_extracted_and_merges_parents(store, catalog):
    request = ResearchRequest(
        goal="核查关联资料",
        identifiers=[Identifier(kind="username", value="sherlock-project")],
        sites=["GitHub", "Gitee"],
    )
    run_id = store.create(request, catalog.version)
    a1 = Action(capability="profile", value="https://github.com/sherlock-project", depth=0)
    a2 = Action(capability="profile", value="https://gitee.com/sherlock-project", depth=0)
    store.add_actions(run_id, [a1, a2])
    art1 = _save_http_artifact(store, run_id, RequestSpec(url=a1.value), b"<html></html>")
    art2 = _save_http_artifact(store, run_id, RequestSpec(url=a2.value), b"<html></html>")
    ev1 = Evidence(
        evidence_id=digest(["ev1"]), action_id=a1.key, kind="profile", subject=a1.value,
        source_url=a1.value, observed_at=timestamp(), state="detected", summary="GitHub 主页",
        artifact_ids=[art1.artifact_id],
        attributes={
            "links": [
                "https://github.com/login",
                "https://github.com/sponsors",
                "https://github.com/features",
                "https://github.com/about",
                "https://www.github.com/real-maintainer",
                "https://github.com/sherlock-project",
            ],
            "extracted": {"username": "secondary-handle", "github": "https://github.com/real-maintainer"},
        },
    )
    ev2 = Evidence(
        evidence_id=digest(["ev2"]), action_id=a2.key, kind="profile", subject=a2.value,
        source_url=a2.value, observed_at=timestamp(), state="detected", summary="Gitee 主页",
        artifact_ids=[art2.artifact_id],
        attributes={"links": ["https://github.com/real-maintainer"]},
    )
    store.finish_action(run_id, a1.key, [ev1])
    store.finish_action(run_id, a2.key, [ev2])

    http = HttpExecutor(store, run_id, request.budget)
    workflow = Workflow(store, catalog, None, Collectors(catalog, store, run_id, http))
    workflow.discover(run_id)

    pending = store.actions(run_id, "pending")
    profile_urls = {row["payload"]["value"] for row in pending if row["payload"]["capability"] == "profile"}
    usernames = {row["payload"]["value"] for row in pending if row["payload"]["capability"] == "username"}
    assert "https://github.com/login" not in profile_urls
    assert "https://github.com/sponsors" not in profile_urls
    assert "https://github.com/features" not in profile_urls
    assert "https://www.github.com/real-maintainer" in profile_urls
    assert "https://github.com/real-maintainer" in profile_urls
    assert {"real-maintainer", "secondary-handle"} <= usernames
    assert "login" not in usernames and "sponsors" not in usernames
    # 同一目标动作被两条证据发现时，父证据应合并而非丢弃。
    shared = [row for row in pending if row["payload"]["capability"] == "username"
              and row["payload"]["value"] == "real-maintainer"]
    assert shared
    assert set(shared[0]["payload"]["parent_evidence"]) == {ev1.evidence_id, ev2.evidence_id}


async def test_duolingo_extracts_public_profile_and_discover_enqueues_it(store, catalog):
    request = ResearchRequest(
        goal="核查邮箱公开资料",
        identifiers=[Identifier(kind="email", value="demo@example.com")],
        email_sites=["duolingo"],
    )
    run_id = store.create(request, catalog.version)
    action = Action(capability="email", value="demo@example.com", site="duolingo")
    store.add_actions(run_id, [action])
    http = HttpExecutor(store, run_id, request.budget)
    collector = EmailCollector(http, "duolingo", "demo@example.com", action.key)
    spec = RequestSpec(
        url="https://www.duolingo.com/2017-06-30/users",
        params={"email": "demo@example.com"},
        identity_scope=collector.scope,
        account_request=True,
    )
    body = json.dumps({"users": [{
        "id": 42, "username": "duo_tester", "name": "Duo Tester",
        "picture": "//simg-ssl.duolingo.com/avatars/42/test",
        "learningLanguage": "ja", "fromLanguage": "en",
    }]}).encode()
    _save_http_artifact(store, run_id, spec, body, content_type="application/json")
    try:
        obs = await collector.duolingo()
        assert obs.state == "detected"
        assert obs.attributes["username"] == "duo_tester"
        assert obs.attributes["display_name"] == "Duo Tester"
        assert obs.attributes["profile_url"] == "https://www.duolingo.com/profile/duo_tester"
        assert obs.attributes["avatar_url"] == "https://simg-ssl.duolingo.com/avatars/42/test"
        collectors = Collectors(catalog, store, run_id, http)
        ev = collectors.item(action, "email", obs.state, obs.summary, obs.source, obs.artifacts,
                             attributes=obs.attributes)
        store.finish_action(run_id, action.key, [ev])
        Workflow(store, catalog, None, collectors).discover(run_id)
        pending = store.actions(run_id, "pending")
        assert any(row["payload"]["capability"] == "profile"
                   and row["payload"]["value"] == "https://www.duolingo.com/profile/duo_tester"
                   for row in pending)
    finally:
        await http.close()


async def test_single_site_protocol_error_is_isolated_from_siblings(store, catalog):
    example = phonenumbers.format_number(phonenumbers.example_number("CH"), phonenumbers.PhoneNumberFormat.E164)
    request = ResearchRequest(
        goal="测试单站协议解析故障隔离",
        identifiers=[Identifier(kind="phone", value=example), Identifier(kind="ip", value="1.1.1.1")],
    )
    run_id = store.create(request, catalog.version)
    phone_action = Action(capability="phone", value=example)
    ip_action = Action(capability="ip", value="1.1.1.1")
    store.add_actions(run_id, [phone_action, ip_action])
    # 为 ipwho.is 预先缓存一份畸形 HTML 响应，触发 SiteProtocolError。
    _save_http_artifact(store, run_id, RequestSpec(url="https://ipwho.is/1.1.1.1"), b"<html>gateway error</html>")
    http = HttpExecutor(store, run_id, request.budget)
    try:
        collectors = Collectors(catalog, store, run_id, http)
        with pytest.raises(SiteProtocolError):
            await collectors.ip(ip_action)
        workflow = Workflow(store, catalog, None, collectors)
        # 手动设置 _planner 非空占位检查不介入，仅测试 collect 的异常隔离。
        workflow._planner = object()
        await workflow.collect({"run_id": run_id, "round": 0, "selected": [phone_action.key, ip_action.key], "stop_reason": ""})
        statuses = {row["id"]: row["status"] for row in store.actions(run_id)}
        assert statuses[phone_action.key] == "completed"
        assert statuses[ip_action.key] == "failed"
        cov = store.coverage(run_id)
        assert cov == {"planned": 2, "checked": 1, "failed": 1, "blocked": 0, "remaining": 0, "complete": True}
        assert len(store.failed_queries(run_id)) == 1
    finally:
        await http.close()


def test_identifier_in_goal_accepts_normalized_inputs_and_rejects_hallucinations():
    assert identifier_in_goal(Identifier(kind="profile", value="https://github.com/Alice"),
                              "请核查 https://GitHub.com/Alice 的公开资料")
    assert identifier_in_goal(Identifier(kind="profile", value="https://example.com/"),
                              "检查 https://example.com 站点")
    assert identifier_in_goal(Identifier(kind="email", value="User@example.com"),
                              "查询 User@Example.COM 的注册情况")
    assert identifier_in_goal(Identifier(kind="phone", value="+41446681800"),
                              "核查 +41 44 668 18 00 的号段")
    assert not identifier_in_goal(Identifier(kind="username", value="invented"),
                                  "请核查 sherlock-project 的公开资料")
    assert not identifier_in_goal(Identifier(kind="profile", value="https://github.com/other"),
                                  "请核查 https://github.com/sherlock-project")


def test_llm_context_and_report_prioritization_preserve_early_detections():
    items = []
    # 先放 3 条早期高价值发现，再追加 150 条末尾未命中噪声。
    for idx in range(3):
        items.append(Evidence(
            evidence_id=digest(["hit", idx]), action_id=digest(["act-hit", idx]),
            kind="profile", subject=f"https://example.com/u{idx}",
            source_url=f"https://example.com/u{idx}", observed_at=timestamp(),
            state="detected", summary=f"发现主页 {idx}", artifact_ids=[],
            attributes={"title": f"用户 {idx}", "extracted": {"fullname": f"Name {idx}"}},
        ))
    for idx in range(150):
        items.append(Evidence(
            evidence_id=digest(["miss", idx]), action_id=digest(["act-miss", idx]),
            kind="account", subject="alice", source_url=f"https://site{idx}.example/alice",
            observed_at=timestamp(), state="not_detected", summary=f"Site{idx}：not_detected",
            artifact_ids=[], attributes={"site": f"Site{idx}"},
        ))
    selected_ctx, summary = select_evidence_for_llm(items, limit=100)
    assert summary["total"] == 153
    assert summary["by_kind_state"]["profile:detected"] == 3
    selected_ids = {entry["evidence_id"] for entry in selected_ctx}
    assert {items[0].evidence_id, items[1].evidence_id, items[2].evidence_id} <= selected_ids
    assert selected_ctx[0]["attributes"]["extracted"] == {"fullname": "Name 0"}
    assert evidence_context([items[0]])[0]["attributes"]["extracted"] == {"fullname": "Name 0"}

    review = review_evidence(items)
    offered, summary_claims = prioritize_observations(items, review)
    assert offered == [items[0].evidence_id, items[1].evidence_id, items[2].evidence_id]
    assert len(summary_claims) == 1
    assert "150" in summary_claims[0].text


async def test_interleaved_planning_triggers_after_first_catalog_batch(store, catalog):
    request = ResearchRequest(
        goal="核查用户主页",
        identifiers=[Identifier(kind="username", value="sherlock-project")],
        budget=Budget(max_sites=120, max_depth=1, max_rounds=4),
    )
    run_id = store.create(request, catalog.version)
    actions = [Action(capability="username", value="sherlock-project", site=s.site_id, depth=0)
               for s in catalog.select([], 120)]
    store.add_actions(run_id, actions)
    # 模拟第 0 批目录查询已完成，并发现 1 个待读取主页（depth=1）。
    for act in actions[:50]:
        store.action_status(run_id, act.key, "completed")
    store.save_decision(run_id, 0, ActionPlan(
        source="catalog", stop_reason="",
        actions=[PlannedAction(action_id=actions[0].key, question="q", reason="r", evidence_ids=[])],
    ).model_dump())
    followup = Action(capability="profile", value="https://gitee.com/sherlock-project", depth=1)
    store.add_actions(run_id, [followup])

    captured = {}

    class StubPlanner:
        async def plan(self, context):
            captured.update(context)
            return ActionPlan(
                actions=[PlannedAction(action_id=followup.key, question="核查已发现主页", reason="优先读取", evidence_ids=[])],
                stop_reason="",
            )

    http = HttpExecutor(store, run_id, request.budget)
    try:
        wf = Workflow(store, catalog, StubPlanner(), Collectors(catalog, store, run_id, http))
        decision = await wf.plan({"run_id": run_id, "round": 1, "selected": [], "stop_reason": ""})
        assert decision["selected"] == [followup.key]
        assert captured["initial_remaining"] == 70
        assert captured["candidates"][0]["capability"] == "profile"
    finally:
        await http.close()


def test_cli_phone_option_accepts_cn_mobile_and_e164():
    mobile = phonenumbers.example_number_for_type("CN", phonenumbers.PhoneNumberType.MOBILE)
    e164 = phonenumbers.format_number(mobile, phonenumbers.PhoneNumberFormat.E164)
    assert _parse_phone_option(str(mobile.national_number)).value == e164
    assert _parse_phone_option(f"86 {mobile.national_number}").value == e164
    assert _parse_phone_option(e164).value == e164
    with pytest.raises(ValueError, match="电话号码"):
        _parse_phone_option("not-a-phone")


async def test_partial_username_run_can_extend_budget(tmp_path):
    async with Application(Settings(data_dir=tmp_path)) as app:
        request = ResearchRequest(
            goal="核查用户名", identifiers=[Identifier(kind="username", value="sherlock-project")],
            sites=["GitHub"], budget=Budget(run_timeout=10, max_requests=1),
        )
        run_id = app.store.create(request, app.catalog.version)
        app.store.update(run_id, status=RunStatus.PARTIAL, stop_reason=BudgetStop.TIME.value, elapsed=10)
        assert app.get_status(run_id)["can_extend_budget"] is True


def test_updated_maigret_snapshot_has_zero_engine_override_risks():
    assert maigret.COMMIT == "d75615d72e2d4e10187ff5a93df7dae536132fbb"
    db = json.loads(files("kudo_agent.upstream").joinpath("data/maigret.json").read_text(encoding="utf-8"))
    engines = db["engines"]
    risky = [
        name for name, info in db["sites"].items()
        if info.get("engine") in engines
        and "checkType" in info
        and "checkType" in engines[info["engine"]].get("site", {})
        and info["checkType"] != engines[info["engine"]]["site"]["checkType"]
        and not info.get("presenseStrs") and not info.get("absenceStrs")
    ]
    assert risky == []


async def test_email_signal_tiers_prioritize_high_value_and_sort_hits_first(store, catalog):
    assert email_signal_tier("gitee") == "high"
    assert email_signal_tier("microsoft") == "high"
    assert email_signal_tier("gravatar") == "high"
    assert email_signal_tier("duolingo") == "high"
    assert email_signal_tier("python") == "low"
    assert email_signal_tier("trae") == "low"
    caps = {item["site"]: item for item in email_capabilities()}
    assert caps["gitee"]["tier_label"] == "高价值·可判定/含资料"

    request = ResearchRequest(goal="邮箱优先级测试", identifiers=[Identifier(kind="email", value="demo@example.com")])
    run_id = store.create(request, catalog.version)
    http = HttpExecutor(store, run_id, request.budget)
    try:
        wf = Workflow(store, catalog, None, Collectors(catalog, store, run_id, http))
        await wf.seed({"run_id": run_id})
    finally:
        await http.close()
    ordered_sites = [row["payload"]["site"] for row in store.actions(run_id)]
    # 高价值国内和国际主站必须排在常隐藏占用的社区论坛之前。
    assert ordered_sites.index("gitee") < ordered_sites.index("microsoft") < ordered_sites.index("trae")
    assert ordered_sites.index("duolingo") < ordered_sites.index("python")

    # 证据浏览页应把命中且含公开主页的邮箱结果排在最前面。
    e_unknown = Evidence(
        evidence_id=digest(["e1"]), action_id=digest(["a1"]), kind="email", subject="demo@example.com",
        source_url="https://discuss.python.org/u/check_email.json", observed_at=timestamp(),
        state="unknown", summary="Python：未知", artifact_ids=[], attributes={"provider": "python"},
    )
    e_detected = Evidence(
        evidence_id=digest(["e2"]), action_id=digest(["a2"]), kind="email", subject="demo@example.com",
        source_url="https://gitee.com/check_oversea_email", observed_at=timestamp(),
        state="detected", summary="Gitee：发现记录", artifact_ids=[], attributes={"provider": "gitee"},
    )
    e_profile = Evidence(
        evidence_id=digest(["e3"]), action_id=digest(["a3"]), kind="email", subject="demo@example.com",
        source_url="https://www.duolingo.com/2017-06-30/users", observed_at=timestamp(),
        state="detected", summary="Duolingo：发现资料", artifact_ids=[],
        attributes={"provider": "duolingo", "profile_url": "https://www.duolingo.com/profile/duo"},
    )
    store.finish_action(run_id, e_unknown.action_id, [e_unknown])
    store.finish_action(run_id, e_detected.action_id, [e_detected])
    store.finish_action(run_id, e_profile.action_id, [e_profile])
    page = evidence_page(store.db, run_id, 0, 10, "email", "", "")
    assert [item["evidence_id"] for item in page["items"]] == [
        e_profile.evidence_id, e_detected.evidence_id, e_unknown.evidence_id,
    ]


def test_redact_url_strips_sensitive_query_params():
    assert redact_url("https://serpapi.com/search.json?engine=baidu&api_key=SECRET123&q=test") == (
        "https://serpapi.com/search.json?engine=baidu&api_key=%5Bredacted%5D&q=test"
    )
    assert redact_url("https://apilayer.net/api/validate?access_key=TOPSECRET&number=8613800138000") == (
        "https://apilayer.net/api/validate?access_key=%5Bredacted%5D&number=8613800138000"
    )
    assert redact_url("https://gitee.com/oschina") == "https://gitee.com/oschina"


async def test_phone_search_and_page_verification_closed_loop(store, catalog):
    mobile = phonenumbers.example_number_for_type("CN", phonenumbers.PhoneNumberType.MOBILE)
    e164 = phonenumbers.format_number(mobile, phonenumbers.PhoneNumberFormat.E164)
    national = str(mobile.national_number)
    meta = phone_metadata(e164)
    queries = build_phone_queries(meta)
    assert any(q.category == "exact_number" for q in queries)
    assert any(q.category == "domain_scoped_search" and "site:zhihu.com" in q.query for q in queries)

    settings = Settings(
        data_dir=store.root,
        serpapi_api_key="test-serp-secret",
        numverify_api_key="test-numverify-secret",
        phone_ovh_enabled=True,
    )
    request = ResearchRequest(goal="号码自动公开搜索与来源页核验", identifiers=[Identifier(kind="phone", value=e164)])
    run_id = store.create(request, catalog.version)
    http = HttpExecutor(store, run_id, request.budget)

    # 中国号码 OVH 直接不适用且零网络请求。
    ovh_record, ovh_arts = await ovh_lookup(http, e164)
    assert ovh_record["status"] == "not_applicable" and ovh_arts == []

    # 预存与真实 SerpApi / Numverify / 命中页协议一致的 Artifact 验证完整闭环。
    hit_url = "https://example.org/contact"
    _save_http_artifact(
        store, run_id,
        RequestSpec(
            url="https://apilayer.net/api/validate",
            params={"access_key": "test-numverify-secret", "number": e164.lstrip("+"), "format": "1"},
            headers={"Accept": "application/json"},
        ),
        json.dumps({"valid": True, "country_code": "CN", "country_name": "China",
                    "location": "Beijing", "carrier": "China Mobile", "line_type": "mobile"}).encode(),
        content_type="application/json",
    )
    for idx, q in enumerate(queries):
        payload = {"organic_results": [{"position": 1, "title": "机构公开联系方式", "snippet": f"联系电话 {national}", "link": hit_url}]} if idx == 0 else {"error": "Baidu hasn't returned any results for this query."}
        _save_http_artifact(
            store, run_id,
            RequestSpec(
                url="https://serpapi.com/search.json",
                params={"engine": "baidu", "q": q.query, "rn": "10", "api_key": "test-serp-secret"},
                headers={"Accept": "application/json"},
            ),
            json.dumps(payload, ensure_ascii=False).encode(),
            content_type="application/json",
        )
    _save_http_artifact(
        store, run_id,
        RequestSpec(url=hit_url),
        f"<html><head><title>联系我们</title></head><body><main>官方服务电话：{national}</main></body></html>".encode(),
    )

    try:
        collectors = Collectors(catalog, store, run_id, http, settings=settings)
        wf = Workflow(store, catalog, None, collectors)
        state = {"run_id": run_id, **await wf.seed({"run_id": run_id})}
        # Round 0: 执行 phone 动作（含搜索与 Numverify/OVH）
        state.update(await wf.plan(state))
        state.update(await wf.collect(state))
        # discover 应自动把命中的公开网页加入待核验队列
        pending = store.actions(run_id, "pending")
        assert len(pending) == 1 and pending[0]["payload"]["capability"] == "profile"
        assert pending[0]["payload"]["value"] == hit_url
        # Round 1: 无模型也能自动核验搜索命中页中的精确号码匹配
        state.update(await wf.plan(state))
        state.update(await wf.collect(state))
        items = store.evidence(run_id)
        phone_ev = next(i for i in items if i.kind == "phone")
        profile_ev = next(i for i in items if i.kind == "profile")
        assert len(phone_ev.attributes["search_hits"]) == 1
        assert any(entry["provider"] == "numverify" and entry["carrier"] == "China Mobile"
                   for entry in phone_ev.attributes["external_lookups"])
        assert any(entry["provider"] == "ovh" and entry["status"] == "not_applicable"
                   for entry in phone_ev.attributes["external_lookups"])
        assert len(profile_ev.attributes["phone_mentions"]) == 1
        assert any(r.kind == "mentions_identifier" for r in profile_ev.relations)
        draft = local_phone_report(items)
        joined = "\n".join(c.text for c in draft.claims)
        assert "公开搜索" in joined and "Numverify" in joined and "精确匹配目标号码" in joined
        assert "搜索建议尚未执行" not in joined
    finally:
        await http.close()


def test_browser_fallback_policy_and_status_probe():
    info = browser_status()
    assert isinstance(info["playwright_installed"], bool)
    assert isinstance(info["ocr_ready"], bool)
    assert should_use_browser_fallback("https://x.com/alice", "js_shell", "Please enable JavaScript")
    assert should_use_browser_fallback("https://www.douyin.com/user/MS4wLjAB", "profile", "")
    assert not should_use_browser_fallback("https://github.com/sherlock-project", "profile", "x" * 500)
    assert not should_use_browser_fallback("https://www.douyin.com/user/missing", "soft_404", "")


def test_chinese_social_sites_added_and_spam_domains_excluded(catalog):
    supported_names = {site.name for site in catalog.select([])}
    for spam in ("baijiale234.com", "baijiale678.com", "bocai456.com", "wangdupingtai.com", "taiguyule.com"):
        assert spam not in supported_names, f"垃圾/博彩站点 {spam} 不应保留在已适配目录中"
    expected_cn_social = {
        "Afdian", "LOFTER", "sspai", "Jianshu", "Huya", "Douyu", "Douban Site",
        "Coolapk", "AcFun", "Duitang", "ZCOOL", "MissEvan", "Ximalaya", "Huxiu",
    }
    top30 = [site.name for site in catalog.select([], 30)]
    assert expected_cn_social <= set(top30)
    for alias, expected in (("爱发电", "Afdian"), ("乐乎", "LOFTER"), ("少数派", "sspai"),
                            ("酷安", "Coolapk"), ("A站", "AcFun"), ("站酷", "ZCOOL"), ("猫耳FM", "MissEvan")):
        assert any(site.name == expected for site in catalog.sites.values() if site.matches(alias))
    # 数字 UID 站点不得把英文用户名当作合法查询。
    coolapk = catalog.select(["Coolapk"])[0]
    assert coolapk.rules[0].valid_username("10002")
    assert not coolapk.rules[0].valid_username("english_handle")
    # B站空空间应识别为 soft_404。
    state, _, kind = classify_profile_page(
        "https://space.bilibili.com/999999999999", "https://space.bilibili.com/999999999999",
        "的个人空间-个人主页-哔哩哔哩视频", "", ["999999999999"],
    )
    assert (state, kind) == ("not_detected", "soft_404")


def test_cn_phone_metadata_and_queries_cover_mainstream_chinese_social_sites():
    mobile = phonenumbers.example_number_for_type("CN", phonenumbers.PhoneNumberType.MOBILE)
    e164 = phonenumbers.format_number(mobile, phonenumbers.PhoneNumberFormat.E164)
    meta = phone_metadata(e164)
    platforms = {item["platform"] for item in meta["social_search_suggestions"]}
    assert {"小红书", "抖音", "快手", "微博", "微信公众文章（搜狗微信）", "知乎", "哔哩哔哩", "豆瓣", "百度贴吧", "虎扑"} <= platforms
    queries = build_phone_queries(meta)
    domain_queries = [q.query for q in queries if q.category == "domain_scoped_search"]
    assert len(domain_queries) == 4
    assert any("xiaohongshu.com" in q and "douyin.com" in q for q in domain_queries)
    assert any("weibo.com" in q and "zhihu.com" in q for q in domain_queries)


def test_new_chinese_lifestyle_email_communities_prioritized_over_hardware_forums():
    assert email_signal_tier("flyert") == "high"
    assert email_signal_tier("pinggu") == "high"
    assert email_priority_key("flyert") < email_priority_key("21ic")
    assert email_priority_key("pinggu") < email_priority_key("elecfans")


