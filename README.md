# Steam 国区查价找游网站（学生作业）

按《开发实施设计文档 v2.0》实现，并叠加了**官方榜单高质量扩库（3,839 款在售/免费游戏）+ Steam 国区实时搜索兜底与详情页三级容错（方案二增强版）**。只用本机已有环境：**Python 3.10+ + Flask + Waitress + SQLite + 原生 HTML/CSS/JS**，不需要 Docker、Redis、PostgreSQL、Node。

三个必做过滤器（折扣程度 / 游戏类型 / 评分档）都已落到参数化 SQL 里，筛选状态全部写在网址上，复制链接就能还原。

## 现在能跑出什么

| 页面 / 接口 | 地址 | 内容 |
|---|---|---|
| 首页 | `/` | 搜索框、快捷标签、史低好价 / 口碑最好 / 30 元以下三组卡片 |
| 筛选页 | `/games` | 左侧筛选栏（折扣、类型、评分、价格、简中、免费、打折、排序）+ 中文俗名扩展 + Steam 实时搜索兜底 + 分页 |
| 详情页 | `/games/<app_id>` | 现价与史低对比、**全球 6 区跨区比价（国/美/日/港/土/乌）**、口碑条、简介、价格记录、跳转 Steam、支持缓存穿透与单款实时刷价 |
| 接口 | `/api/games`、`/api/games/<id>`、`/api/games/<id>/regions`、`/api/live-search`、`/api/home`、`/api/stats`、`/healthz` | 与页面同一套筛选、实时兜底与跨区比价逻辑，输出原生中文 JSON |

## 目录

```
steam-deals/
├─ run.py                # 启动站点：python run.py（默认 waitress）
├─ app.py                # Flask：3 个页面 + 6 个接口 + /healthz
├─ regions.py            # 全球 6 区跨区比价：美/日/港/土/乌价格批量采集、汇率折算与按需补全
├─ steam_live.py         # 方案二增强版：中文别名表、Steam 实时搜索兜底、详情页三级容错与缓存穿透
├─ expand_steam.py       # Steam 官方热销/高好评/特惠/免费榜快速扩库脚本
├─ collect.py            # 采集：Steam appdetails → SQLite（限速/重试/断点/史低/快照）
├─ cheapshark.py         # 抓 CheapShark 打折清单 → data/pool.json（含评分档）
├─ ratings.py            # 评分档映射（英文档位 → Steam 中文档位）
├─ reviews.py            # 从商店页补「无评分」的游戏
├─ pick_more.py          # 从候选池挑「还没入库」的 AppID，用于扩量
├─ check.py              # 第 6 步自查（58 项，--live 含联机实测）
├─ schema.sql            # 三张表：games、price_snapshots、region_prices
├─ templates/            # base / index / list / detail / card
├─ static/               # style.css、app.js
├─ data/                 # pool.json、appids.txt、appids2.txt
├─ seeds/appids.txt      # 73 款热门游戏种子 AppID
├─ docs/01-字段与档位口径.md
├─ docs/06-自查报告.md     # check.py 生成
├─ docs/07-演示脚本.md     # 5 分钟演示动线 + 问答准备
├─ docs/screenshots/      # 四张完整页面截图
├─ steam.db              # SQLite 数据文件（3,841 款在售/免费游戏 + 664 款 6 区比价）
├─ render.yaml           # Render 免费云平台部署配置
├─ Procfile              # Railway / Zeabur 启动配置
├─ Dockerfile            # Docker 容器化部署配置（附 .dockerignore）
├─ deploy/               # Linux 服务器 systemd 守护与 Nginx 反代参考模板
└─ requirements.txt      # requests / flask / waitress
```

> 详细部署步骤（本机运行、校园网内网共享、Cloudflare 临时隧道、Render / Zeabur 24 小时免费云平台、Linux 云服务器 Docker / systemd / Nginx）请直接查看上级目录的 **[部署指南.md](../部署指南.md)**。

## 快速开始

```powershell
python -m pip install -r requirements.txt        # requests、flask、waitress
python run.py                                    # 打开 http://127.0.0.1:5000
```

如需重新采集或继续扩库（可选，默认已自带 `steam.db`）：

```powershell
python expand_steam.py                           # 从 Steam 官方榜单扩库（热销/高好评/特惠/免费）
python collect.py --stats                        # 看入库与分档统计
python check.py --live                           # 跑 54 项自查并更新 docs/06-自查报告.md
```

## 三个必做过滤器怎么落地

| 过滤器 | 字段 | 取值 | 代码位置 |
|---|---|---|---|
| 折扣程度 | `discount_percent` | 未打折 / 1–24% / 25–49% / 50–74% / 75% 以上，可多选（OR） | `app.py` `DISCOUNT_SQL` |
| 游戏类型 | `genres` | Steam 中文类型串，逗号分隔，任一命中即可 | `app.py` `build_where` |
| 评分档 | `review_level` | 好评如潮 / 特别好评 / 好评 / 多半好评 / 褒贬不一 / 多半差评 / 差评 / 差评如潮 / 评价较少 | `ratings.py`、`app.py` `review_options` |

筛选参数：`q` `discount` `genre` `review` `low` `min_price` `max_price` `free_only` `on_sale` `schinese` `sort` `page` `live`。
多值参数支持 `?review=a,b` 和 `?review=a&review=b` 两种写法，顶部已选条件胶囊支持逐个移除。

## 实时搜索兜底与详情页三级容错（方案二增强版）

为了兼顾**离线列表筛选的毫秒级速度**与**全 Steam 十几万款游戏的完整覆盖**，`steam_live.py` 实现了四重保障：

1. **中文俗名别名扩展**：内置 100+ 常见中文俗名映射（如「大镖客」→ `Red Dead Redemption`、「星露谷」→ `Stardew Valley`、「只狼」→ `Sekiro`、「老头环」→ `艾尔登法环 / Elden Ring`），本地与实时搜索同步生效。
2. **Steam 国区商店实时搜索**：本地命中少于 6 款（或用户点击「去 Steam 国区全库实时搜索」传 `live=1`）时，实时查询 `store.steampowered.com/search/results`（`cc=cn&l=schinese&category1=998`），带 10 分钟搜索结果缓存与 30 分钟单款快照缓存；并提供 `/api/live-search?q=...` 接口。
3. **详情页三级容错与缓存穿透**：
   - 一级：请求 `api/appdetails`（含自动重试）并写入 `games` + `price_snapshots`；
   - 二级：当云机房/网络对 `api/appdetails` 限流（403/429）或超时时，自动降级为解析 Steam 商店页 HTML 并落库；
   - 三级：若两条在线通道均受限但命中搜索快照，直接展示快照详情页（绝不对刚搜到的游戏误报 404）；且对非本体条目（demo/通行证）与只读磁盘环境自动返回只读预览，不报 404/500。
4. **明确区分 404 与 503**：只有 Steam 明确返回不存在才报 404；上游网络受限且无快照时返回 HTTP 503 并展示具体原因与「点击重试」按钮。

## 数据现状（2026-12-03）

- 库内 **3,894 条**记录，已同步 **3,848 条（98.8%）**，其中 **3,839 款在售/免费可浏览**（付费 3,305、免费 534），另含 44 款锁区/下架与 12 条历史失败留档
- 在售游戏评分档覆盖率 **100.0%**（3,839/3,839），游戏类型覆盖率 **99.9%**（3,837/3,839）
- 评分档（在售可浏览，覆盖 6 档）：好评如潮 1,230、特别好评 935、多半好评 914、褒贬不一 688、多半差评 66、差评如潮 6
- 折扣分布：75% 以上 758 款、50–74% 449 款、25–49% 292 款、1–24% 111 款、未打折 2,229 款
- 史低：平史低 3,305、无史低 589（首轮采集，尚未出现更低价，因此暂无 `new`）

## 全球 6 区跨区比价（国区 + 美/日/港/土/乌）

在 [regions.py](regions.py) 中实现了基于 `region_prices` 表的跨区价格采集、汇率折算与比价展示：

1. **覆盖 6 个代表区**：国区（CN/CNY）、美区（US/USD）、日区（JP/JPY）、港区（HK/HKD）、土耳其区（TR/MENA-USD）、乌克兰区（UA/UAH）。
2. **预置 + 按需并发补全**：已通过 `python regions.py --top 600`（利用 Steam `filters=price_overview` 批量接口）为热门 600+ 款游戏预置海外 5 区价格；其余游戏点开详情页时自动 5 线程并发拉取（约 0.8s）并缓存入库，支持点击「刷新跨区价格」即时更新。
3. **自动汇率换算与比价结论**：按实时/内置参考汇率统一折算人民币，自动按折合价排序，标出「最低价」与相对国区便宜/贵的百分比；同时提供 `/api/games/<app_id>/regions` JSON 接口。

## 第 6 步自查

`python check.py --live` 会跑 **58 项检查**并生成 `docs/06-自查报告.md`（覆盖数据质量、覆盖率、筛选正确性、页面接口、**跨区比价**与实时兜底三级容错）。当前结果：**58 项全部通过**。

## 已知限制

1. **新史低暂时为空**：史低从本项目首次采集开始积累，首轮全部记为「平史低」。后续二次采集或详情页「刷新实时价」遇到更低价才会产出 `new`；筛选页对此有专门提示。
2. **评分口径分两种**：CheapShark 映射为全部语言累计，商店页补采与官方榜单/实时搜索为简体中文累计，两者均对应 Steam 商店官方中文档位。
3. **Steam 实时搜索依赖外网连通性**：离线环境下会自动降级为纯本地 3,839 款浏览，不报错、不阻塞页面。
