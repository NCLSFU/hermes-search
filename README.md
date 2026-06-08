# hermes-search

命令行封装 Hermes Agent 官方文档站 (https://hermes-agent.nousresearch.com/docs) 的 search 功能。

## 为什么需要这个

Hermes 文档站用的是 `@easyops-cn/docusaurus-search-local` 插件，
搜索索引塞在 Web Worker 内部二进制里，没有可独立 fetch 的 JSON 端点
（实测 fetch 拦截 0 调用、search-index.json 路径全 404）。
所以"模拟浏览器"是唯一可行路径。

## 安装

```bash
# 一次性（已装好）
uv venv .venv --python 3.11
uv pip install --python .venv/bin/python playwright beautifulsoup4 html2text lxml
.venv/bin/playwright install chromium-headless-shell
```

`chromium-headless-shell` 跟完整 chromium 二选一时**必须用 headless_shell**：
完整 chromium 在 WSL 启动要 30+ 秒、shm/GPU 进程拉不起；
headless_shell 启动 0.4 秒、稳。

## 入口

```bash
# 在 ~/.local/bin/ 有软链，任何 shell 都能用
hermes-search search "skills add"            # 搜
hermes-search page /docs/user-guide/cli      # 抓单页
hermes-search search "..." --json            # 结构化输出
hermes-search search "..." --max 5           # 限制条数
hermes-search search "..." --no-cache        # 强制重新抓
hermes-search search "..." --verbose         # 看浏览器动作
```

## 性能

| 场景 | 耗时 |
|---|---|
| 首次 search (live) | ~10 秒（chromium 启动 + goto + worker 算 lunr）|
| 命中缓存 | < 0.5 秒 |
| 缓存目录 | `~/.cache/hermes-search/` |
| TTL | 3600 秒（env: `HERMES_SEARCH_CACHE_TTL`，0=禁用）|

## 已知坑（踩过的）

1. **完整 chromium 在 WSL 慢到不能用**——必须用 `chromium-headless-shell` channel
2. **`fill()` 不触发 React onChange**——Docusaurus 受控 input 必须 `type(query, delay=30)` 一字一字打
3. **CSS-modules hash class 不能 hardcode**（如 `searchQueryInput_CFBF`）——用稳定属性 `input[type="search"]`
4. **`<mark>` 高亮剥掉会丢空格**——`get_text(" ", strip=True)` + 折叠多空格
5. **search 结果区默认 display:none**——`wait_for_selector` 用 `state="attached"` 不要求可见

## 文件结构

```
hermes-search/
├── README.md                  本文件
├── .venv/                     隔离环境（不入 git）
├── src/
│   └── hermes_search.py       主程序
└── temp/                      临时调试
```

入口 wrapper 在 `~/.hermes/bin/hermes-search`，
软链到 `~/.local/bin/hermes-search`（bashrc 已有 PATH）。

## 改缓存位置 / TTL

```bash
export HERMES_SEARCH_CACHE_DIR=/some/path
export HERMES_SEARCH_CACHE_TTL=0  # 禁用缓存
```

## 备份与回滚

源码和 README 改动前先备份到 `temp/backup-YYYYMMDD-HHMMSS/`：

```bash
mkdir -p temp/backup-$(date +%Y%m%d-%H%M%S)
cp src/hermes_search.py README.md temp/backup-*/
```

回滚：

```bash
BACKUP=$(ls -td temp/backup-* | head -1)
cp $BACKUP/hermes_search.py src/
cp $BACKUP/README.md .
```

## 健壮性

`fetch_search_page` / `fetch_doc_page` 失败时**自动杀单例 browser + 重试一次**，
避免前一次失败污染下一次（playwright 偶发的 context 半关、worker 僵死）。
