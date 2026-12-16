import asyncio
import logging
from typing import NotRequired, TypedDict

from langgraph.graph import END, START, StateGraph

from kudo_agent.evidence.report import select_evidence_for_llm
from kudo_agent.evidence.store import Store
from kudo_agent.research_agent.planner import Planner
from kudo_agent.research_agent.reporting import generate_report
from kudo_agent.research_core.catalog import Catalog
from kudo_agent.research_core.collectors import Collectors
from kudo_agent.research_core.email_sites import email_priority_key
from kudo_agent.research_core.http import QueryConnectionError, QueryTargetBlocked
from kudo_agent.research_core.models import (
    EMAIL_SITES,
    Action,
    ActionPlan,
    BudgetStop,
    Identifier,
    PlannedAction,
    RequestBudgetExceeded,
    ResearchRequest,
    RunStatus,
    SiteProtocolError,
    canonical_url,
)
from kudo_agent.research_core.scope import resolve_sites
from kudo_agent.upstream.maigret import is_plausible_username

logger = logging.getLogger(__name__)

# 常见站点功能路径，避免从主页链接中把通用入口误识别为用户名。
NON_USERNAME_PATHS = frozenset({
    "404", "500", "about", "account", "accounts", "actions", "api", "app", "apps", "assets",
    "auth", "blog", "bookmarks", "careers", "cdn-cgi", "channel", "codespaces", "collections",
    "community", "compose", "contact", "cookies", "copilot", "customer-stories", "direct",
    "discover", "docs", "download", "downloads", "enterprise", "events", "explore", "faq",
    "features", "feed", "forum", "forums", "hashtag", "help", "home", "i", "index", "intent",
    "issues", "jobs", "join", "legal", "lists", "login", "logout", "marketplace", "messages",
    "mobile", "new", "news", "notifications", "oauth", "orgs", "p", "packages", "password_reset",
    "people", "platform", "playlist", "press", "pricing", "privacy", "profile", "profiles",
    "pulls", "readme", "reel", "register", "resources", "rules", "search", "security", "session",
    "sessions", "settings", "share", "shorts", "signin", "signup", "site", "solutions",
    "sponsors", "static", "status", "stories", "support", "team", "terms", "topics", "tos",
    "trending", "user", "users", "watch", "why-github",
})
EXTRACTED_HANDLE_KEYS = ("username", "github", "twitter", "telegram", "instagram", "reddit", "vk", "gitlab")
MAX_SECONDARY_HANDLES_PER_PAGE = 5
MAX_SECONDARY_SITES_PER_HANDLE = 30


class State(TypedDict):
    run_id: str
    round: int
    selected: list[str]
    stop_reason: str
    budget_exhausted: NotRequired[bool]


class Workflow:
    def __init__(self, store: Store, catalog: Catalog, planner: Planner | None, collectors: Collectors):
        self.store, self.catalog, self._planner, self.collectors = store, catalog, planner, collectors

    @property
    def planner(self) -> Planner:
        if self._planner is None:
            raise RuntimeError("本机号码研究无法发起模型调用")
        return self._planner

    def request(self, run_id: str) -> ResearchRequest:
        return ResearchRequest.model_validate(self.store.run(run_id)["request"])

    def initial_priority(self, action: Action, explicit_sites: bool, explicit_emails: bool = False) -> tuple[int, int, int]:
        if action.capability == "username":
            if explicit_sites:
                return (1, 0, 0)
            return (1, 0 if self.catalog.sites[action.site].region == "CN" else 1, 0)
        if action.capability == "email":
            if explicit_emails:
                return (1, 0, 0)
            group, order = email_priority_key(action.site)
            return (1, group, order)
        return (0, 0, 0)

    async def seed(self, state: State):
        run_id = state["run_id"]
        request = self.request(run_id)
        if not request.identifiers:
            identifiers = await self.planner.extract_input(request.goal)
            request = ResearchRequest.model_validate(request.model_dump() | {"identifiers": identifiers})
            self.store.update(run_id, request=request.model_dump_json())
        scope = resolve_sites(self.catalog, request)
        actions = []
        for identifier in request.identifiers:
            if identifier.kind == "username":
                actions += [Action(capability="username", value=identifier.value, site=s.site_id) for s in scope.usernames]
            elif identifier.kind == "email":
                actions += [Action(capability="email", value=identifier.value, site=s) for s in scope.emails]
            else:
                actions.append(Action(capability=identifier.kind, value=identifier.value))
        explicit_emails = bool(request.email_sites) and tuple(request.email_sites) != EMAIL_SITES
        self.store.add_actions(run_id, sorted(
            actions, key=lambda action: self.initial_priority(action, bool(request.sites), explicit_emails)
        ))
        return {"round": state.get("round", 0), "selected": [], "stop_reason": "", "budget_exhausted": False}

    async def plan(self, state: State):
        run_id, number = state["run_id"], state["round"]
        request = self.request(run_id)
        pending = self.store.actions(run_id, "pending")
        if not pending:
            reason = "已完成本机号码资料核查" if self._planner is None else "没有可执行的新线索"
            return {"selected": [], "stop_reason": reason}
        saved = self.store.decision(run_id, number)
        attempts = self.store.model_usage(run_id)["planning_attempts"]
        if self.store.run(run_id)["request_count"] >= request.budget.max_requests:
            return {"selected": [], "stop_reason": BudgetStop.REQUESTS.value, "budget_exhausted": True}
        # 大范围目录扫描时分批执行初始查询，同时按间隔穿插关联规划，避免等全部站点跑完才核查已发现主页。
        initial = [row for row in pending if row["payload"]["depth"] == 0][:50]
        followups = [row for row in pending if row["payload"]["depth"] > 0]
        profile_followups = [row for row in followups if row["payload"]["capability"] == "profile"]
        decisions = self.store.decisions(run_id)
        catalog_batches = sum(1 for d in decisions if d.get("source") == "catalog")
        last_source = decisions[-1].get("source", "model") if decisions else ""
        should_interleave = (
            bool(initial) and bool(profile_followups) and self._planner is not None
            and attempts < request.budget.max_rounds and last_source == "catalog"
            and (catalog_batches == 1 or catalog_batches % 4 == 0)
        )
        if not saved and initial and not should_interleave:
            plan = ActionPlan(source="catalog", stop_reason="", actions=[PlannedAction(
                action_id=row["id"], question=f"核查 {row['payload']['value']} 的公开记录",
                reason="读取本机号码分配规则" if row["payload"]["capability"] == "phone" else
                       "执行初始范围内的查询，保存站点响应与检测结果",
                evidence_ids=[],
            ) for row in initial])
            self.store.save_decision(run_id, number, plan.model_dump())
            return {"selected": [action.action_id for action in plan.actions], "stop_reason": ""}
        # 纯号码研究在配置了公开搜索提供方时，无需模型也可直接核验搜索命中的公开页面。
        if not saved and self._planner is None:
            phone_pages = [row for row in followups if row["payload"]["capability"] == "profile"][:10]
            if not phone_pages:
                return {"selected": [], "stop_reason": "已完成号码资料与公开搜索核查"}
            plan = ActionPlan(source="catalog", stop_reason="", actions=[PlannedAction(
                action_id=row["id"], question=f"核查公开搜索命中页面 {row['payload']['value']} 是否包含目标号码",
                reason="依据公开搜索命中链接读取来源页并执行精确号码匹配",
                evidence_ids=row["payload"].get("parent_evidence", []),
            ) for row in phone_pages])
            self.store.save_decision(run_id, number, plan.model_dump())
            return {"selected": [action.action_id for action in plan.actions], "stop_reason": ""}
        if not saved and attempts >= request.budget.max_rounds:
            return {"selected": [], "stop_reason": BudgetStop.PLANNING.value, "budget_exhausted": True}
        items = self.store.evidence(run_id)
        # 候选按主页核验优先、浅层优先排序；证据按高信号优先筛选，避免末尾未命中记录淹没早期发现。
        pool = followups if (initial and followups) else pending
        ranked_pool = sorted(
            pool,
            key=lambda row: (
                0 if row["payload"]["capability"] == "profile" else 1,
                row["payload"]["depth"],
                -len(row["payload"].get("parent_evidence", [])),
            ),
        )
        offered = ranked_pool[:100]
        selected_evidence, evidence_summary = select_evidence_for_llm(items, limit=100)
        initial_remaining = sum(1 for row in pending if row["payload"]["depth"] == 0)
        plan = ActionPlan.model_validate(saved) if saved else await self.planner.plan({
            "goal": request.goal, "round": number, "budget": request.budget.model_dump(),
            "requests_used": self.store.run(run_id)["request_count"],
            "initial_remaining": initial_remaining,
            "candidate_count": len(pool),
            "candidates": [{"action_id": r["id"], **r["payload"]} for r in offered],
            "evidence_summary": evidence_summary,
            "evidence": selected_evidence,
        })
        eligible = {r["id"] for r in (self.store.actions(run_id) if saved else offered)}
        known = {item.evidence_id for item in items}
        for chosen in plan.actions:
            if chosen.action_id not in eligible or set(chosen.evidence_ids) - known:
                raise ValueError("模型选择了范围之外的动作或证据")
        self.store.save_decision(run_id, number, plan.model_dump())
        # 若初始范围尚未跑完而模型本轮暂不扩展关联，仅结束本轮关联规划，不提前终止初始范围覆盖。
        stop_reason = "" if (initial_remaining > 0 and not plan.actions) else plan.stop_reason
        return {"selected": [a.action_id for a in plan.actions], "stop_reason": stop_reason}

    async def collect(self, state: State):
        run_id = state["run_id"]
        actions = {a["id"]: a for a in self.store.actions(run_id)}
        limit = asyncio.Semaphore(self.request(run_id).budget.concurrency)

        async def execute(action_id: str):
            record = actions[action_id]
            if record["status"] in {"completed", "unreachable", "blocked"}:
                return
            async with limit:
                self.store.action_status(run_id, action_id, "running")
                action = Action.model_validate(record["payload"])
                if self._planner is None and action.capability not in {"phone", "profile"}:
                    raise ValueError("本机号码研究只能执行号码资料查询或搜索命中页面核验")
                try:
                    results = await self.collectors.collect(action)
                except RequestBudgetExceeded:
                    raise
                except (QueryConnectionError, QueryTargetBlocked) as error:
                    status = "blocked" if isinstance(error, QueryTargetBlocked) else "unreachable"
                    self.store.action_status(run_id, action_id, status, str(error))
                    logger.warning("查询未取得结果 %s %s [%s]：%s", run_id, action.site or action.capability, status, error)
                    return
                except SiteProtocolError as error:
                    error.add_note(f"查询站点：{action.site or action.capability}；输入：{action.value}")
                    self.store.action_status(run_id, action_id, "failed", f"{type(error).__name__}: {error}")
                    logger.warning("站点协议解析失败 %s %s：%s", run_id, action.site or action.capability, error)
                    return
                except Exception as error:
                    error.add_note(f"查询站点：{action.site or action.capability}；输入：{action.value}")
                    self.store.action_status(run_id, action_id, "failed", f"{type(error).__name__}: {error}")
                    raise
                self.store.finish_action(run_id, action_id, results)

        exhausted = False
        try:
            async with asyncio.TaskGroup() as group:
                for action_id in state["selected"]:
                    group.create_task(execute(action_id))
        except* RequestBudgetExceeded:
            exhausted = True
        if exhausted:
            for record in self.store.actions(run_id, "running"):
                self.store.action_status(run_id, record["id"], "interrupted", "网络请求预算已耗尽")
            return {"round": state["round"] + 1, "selected": [], "stop_reason": BudgetStop.REQUESTS.value,
                    "budget_exhausted": True}
        self.discover(run_id, set(state["selected"]))
        return {"round": state["round"] + 1, "selected": []}

    def discover(self, run_id: str, action_ids: set[str] | None = None):
        request = self.request(run_id)
        if not request.budget.max_depth:
            return
        sites = resolve_sites(self.catalog, request).usernames
        allowed_ids = {site.site_id for site in sites}
        known_usernames = {i.value.casefold() for i in request.identifiers if i.kind == "username"}
        secondary_sites = sites if (request.sites or request.goal_sites) else sites[:MAX_SECONDARY_SITES_PER_HANDLE]
        records = {a["id"]: Action.model_validate(a["payload"]) for a in self.store.actions(run_id)}
        actions = []

        def add_profile(url: str, depth: int, evidence_id: str):
            try:
                canon = canonical_url(url)
            except ValueError:
                return
            actions.append(Action(capability="profile", value=canon, depth=depth, parent_evidence=[evidence_id]))

        for item in self.store.evidence(run_id):
            if action_ids is not None and item.action_id not in action_ids:
                continue
            parent = records[item.action_id]
            if parent.depth >= request.budget.max_depth:
                continue
            next_depth = parent.depth + 1
            if item.kind == "phone" and item.state == "metadata":
                # 自动搜索命中公开页面后，加入受限数量的来源页读取动作以执行精确号码核验。
                for hit in item.attributes.get("search_hits", [])[:10]:
                    if isinstance(hit, dict) and isinstance(hit.get("url"), str):
                        add_profile(hit["url"], next_depth, item.evidence_id)
                continue
            if item.state != "detected":
                continue
            if item.kind == "account":
                add_profile(item.source_url, next_depth, item.evidence_id)
            elif item.kind == "email":
                if isinstance(item.attributes.get("profile_url"), str):
                    add_profile(item.attributes["profile_url"], next_depth, item.evidence_id)
                for acct in item.attributes.get("linked_accounts", []):
                    if isinstance(acct, dict) and isinstance(acct.get("url"), str):
                        add_profile(acct["url"], next_depth, item.evidence_id)
            elif item.kind == "profile":
                discovered_handles: list[str] = []
                seen_handles: set[str] = set()
                candidate_links = list(item.attributes.get("links", []))
                extracted = item.attributes.get("extracted")
                if isinstance(extracted, dict) and not request.follow_profile_links:
                    for key, value in extracted.items():
                        values = value if isinstance(value, list) else [value]
                        for raw in values:
                            if not isinstance(raw, str):
                                continue
                            text = raw.strip()
                            if text.startswith(("http://", "https://")):
                                candidate_links.append(text)
                            elif (key.lower() in EXTRACTED_HANDLE_KEYS and is_plausible_username(text)
                                  and text.casefold() not in NON_USERNAME_PATHS
                                  and text.casefold() not in known_usernames
                                  and text.casefold() not in seen_handles):
                                seen_handles.add(text.casefold())
                                discovered_handles.append(text)
                for link in dict.fromkeys(candidate_links):
                    matches = self.catalog.match_profile_url(link, allowed_ids)
                    for site, handle in matches:
                        if handle.casefold() in NON_USERNAME_PATHS:
                            continue
                        if not any(not rule.unsupported and rule.valid_username(handle) for rule in site.rules):
                            continue
                        add_profile(link, next_depth, item.evidence_id)
                        if request.follow_profile_links:
                            break
                        if (handle.casefold() not in known_usernames
                                and handle.casefold() not in seen_handles):
                            seen_handles.add(handle.casefold())
                            discovered_handles.append(handle)
                if not request.follow_profile_links:
                    for handle in discovered_handles[:MAX_SECONDARY_HANDLES_PER_PAGE]:
                        try:
                            identifier = Identifier(kind="username", value=handle)
                        except ValueError:
                            continue
                        actions.extend(
                            Action(capability="username", value=identifier.value, site=s.site_id,
                                   depth=next_depth, parent_evidence=[item.evidence_id])
                            for s in secondary_sites
                        )
        self.store.add_actions(run_id, actions)

    async def report(self, state: State):
        run_id = state["run_id"]
        reason = state["stop_reason"]
        exhausted = (state["budget_exhausted"] if "budget_exhausted" in state
                     else self.store.legacy_budget_stop(run_id, reason))
        self.store.begin_report(run_id, RunStatus.PARTIAL if exhausted else RunStatus.COMPLETED, reason)
        await generate_report(self.store, run_id, self._planner)
        return {}

    def compile(self, checkpointer):
        graph = StateGraph(State)
        graph.add_node("seed", self.seed)
        graph.add_node("plan", self.plan)
        graph.add_node("collect", self.collect)
        graph.add_node("report", self.report)
        graph.add_edge(START, "seed")
        graph.add_edge("seed", "plan")
        graph.add_conditional_edges("plan", lambda state: "report" if state["stop_reason"] else "collect")
        graph.add_conditional_edges("collect", lambda state: "report" if state["stop_reason"] else "plan")
        graph.add_edge("report", END)
        return graph.compile(checkpointer=checkpointer)
