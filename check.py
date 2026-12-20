# -*- coding: utf-8 -*-
"""第 6 步：一次性自查脚本。

做五件事，任何一项不通过都会在报告里标 ❌：
    1. 数据质量：价格、史低、徽章、折扣四类越界与矛盾
    2. 数据覆盖：同步率、评分、类型、有价比例
    3. 筛选正确性：通过业务接口实际校验折扣、评分、类型、价格上限、排序、胶囊移除、别名搜索
    4. 页面与接口：主要 URL 状态码、中文 JSON 编码、空结果文案、分页不重叠
    5. 实时兜底与缓存穿透（方案二）：离线安全降级 + 实时搜索接口 + 详情缓存穿透契约

用法：
    python check.py                 # 跑完打印摘要，并写 docs/06-自查报告.md
    python check.py --no-report     # 只打印
    python check.py --live          # 额外联机实测 Steam 实时搜索接口
"""

import argparse
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / 'steam.db'
REPORT = BASE_DIR / 'docs' / '06-自查报告.md'

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')

results = []   # (分组, 检查项, 是否通过, 说明)


def add(group, name, ok, detail=''):
    results.append((group, name, bool(ok), detail))


def rows(conn, sql, params=()):
    return conn.execute(sql, params).fetchall()


# ------------------------------------------------------------------ 1 数据质量
def check_quality(conn):
    n = rows(conn, 'SELECT COUNT(*) FROM games WHERE current_price IS NOT NULL '
                   'AND current_price < 0')[0][0]
    add('数据质量', '现价不为负', n == 0, '%d 条越界' % n)

    n = rows(conn, 'SELECT COUNT(*) FROM games WHERE current_price IS NOT NULL '
                   'AND original_price IS NOT NULL AND current_price > original_price')[0][0]
    add('数据质量', '现价不高于原价', n == 0, '%d 条越界' % n)

    n = rows(conn, 'SELECT COUNT(*) FROM games WHERE historical_low IS NOT NULL AND '
                   '(historical_low < 0 OR (original_price IS NOT NULL '
                   'AND historical_low > original_price))')[0][0]
    add('数据质量', '史低落在合理区间', n == 0, '%d 条越界' % n)

    n = rows(conn, "SELECT COUNT(*) FROM games WHERE low_badge = 'new' AND "
                   'previous_low IS NULL')[0][0]
    add('数据质量', '新史低必须有上一次史低', n == 0, '%d 条矛盾' % n)

    n = rows(conn, "SELECT COUNT(*) FROM games WHERE low_badge = 'equal' AND "
                   'historical_low IS NOT NULL AND current_price IS NOT NULL '
                   'AND current_price <> historical_low')[0][0]
    add('数据质量', '平史低价格必须相等', n == 0, '%d 条矛盾' % n)

    n = rows(conn, 'SELECT COUNT(*) FROM games WHERE discount_percent NOT BETWEEN 0 AND 100')[0][0]
    add('数据质量', '折扣率在 0–100', n == 0, '%d 条越界' % n)

    # 折扣与价格自洽：|1 - 现价/原价 - 折扣| <= 0.02
    bad = 0
    for cur, orig, disc in rows(
            conn, 'SELECT current_price, original_price, discount_percent FROM games '
                  'WHERE current_price > 0 AND original_price > 0 AND discount_percent > 0'):
        calc = 1 - cur / orig
        if abs(calc - disc / 100) > 0.02:
            bad += 1
    add('数据质量', '折扣率与价格自洽（±2%）', bad == 0, '%d 条不一致' % bad)

    n = rows(conn, "SELECT COUNT(*) FROM games WHERE review_percent IS NOT NULL AND "
                   'review_percent NOT BETWEEN 0 AND 100')[0][0]
    add('数据质量', '好评率在 0–100', n == 0, '%d 条越界' % n)

    n = rows(conn, "SELECT COUNT(*) FROM games WHERE review_level = 'few' AND "
                   'review_count >= 100')[0][0]
    add('数据质量', '评价较少的样本数必须 <100', n == 0, '%d 条矛盾' % n)


# ------------------------------------------------------------------ 2 数据覆盖
def check_coverage(conn):
    total, done = rows(conn, 'SELECT COUNT(*), SUM(sync_status = "done") FROM games')[0]
    rate = (done or 0) / total * 100 if total else 0
    add('数据覆盖', '同步成功率', rate >= 90, '%d/%d（%.1f%%）' % (done, total, rate))

    live = rows(conn, "SELECT COUNT(*) FROM games WHERE sync_status='done' "
                      "AND price_status IN ('normal','free')")[0][0]
    rated = rows(conn, "SELECT COUNT(*) FROM games WHERE sync_status='done' "
                       "AND price_status IN ('normal','free') "
                       'AND review_level IS NOT NULL')[0][0]
    r2 = rated / live * 100 if live else 0
    add('数据覆盖', '在售游戏有评分档', r2 >= 90, '%d/%d（%.1f%%）' % (rated, live, r2))

    typed = rows(conn, "SELECT COUNT(*) FROM games WHERE sync_status='done' "
                       "AND price_status IN ('normal','free') "
                       "AND genres <> ''")[0][0]
    r3 = typed / live * 100 if live else 0
    add('数据覆盖', '在售游戏有类型', r3 >= 95, '%d/%d（%.1f%%）' % (typed, live, r3))

    levels = rows(conn, "SELECT review_level, COUNT(*) FROM games "
                        "WHERE sync_status='done' AND price_status IN ('normal','free') "
                        'AND review_level IS NOT NULL GROUP BY 1 ORDER BY 2 DESC')
    add('数据覆盖', '评分档至少 5 档有数据', len(levels) >= 5,
        '、'.join('%s %d' % (a, b) for a, b in levels))

    badges = rows(conn, 'SELECT COALESCE(low_badge, "无"), COUNT(*) FROM games GROUP BY 1')
    add('数据覆盖', '史低徽章有数据', any(b == 'equal' for _, b in
                                       [(r[1], r[0]) for r in badges]),
        '、'.join('%s %d' % (a, b) for a, b in badges))


# ------------------------------------------------------------------ 3 筛选正确性 & 4 页面接口
def check_web_and_filters(conn, live_test=False):
    sys.path.insert(0, str(BASE_DIR))
    import os
    os.chdir(str(BASE_DIR))
    from app import app, review_options

    c = app.test_client()

    # 3.1 五个折扣档接口实测
    discount_cases = [
        ('折扣 ≥75%', 'max', lambda d: d >= 75),
        ('折扣 50–74%', 'high', lambda d: 50 <= d <= 74),
        ('折扣 25–49%', 'mid', lambda d: 25 <= d <= 49),
        ('折扣 1–24%', 'low', lambda d: 1 <= d <= 24),
        ('未打折', 'none', lambda d: d == 0),
    ]
    for name, code, pred in discount_cases:
        data = c.get('/api/games?discount=' + code).get_json()
        items = data.get('items', [])
        ok = data.get('total', 0) > 0 and all(pred(x['discount_percent']) for x in items)
        add('筛选正确性', '档位接口校验：' + name, ok, '%d 款' % data.get('total', 0))

    # 3.2 每个评分档通过接口校验且侧边栏计数与实际总数一致
    with app.app_context():
        opts = review_options()
    for level, _cn, sidebar_cnt in opts:
        data = c.get('/api/games?review=' + level).get_json()
        items = data.get('items', [])
        ok = (data.get('total') == sidebar_cnt
              and len(items) > 0
              and all(x['review_level'] == level for x in items))
        add('筛选正确性', '评分档接口与计数一致：%s' % level, ok,
            '侧栏 %d / 接口 %d' % (sidebar_cnt, data.get('total', -1)))

    # 3.3 类型 OR 语义（接口校验）
    data = c.get('/api/games?genre=动作').get_json()
    items = data.get('items', [])
    ok = data.get('total', 0) > 0 and all('动作' in x['genres_list'] for x in items)
    add('筛选正确性', '类型任一命中：动作', ok, '%d 条抽样 / 共 %d 款' % (len(items), data.get('total', 0)))

    # 3.4 价格上限 30 元（接口实测，不再写恒真 SQL）
    data = c.get('/api/games?max_price=30').get_json()
    items = data.get('items', [])
    bad = sum(1 for x in items if x['current_price'] is None or x['current_price'] > 3000)
    add('筛选正确性', '价格上限 30 元（接口实测）', len(items) > 0 and bad == 0,
        '抽样 %d 条，越界 %d 条' % (len(items), bad))

    # 3.5 排序切换无重复 hidden sort 字段
    html_disc = c.get('/games?sort=discount&live=0').get_data(as_text=True)
    has_hidden_sort = 'type="hidden" name="sort"' in html_disc
    add('筛选正确性', '筛选表单无隐藏 sort 冲突', not has_hidden_sort,
        '正常' if not has_hidden_sort else '发现重复 hidden sort')

    # 3.6 逗号分隔多值参数的顶部胶囊可单独移除
    html_chips = c.get('/games?review=overwhelming,very_positive').get_data(as_text=True)
    chip_ok = ('href="/games?review=very_positive"' in html_chips
               and 'href="/games?review=overwhelming"' in html_chips)
    add('筛选正确性', '逗号多值胶囊可逐个移除', chip_ok,
        '生成独立移除链接' if chip_ok else '移除链接错误')

    # 3.7 中文俗名别名搜索（如「大镖客」→ Red Dead Redemption 2，「星露谷」→ Stardew Valley）
    alias_data = c.get('/api/games?q=大镖客').get_json()
    alias_names = [x['name'] for x in alias_data.get('items', [])]
    add('筛选正确性', '中文俗名别名搜索：大镖客',
        any('Red Dead' in n for n in alias_names),
        '命中 %d 条（%s）' % (alias_data.get('total', 0), ', '.join(alias_names[:2])))

    # 3.8 搜索健壮性：数字按整词匹配、% _ 按字面量（老师检查发现的两个问题）
    q1 = c.get('/api/games?q=1&live=0').get_json()
    q1_items = q1.get('items', [])
    token_1 = re.compile(r'(?<![0-9A-Za-z])1(?![0-9A-Za-z])')
    q1_bad = [x['name'] for x in q1_items
              if not token_1.search((x.get('name') or '') + ' ' + (x.get('name_en') or ''))]
    add('筛选正确性', '搜索 1 只命中整词 1（不含 one / 2012）',
        bool(q1_items) and not q1_bad,
        '命中 %d 条，越界 %d 条' % (q1.get('total', 0), len(q1_bad)))

    wild = c.get('/api/games?q=' + quote('%s%') + '&live=0').get_json()
    add('筛选正确性', '搜索 %s% 按字面量处理（不通配膨胀）',
        wild.get('total', -1) == 0,
        '命中 %d 条' % wild.get('total', -1))

    wild_genre = c.get('/api/games?genre=' + quote('%') + '&live=0').get_json()
    add('筛选正确性', '类型参数中的 % 不作通配符',
        wild_genre.get('total', -1) == 0,
        '命中 %d 条' % wild_genre.get('total', -1))

    # 4 页面与接口状态码（带 live=0 确保纯本地离线路径稳定且快速）
    pages = [
        ('首页', '/', 200),
        ('筛选页', '/games', 200),
        ('筛选页·折扣', '/games?discount=max', 200),
        ('筛选页·类型', '/games?genre=动作', 200),
        ('筛选页·评分', '/games?review=mostly_positive', 200),
        ('筛选页·组合', '/games?discount=high&genre=动作&review=mostly_positive&sort=discount', 200),
        ('筛选页·搜索', '/games?q=巫师&live=0', 200),
        ('筛选页·空结果', '/games?q=zzzz-not-exist&live=0', 200),
        ('筛选页·非法页码', '/games?page=abc', 200),
        ('详情页', '/games/730', 200),
        ('详情页·404', '/games/999999999?live=0', 404),
        ('接口·列表', '/api/games?discount=max', 200),
        ('接口·详情', '/api/games/730', 200),
        ('接口·详情404', '/api/games/999999999?live=0', 404),
        ('接口·首页', '/api/home', 200),
        ('接口·统计', '/api/stats', 200),
        ('接口·存活探针', '/healthz', 200),
    ]
    for name, url, expect in pages:
        r = c.get(url)
        add('页面与接口', name, r.status_code == expect,
            'HTTP %d（期望 %d）' % (r.status_code, expect))

    r = c.get('/games?q=zzzz-not-exist&live=0')
    add('页面与接口', '空结果有提示文案', '没有找到符合全部条件的游戏' in r.get_data(as_text=True), '')

    r_json_raw = c.get('/api/home').get_data(as_text=True)
    add('页面与接口', 'API 输出原生中文（非 \\uXXXX）', '平史低热销' in r_json_raw, '')

    r1 = c.get('/api/games?sort=discount&page=1').get_json()
    r2 = c.get('/api/games?sort=discount&page=2').get_json()
    ids1 = {x['app_id'] for x in r1['items']}
    ids2 = {x['app_id'] for x in r2['items']}
    add('页面与接口', '分页两页不重复', not (ids1 & ids2), '重叠 %d 条' % len(ids1 & ids2))

    stats = c.get('/api/stats').get_json()
    add('页面与接口', '统计接口字段完整',
        all(k in stats for k in ('total', 'visible', 'by_review_level', 'by_badge')),
        'total=%s, visible=%s' % (stats.get('total'), stats.get('visible')))

    # 5 方案二：三级容错单元测试 + 跨区比价检验 + 可选联机实测
    reg_games = rows(conn, 'SELECT COUNT(DISTINCT app_id) FROM region_prices')[0][0]
    add('跨区比价', '海外 5 区预置覆盖数', reg_games >= 300, '已预置 %d 款游戏 × 5 区' % reg_games)

    bad_cny = rows(conn, 'SELECT COUNT(*) FROM region_prices WHERE cny_equiv IS NOT NULL AND cny_equiv < 0')[0][0]
    add('跨区比价', '折合人民币不为负', bad_cny == 0, '%d 条越界' % bad_cny)

    r_reg_api = c.get('/api/games/292030/regions?live=0')
    reg_json = r_reg_api.get_json() or {}
    reg_codes = {x['region'] for x in reg_json.get('regions', [])}
    add('跨区比价', '接口返回完整 6 区比价',
        r_reg_api.status_code == 200 and {'cn', 'us', 'jp', 'hk', 'tr', 'ua'}.issubset(reg_codes),
        'HTTP %d，包含 %s' % (r_reg_api.status_code, ','.join(sorted(reg_codes))))

    det_html = c.get('/games/292030?live=0').get_data(as_text=True)
    add('跨区比价', '详情页渲染全球 6 区比价面板',
        '全球 6 区跨区比价' in det_html and '美区' in det_html and '日区' in det_html and '乌克兰区' in det_html,
        '292030 巫师3')

    import time as _time
    import steam_live as _sl

    # 5.1 模拟 appdetails 与商店页全部受限时，命中搜索快照仍返回 200 而不是误报 404
    fake_id = 888888801
    with _sl._lock:
        _sl._live_item_cache[fake_id] = (_time.monotonic(), {
            'app_id': fake_id, 'name': '容错测试游戏', 'item_type': 'game',
            'is_free': 0, 'price_status': 'normal', 'current_price': 3960,
            'original_price': 19800, 'discount_percent': 80,
            'review_level': 'overwhelming', 'review_percent': 95.0, 'review_count': 12000,
            'genres': '动作,冒险', 'modes': 'coop', 'schinese': 1,
            'header_image': '', 'short_description': '', 'release_date': '2024-01-01',
            'is_live': True,
        })
    orig_ad = _sl._fetch_appdetails_with_retry
    orig_sp = _sl._fetch_from_store_page
    try:
        _sl._fetch_appdetails_with_retry = lambda *_a, **_kw: (None, 'HTTP 429')
        _sl._fetch_from_store_page = lambda *_a, **_kw: (None, 'Timeout')
        r_snap = c.get('/games/%d' % fake_id)
        snap_html = r_snap.get_data(as_text=True)
        add('实时兜底', '接口受限时命中搜索快照仍可正常打开',
            r_snap.status_code == 200 and '容错测试游戏' in snap_html and '实时搜索快照' in snap_html,
            'HTTP %d' % r_snap.status_code)

        # 5.2 无快照且接口受限时明确报 503 与重试按钮，不误报「已下架」
        r_err = c.get('/games/888888802')
        err_html = r_err.get_data(as_text=True)
        add('实时兜底', '无快照且上游受限时提示重试而非 404',
            r_err.status_code == 503 and '点击重试' in err_html,
            'HTTP %d' % r_err.status_code)
    finally:
        _sl._fetch_appdetails_with_retry = orig_ad
        _sl._fetch_from_store_page = orig_sp
        with _sl._lock:
            _sl._live_item_cache.pop(fake_id, None)

    if live_test:
        r_live = c.get('/api/live-search?q=双人成行&limit=5')
        live_json = r_live.get_json() or {}
        live_ok = r_live.status_code == 200 and live_json.get('total', 0) > 0
        add('实时兜底', 'Steam 实时搜索接口联机实测', live_ok,
            '返回 %d 条（error=%s）' % (live_json.get('total', 0), live_json.get('error')))


# ------------------------------------------------------------------ 报告
def write_report(conn, path):
    passed = sum(1 for r in results if r[2])
    total = len(results)
    total_games = rows(conn, 'SELECT COUNT(*) FROM games')[0][0]
    visible_games = rows(conn, "SELECT COUNT(*) FROM games WHERE sync_status='done' "
                               "AND price_status IN ('normal','free')")[0][0]
    lines = [
        '# 第 6 步　自查报告',
        '',
        '> 自动生成：`python check.py`。生成时间 %s，库内 %d 条记录（可展示 %d 款游戏）。' % (
            datetime.now().strftime('%Y-%m-%d %H:%M'), total_games, visible_games),
        '',
        '## 结果概览',
        '',
        '| 项 | 数量 |',
        '|---|---|',
        '| 检查项 | %d |' % total,
        '| 通过 | %d |' % passed,
        '| 未通过 | %d |' % (total - passed),
        '',
        '## 明细',
        '',
        '| 分组 | 检查项 | 结果 | 说明 |',
        '|---|---|---|---|',
    ]
    for group, name, ok, detail in results:
        lines.append('| %s | %s | %s | %s |' % (group, name, '✅' if ok else '❌', detail))
    lines += [
        '',
        '## 已知说明（供演示时参考）',
        '',
        '1. **新史低为空**：史低从本项目首次采集开始积累，首轮全部记为「平史低」。'
        '第二次采集出现更低价格或点击详情页「刷新实时价」遇到降价时才会产生 `new`，筛选页对此有专门提示。',
        '2. **本地精选库 + Steam 实时兜底（方案二）**：列表浏览与组合筛选走本地 SQLite 保证毫秒级响应；'
        '搜索关键词在本地命中较少时自动调用 Steam 国区实时搜索接口，点击任意实时结果进入详情页会自动同步并缓存入本地库。',
        '3. **评分口径分两种**：CheapShark 给的是全部语言累计，商店页补采及实时检索为简体中文累计，两者均对应 Steam 官方中文档位。',
        '4. **部分游戏无国区价**：锁区/下架的老游戏记为 `unavailable`，只在库里留档，不进列表筛选。',
        '',
    ]
    path.write_text('\n'.join(lines), encoding='utf-8')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--no-report', action='store_true')
    ap.add_argument('--live', action='store_true', help='联机实测 Steam 实时搜索接口')
    args = ap.parse_args()

    conn = sqlite3.connect(str(DB_PATH))
    check_quality(conn)
    check_coverage(conn)
    check_web_and_filters(conn, live_test=args.live)
    conn.close()

    for group, name, ok, detail in results:
        print('%s %-10s %-30s %s' % ('PASS' if ok else 'FAIL', group, name, detail))

    passed = sum(1 for r in results if r[2])
    print('\n共 %d 项，通过 %d 项，未通过 %d 项' % (len(results), passed, len(results) - passed))

    if not args.no_report:
        write_report(sqlite3.connect(str(DB_PATH)), REPORT)
        print('报告已写入 %s' % REPORT)
    return 0 if passed == len(results) else 1


if __name__ == '__main__':
    sys.exit(main())
