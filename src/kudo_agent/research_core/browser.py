import asyncio
import hashlib
import importlib
import importlib.util
import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from kudo_agent.evidence.store import Store
from kudo_agent.research_core.http import (
    DEFAULT_HEADERS,
    QueryConnectionError,
    QueryTargetBlocked,
    redact_url,
    validate_public_url,
)
from kudo_agent.research_core.models import Artifact, Budget, digest, timestamp

DYNAMIC_SPA_HOSTS = (
    "douyin.com", "xiaohongshu.com", "kuaishou.com", "space.bilibili.com",
    "x.com", "twitter.com", "weibo.com",
)
SYSTEM_BROWSER_PATHS = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/microsoft-edge",
)
BROWSER_COMMANDS = ("google-chrome", "chromium", "chromium-browser", "microsoft-edge", "msedge")


def find_browser_executable(configured: str = "") -> str | None:
    """查找可用的 Chromium/Chrome/Edge 可执行文件，优先使用显式配置路径。"""
    if configured:
        path = Path(configured).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"配置的浏览器路径不存在：{configured}")
        return str(path.resolve())
    for candidate in SYSTEM_BROWSER_PATHS:
        if Path(candidate).is_file():
            return candidate
    for command in BROWSER_COMMANDS:
        if found := shutil.which(command):
            return found
    return None


def _tesseract_langs(binary: str | None) -> list[str]:
    if not binary:
        return []
    try:
        output = subprocess.check_output([binary, "--list-langs"], stderr=subprocess.STDOUT, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return []
    return sorted(
        line.strip() for line in output.decode("utf-8", errors="ignore").splitlines()[1:]
        if line.strip()
    )


def browser_status(configured_executable: str = "") -> dict:
    """检查 Playwright、本机浏览器及 Tesseract OCR 的安装与可用情况。"""
    playwright_installed = importlib.util.find_spec("playwright") is not None
    executable = None
    executable_error = ""
    try:
        executable = find_browser_executable(configured_executable)
    except FileNotFoundError as error:
        executable_error = str(error)
    tesseract = shutil.which("tesseract")
    ocr_langs = _tesseract_langs(tesseract)
    return {
        "playwright_installed": playwright_installed,
        "executable": executable,
        "executable_error": executable_error,
        "tesseract": tesseract,
        "ocr_langs": ocr_langs,
        "ocr_chinese_ready": "chi_sim" in ocr_langs,
        "ready": playwright_installed and not executable_error,
        "ocr_ready": bool(tesseract),
    }


async def run_tesseract_ocr(png_bytes: bytes, work_dir: Path) -> dict | None:
    """使用本机 tesseract 对浏览器截图执行中英文只读 OCR，不写入系统 /tmp。"""
    binary = shutil.which("tesseract")
    if not binary:
        return None
    work_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    image_path = work_dir / f"ocr-{uuid4().hex}.png"
    try:
        image_path.write_bytes(png_bytes)
        # 检查可用语言包，优先中英混合，否则回退英语。
        lang_proc = await asyncio.create_subprocess_exec(
            binary, "--list-langs", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        lang_out, _ = await asyncio.wait_for(lang_proc.communicate(), timeout=10)
        langs = {line.strip() for line in lang_out.decode("utf-8", errors="ignore").splitlines()}
        selected_lang = "chi_sim+eng" if {"chi_sim", "eng"} <= langs else ("eng" if "eng" in langs else "")

        ver_proc = await asyncio.create_subprocess_exec(
            binary, "--version", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        ver_out, _ = await asyncio.wait_for(ver_proc.communicate(), timeout=10)
        version_line = (ver_out.decode("utf-8", errors="ignore").splitlines() or ["tesseract"])[0].strip()

        command = [binary, str(image_path), "stdout", "--psm", "3"]
        if selected_lang:
            command.extend(["-l", selected_lang])
        ocr_proc = await asyncio.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        ocr_out, _ = await asyncio.wait_for(ocr_proc.communicate(), timeout=30)
        if ocr_proc.returncode != 0:
            return None
        text = ocr_out.decode("utf-8", errors="replace").strip()
        return {
            "engine": "tesseract",
            "version": version_line,
            "lang": selected_lang or "default",
            "text": text[:8000],
        }
    except (OSError, TimeoutError):
        return None
    finally:
        image_path.unlink(missing_ok=True)


@dataclass
class BrowserCapture:
    html: str
    final_url: str
    status_code: int
    html_artifact: Artifact
    screenshot_artifact: Artifact
    ocr_artifact: Artifact | None = None
    ocr_data: dict | None = None


class BrowserFetcher:
    """受预算、公网地址校验和取消控制约束的只读 Playwright 渲染采集器。"""

    def __init__(self, store: Store, run_id: str, budget: Budget, *,
                 executable: str = "", enable_ocr: bool = False):
        self.store, self.run_id, self.budget = store, run_id, budget
        self.executable = executable
        self.enable_ocr = enable_ocr
        self._limit = asyncio.Semaphore(2)
        self._lock = asyncio.Lock()
        self._playwright = None
        self._browser = None

    async def _ensure_browser(self):
        async with self._lock:
            if self._browser is not None:
                return self._browser
            if importlib.util.find_spec("playwright") is None:
                raise RuntimeError("未安装 playwright，无法启动浏览器渲染采集")
            async_api = importlib.import_module("playwright.async_api")
            executable = find_browser_executable(self.executable)
            self._playwright = await async_api.async_playwright().start()
            launch_args: dict = {"headless": True}
            if executable:
                launch_args["executable_path"] = executable
            self._browser = await self._playwright.chromium.launch(**launch_args)
            return self._browser

    async def close(self):
        async with self._lock:
            if self._browser is not None:
                await self._browser.close()
                self._browser = None
            if self._playwright is not None:
                await self._playwright.stop()
                self._playwright = None

    def _save_blob(self, key: str, method: str, url: str, final_url: str, status_code: int,
                   content_type: str, body: bytes, extension: str) -> Artifact:
        existing = self.store.artifact(self.run_id, key)
        if existing:
            self.store.body(self.run_id, existing)
            return existing
        artifact = Artifact(
            artifact_id=key, request_key=key, method=method,
            url=redact_url(url), final_url=redact_url(final_url),
            status_code=status_code, headers={"content-type": content_type},
            observed_at=timestamp(), sha256=hashlib.sha256(body).hexdigest(),
            body_path=f"artifacts/{key}.{extension}", encoding="utf-8",
        )
        self.store.save_artifact(self.run_id, artifact, body)
        return artifact

    async def fetch_profile(self, url: str) -> BrowserCapture:
        await validate_public_url(url)
        if self.store.run(self.run_id)["cancel_requested"]:
            raise asyncio.CancelledError()
        html_key = digest(["browser_profile", url])
        async with self._limit:
            browser = await self._ensure_browser()
            self.store.reserve_request(self.run_id, html_key, False, self.budget.max_requests)
            context = await browser.new_context(
                user_agent=DEFAULT_HEADERS["User-Agent"],
                locale="zh-CN",
                viewport={"width": 1280, "height": 900},
                java_script_enabled=True,
            )
            page = await context.new_page()

            async def intercept(route):
                req = route.request
                if self.store.run(self.run_id)["cancel_requested"]:
                    await route.abort("aborted")
                    return
                if req.resource_type in {"media", "font"}:
                    await route.abort("blockedbyclient")
                    return
                parsed = urlsplit(req.url)
                if parsed.scheme in {"http", "https"}:
                    try:
                        await validate_public_url(req.url)
                    except (QueryTargetBlocked, ValueError, OSError):
                        await route.abort("blockedbyclient")
                        return
                elif parsed.scheme not in {"data", "blob", "about"}:
                    await route.abort("blockedbyclient")
                    return
                await route.continue_()

            try:
                await context.route("**/*", intercept)
                timeout_ms = int(min(self.budget.request_timeout, 30) * 1000)
                try:
                    response = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                except Exception as error:
                    raise QueryConnectionError("BROWSER_GET", url, error) from error
                try:
                    await page.wait_for_load_state("networkidle", timeout=3500)
                except Exception:
                    pass
                final_url = page.url
                if urlsplit(final_url).scheme in {"http", "https"}:
                    await validate_public_url(final_url)
                status_code = response.status if response is not None else 200
                html = await page.content()
                html_bytes = html.encode("utf-8", errors="replace")
                if len(html_bytes) > self.budget.max_response_bytes:
                    raise QueryTargetBlocked(f"浏览器渲染页面体积超过上限：{redact_url(final_url)}")
                png_bytes = await page.screenshot(type="png", full_page=False)
            finally:
                await context.close()

        html_artifact = self._save_blob(
            html_key, "BROWSER_GET", url, final_url, status_code,
            "text/html; charset=utf-8", html_bytes, "html",
        )
        png_key = digest(["browser_screenshot", url, html_artifact.sha256])
        screenshot_artifact = self._save_blob(
            png_key, "BROWSER_SCREENSHOT", url, final_url, status_code,
            "image/png", png_bytes, "png",
        )
        ocr_artifact = None
        ocr_data = None
        if self.enable_ocr:
            ocr_data = await run_tesseract_ocr(png_bytes, self.store.run_dir(self.run_id) / "ocr-tmp")
            if ocr_data is not None:
                ocr_key = digest(["page_ocr", screenshot_artifact.artifact_id])
                ocr_body = json.dumps(ocr_data, ensure_ascii=False, sort_keys=True).encode("utf-8")
                ocr_artifact = self._save_blob(
                    ocr_key, "LOCAL", f"ocr://{ocr_data['engine']}/{ocr_data['lang']}",
                    f"ocr://{ocr_data['engine']}/{ocr_data['lang']}", 0,
                    "application/json", ocr_body, "json",
                )
        return BrowserCapture(
            html=html, final_url=final_url, status_code=status_code,
            html_artifact=html_artifact, screenshot_artifact=screenshot_artifact,
            ocr_artifact=ocr_artifact, ocr_data=ocr_data,
        )


def should_use_browser_fallback(final_url: str, page_kind: str, page_text: str) -> bool:
    """静态抓取遇到前端脚本空壳页或已知重动态国内/海外主页正文极少时，启用浏览器渲染回退。"""
    if page_kind == "js_shell":
        return True
    if page_kind == "soft_404":
        return False
    host = (urlsplit(final_url).hostname or "").lower()
    return len(page_text) < 220 and any(host == domain or host.endswith("." + domain) for domain in DYNAMIC_SPA_HOSTS)
