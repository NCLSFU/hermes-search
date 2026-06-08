#!/usr/bin/env python3
"""
hermes_search.py — 命令行封装 Hermes Agent 官方文档站的 search 功能。

为什么不用 API？
  Hermes 文档站 (https://hermes-agent.nousresearch.com/docs) 用的是
  @easyops-cn/docusaurus-search-local 插件，搜索索引塞在 Web Worker
  内部二进制里，没有可独立 fetch 的 JSON 索引（实测 404 一堆常见路径，
  fetch 拦截 0 调用）。所以只能走"模拟浏览器"这条路。

子命令:
  search <query>     搜索关键词，列出命中结果（标题 + URL + 摘要）
  page <path-or-url> 抓取单个页面正文（md 化）

常用 flag:
  --json             结构化 JSON 输出
  --max N            最多返回 N 条结果（默认 10）
  --no-cache         强制重新拉取
  --timeout S        浏览器超时秒数（默认 30）
  --verbose          显示浏览器动作

依赖:
  playwright（已在 .venv 装好）
  beautifulsoup4 + html2text（页面→md）

缓存:
  默认 ~/.cache/hermes-search/<doc-hash>.{html,json}
  TTL 3600 秒，可通过 HERMES_SEARCH_CACHE_TTL 调整，0=禁用
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

# ── 常量 ──────────────────────────────────────────────────────────────────
DOCS_BASE = "https://hermes-agent.nousresearch.com"
SEARCH_URL = DOCS_BASE + "/docs/search"
CACHE_ROOT = Path(os.environ.get("HERMES_SEARCH_CACHE_DIR", str(Path.home() / ".cache" / "hermes-search")))
CACHE_TTL = int(os.environ.get("HERMES_SEARCH_CACHE_TTL", "3600"))
USER_AGENT = "DorisDocSearch/1.0 (+local-personal-use; uses Playwright)"

# 文章正文选择器（Docusaurus 标准）
ARTICLE_SELECTOR = "article.theme-doc-markdown, main article, main"
SKIP_SELECTORS = (
    ".theme-doc-toc",
    ".theme-edit-this-page",
    ".theme-last-updated",
    ".pagination-nav",
    ".theme-doc-footer",
    ".navbar",
    ".footer",
)


# ── 缓存层 ──────────────────────────────────────────────────────────────
def cache_path(key: str, ext: str = "html") -> Path:
    h = hashlib.sha256(key.encode()).hexdigest()[:16]
    return CACHE_ROOT / f"{h}.{ext}"


def cache_get(key: str, ext: str = "html") -> str | None:
    if CACHE_TTL <= 0:
        return None
    p = cache_path(key, ext)
    if not p.exists():
        return None
    age = time.time() - p.stat().st_mtime
    if age > CACHE_TTL:
        return None
    return p.read_text(encoding="utf-8", errors="replace")


def cache_put(key: str, data: str, ext: str = "html") -> None:
    CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    p = cache_path(key, ext)
    p.write_text(data, encoding="utf-8")


# ── 浏览器动作（playwright） ─────────────────────────────────────────────
def get_browser(verbose: bool = False):
    """惰性启动 chromium 浏览器。复用同一进程内的多个 page。
    用 chromium-headless-shell channel（playwright 自带精简版），
    完整版 chromium 在 WSL 里启动极慢、shm/GPU 进程拉不起。

    健壮性：kill_browser() 可强制杀掉单例；下次 get_browser() 会重启。
    之前的失败状态（context 半关、worker 僵死）会被新进程覆盖。
    """
    from playwright.sync_api import sync_playwright

    if not hasattr(get_browser, "_pw") or get_browser._pw is None:
        get_browser._pw = sync_playwright().__enter__()
        get_browser._browser = get_browser._pw.chromium.launch(
            channel="chromium-headless-shell",
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
        )
    return get_browser._browser


def kill_browser():
    """强制关掉单例 browser。下次 get_browser() 会重建。"""
    bw = getattr(get_browser, "_browser", None)
    pw = getattr(get_browser, "_pw", None)
    if bw is not None:
        try:
            bw.close()
        except Exception:
            pass
        get_browser._browser = None
    if pw is not None:
        try:
            pw.__exit__(None, None, None)
        except Exception:
            pass
        get_browser._pw = None


def fetch_search_page(query: str, *, timeout: int = 30, verbose: bool = False) -> str:
    """到 /docs/search 输 query，等结果出现，返回完整 HTML。
    失败自动杀单例 + 重试一次（处理 browser 被前次失败污染的情况）。
    """
    last_err: Exception | None = None
    for attempt in (1, 2):
        try:
            return _fetch_search_page_once(query, timeout=timeout, verbose=verbose)
        except Exception as e:  # noqa: BLE001
            last_err = e
            if verbose:
                print(f"[browser] attempt {attempt} failed: {e}; killing browser and retrying", file=sys.stderr)
            kill_browser()
    raise RuntimeError(f"fetch_search_page failed after 2 attempts: {last_err}")


def _fetch_search_page_once(query: str, *, timeout: int, verbose: bool) -> str:
    """单次实现。失败抛异常由 fetch_search_page 决定是否重试。"""
    from playwright.sync_api import TimeoutError as PWTimeout

    browser = get_browser(verbose=verbose)
    ctx = browser.new_context(user_agent=USER_AGENT, viewport={"width": 1280, "height": 800})
    try:
        page = ctx.new_page()
        if verbose:
            print(f"[browser] goto {SEARCH_URL}", file=sys.stderr)
        page.goto(SEARCH_URL, wait_until="domcontentloaded", timeout=timeout * 1000)

        # 主区大 searchbox（Docusaurus 渲染 input[type="search"]）。
        # 注意：class 名带 CSS-modules hash（如 searchQueryInput_CFBF），不能 hardcode。
        # 选 main 内、不是 navbar 内：navbar search 走即时弹窗、不渲染 article 列表。
        selectors = [
            'main input[type="search"]',
            'input[type="search"]',
        ]
        search_input = None
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    search_input = loc
                    if verbose:
                        print(f"[browser] using selector: {sel}", file=sys.stderr)
                    break
            except Exception:
                continue
        if search_input is None:
            raise RuntimeError("could not find search input on /docs/search")

        search_input.click()
        if verbose:
            print(f"[browser] type query: {query!r}", file=sys.stderr)
        # 用 type 一字一字打，触发 React onChange
        # （fill 在 React 受控 input 上不触发 docusaurus 的 debounce 搜索）
        search_input.click()
        search_input.fill("")  # 先清空
        search_input.type(query, delay=30)

        # Docusaurus local search 有 debounce（停手 ~200ms 才发请求），
        # 等 worker 加载完索引 + 算 lunr query + 渲染 article 通常 500-1500ms
        page.wait_for_timeout(2000)

        # 诊断 dump（仅 verbose）
        if verbose:
            html0 = page.content()
            print(f"[browser] after 2s wait: html_len={len(html0)}  has_article={html0.count('<article')}  has_results={'documents found' in html0}", file=sys.stderr)

        # 等结果出现：搜出 "documents found" 段落 + 至少 1 个 article
        # 注意：Docusaurus local search 的结果 section 默认 display:none（等 worker 算完才显），
        # 所以用 state="attached" 不要求可见，只要 DOM 里有 article 就行
        page.wait_for_selector("article", state="attached", timeout=timeout * 1000)

        html = page.content()
        if verbose:
            print(f"[browser] got {len(html)} bytes", file=sys.stderr)
        return html
    except PWTimeout as e:
        raise RuntimeError(f"browser timeout while searching {query!r}: {e}") from e
    finally:
        ctx.close()


def fetch_doc_page(path_or_url: str, *, timeout: int = 30, verbose: bool = False) -> str:
    """抓单页 HTML。path 接受 /docs/... 或完整 https://.../docs/...。
    失败自动杀单例 + 重试一次。
    """
    last_err: Exception | None = None
    for attempt in (1, 2):
        try:
            return _fetch_doc_page_once(path_or_url, timeout=timeout, verbose=verbose)
        except Exception as e:  # noqa: BLE001
            last_err = e
            if verbose:
                print(f"[browser] page attempt {attempt} failed: {e}; killing browser and retrying", file=sys.stderr)
            kill_browser()
    raise RuntimeError(f"fetch_doc_page failed after 2 attempts: {last_err}")


def _fetch_doc_page_once(path_or_url: str, *, timeout: int, verbose: bool) -> str:
    """单次实现。失败抛异常由 fetch_doc_page 决定是否重试。"""
    if path_or_url.startswith("http"):
        url = path_or_url
    else:
        if not path_or_url.startswith("/"):
            path_or_url = "/" + path_or_url
        if not path_or_url.startswith("/docs/"):
            path_or_url = "/docs" + path_or_url
        url = DOCS_BASE + path_or_url

    from playwright.sync_api import TimeoutError as PWTimeout

    browser = get_browser(verbose=verbose)
    ctx = browser.new_context(user_agent=USER_AGENT)
    try:
        page = ctx.new_page()
        if verbose:
            print(f"[browser] goto {url}", file=sys.stderr)
        page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
        page.wait_for_selector(ARTICLE_SELECTOR, timeout=timeout * 1000)
        page.wait_for_timeout(300)
        return page.content()
    except PWTimeout as e:
        raise RuntimeError(f"browser timeout while loading {url}: {e}") from e
    finally:
        ctx.close()


# ── 解析层 ──────────────────────────────────────────────────────────────
def parse_search_results(html: str) -> list[dict[str, Any]]:
    """
    从 /docs/search 渲染后的 HTML 抽取结果列表。
    Docusaurus local search 的结果 article 结构：
      <article>
        <h2><a href="...">标题（带 <mark> 高亮）</a></h2>
        <p>分类路径</p>
        <p>摘要...</p>
      </article>
    """
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "lxml")
    results: list[dict[str, Any]] = []
    for art in soup.select("article"):
        title_a = art.find("h2")
        if not title_a:
            continue
        link = title_a.find("a", href=True)
        # 关键：解 mark 时保留原始字符，但折叠多空格。
        # 用 " " 分隔符在 get_text 时会让原本连写的词（被 <mark> 切开）也补上空格，
        # 比如 "Schedule<mark>d</mark> Tasks" 会变成 "Schedule d  Tasks"（多个空格）。
        # 解法：取所有文本节点原始值，折叠空白；这样 mark 只影响高亮、不引入额外空格。
        parts = [t for t in title_a.strings]
        title = "".join(parts)
        title = re.sub(r"\s+", " ", title).strip()
        href = link["href"] if link else ""
        if not href:
            continue
        if href.startswith("/"):
            href = DOCS_BASE + href
        # 收集段落
        paras = [p.get_text(" ", strip=True) for p in art.find_all("p")]
        breadcrumb = paras[0] if paras else ""
        snippet = " ".join(paras[1:]) if len(paras) > 1 else ""
        # 只在 href 是站内时收
        if DOCS_BASE not in href:
            continue
        results.append({
            "title": title,
            "url": href,
            "breadcrumb": breadcrumb,
            "snippet": snippet[:500],
        })
    return results


def parse_doc_page(html: str) -> dict[str, Any]:
    """从 doc 页面 HTML 抽 title + 正文（简版 markdown）。"""
    from bs4 import BeautifulSoup
    import html2text

    soup = BeautifulSoup(html, "lxml")
    title = ""
    t = soup.find("title")
    if t:
        title = t.get_text(strip=True)

    article = soup.select_one(ARTICLE_SELECTOR)
    if not article:
        return {"title": title, "markdown": "(no article element found)", "url": ""}

    for sel in SKIP_SELECTORS:
        for el in article.select(sel):
            el.decompose()

    h = html2text.HTML2Text()
    h.body_width = 0
    h.ignore_links = False
    h.unicode_snob = True
    md = h.handle(str(article)).strip()

    return {"title": title, "markdown": md, "url": ""}


# ── 业务子命令 ──────────────────────────────────────────────────────────
def cmd_search(args: argparse.Namespace) -> int:
    cache_key = f"search::{args.query}"
    html = cache_get(cache_key, "html")
    cache_hit = html is not None
    if not html or args.no_cache:
        html = fetch_search_page(args.query, timeout=args.timeout, verbose=args.verbose)
        if not args.no_cache:
            cache_put(cache_key, html, "html")
    results = parse_search_results(html)
    results = results[: args.max]

    if args.json:
        print(json.dumps({
            "query": args.query,
            "cached": cache_hit,
            "n_results": len(results),
            "results": results,
        }, ensure_ascii=False, indent=2))
        return 0

    # 人类可读输出
    print(f"🔍 Hermes Docs search: {args.query!r}  ({len(results)} result(s), {'cache' if cache_hit else 'live'})")
    print()
    for i, r in enumerate(results, 1):
        print(f"[{i}] {r['title']}")
        if r['breadcrumb']:
            print(f"    {r['breadcrumb']}")
        print(f"    {r['url']}")
        if r['snippet']:
            print(f"    {r['snippet'][:200]}{'…' if len(r['snippet']) > 200 else ''}")
        print()
    return 0


def cmd_page(args: argparse.Namespace) -> int:
    cache_key = f"page::{args.path_or_url}"
    html = cache_get(cache_key, "html")
    cache_hit = html is not None
    if not html or args.no_cache:
        html = fetch_doc_page(args.path_or_url, timeout=args.timeout, verbose=args.verbose)
        if not args.no_cache:
            cache_put(cache_key, html, "html")
    info = parse_doc_page(html)
    info["url"] = (
        args.path_or_url if args.path_or_url.startswith("http")
        else DOCS_BASE + (args.path_or_url if args.path_or_url.startswith("/") else "/" + args.path_or_url)
    )

    if args.json:
        info["cached"] = cache_hit
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    print(f"📄 {info['title']}")
    print(f"   {info['url']}  ({'cache' if cache_hit else 'live'})")
    print()
    print(info["markdown"])
    return 0


# ── CLI ────────────────────────────────────────────────────────────────
def main(argv: list[str] | None = None) -> int:
    # 共用 parent parser，让 global flag 能放在子命令前/后都行
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="JSON output")
    common.add_argument("--max", type=int, default=10, help="max search results (default 10)")
    common.add_argument("--no-cache", action="store_true", help="force re-fetch")
    common.add_argument("--timeout", type=int, default=30, help="browser timeout seconds (default 30)")
    common.add_argument("--verbose", action="store_true", help="verbose browser logging")

    p = argparse.ArgumentParser(
        prog="hermes-search",
        description="Search & fetch Hermes Agent documentation (no LLM guessing).",
        parents=[common],
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    s_p = sub.add_parser("search", parents=[common], help="search docs by keyword")
    s_p.add_argument("query", help="search query string")
    s_p.set_defaults(func=cmd_search)

    g_p = sub.add_parser("page", parents=[common], help="fetch a single doc page")
    g_p.add_argument("path_or_url", help="path like /docs/getting-started/quickstart or full URL")
    g_p.set_defaults(func=cmd_page)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
