# -*- coding: utf-8 -*-
"""Steam 国区查价找游网站 · Flask 服务

页面：
    /                首页，三个榜单 + 快捷入口
    /games           筛选页（折扣程度 / 游戏类型 / 评分档 / 价格 / 语言 + Steam 实时搜索兜底）
    /games/<app_id>  详情页（支持本地未命中时实时抓取 Steam 并缓存入库）

接口：
    /api/games        同筛选页参数（支持 ?live=1 附带实时搜索结果）
    /api/games/<id>   单款详情（支持缓存穿透，?live=0 可禁用在线抓取）
    /api/live-search  Steam 国区商店实时搜索接口
    /api/home         首页三个榜单
    /api/stats        库内统计
    /healthz          存活探针
"""

import re
import sqlite3
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlencode

from flask import Flask, g, jsonify, render_template, request

from ratings import REVIEW_LEVEL_CN, REVIEW_LEVEL_ORDER
from regions import (
    build_region_comparison,
    get_cached_region_rows,
    get_or_fetch_region_prices,
)
from steam_live import expand_query_terms, fetch_and_cache_game, search_steam_live

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / 'steam.db'
PAGE_SIZE = 24

app = Flask(__name__)
app.config['JSON_AS_ASCII'] = False
if hasattr(app, 'json'):
    app.json.ensure_ascii = False

DISCOUNT_LEVELS = [
    ('none', '未打折'),
    ('low', '1%–24%'),
    ('mid', '25%–49%'),
    ('high', '50%–74%'),
    ('max', '75% 以上'),
]
DISCOUNT_SQL = {
    'none': 'discount_percent = 0',
    'low': 'discount_percent BETWEEN 1 AND 24',
    'mid': 'discount_percent BETWEEN 25 AND 49',
    'high': 'discount_percent BETWEEN 50 AND 74',
    'max': 'discount_percent >= 75',
}
SORT_OPTIONS = [
    ('hot', '综合热度'),
    ('discount', '折扣从高到低'),
    ('price', '价格从低到高'),
    ('rating', '好评率优先'),
    ('low', '史低价格从低到高'),
]
SORT_SQL = {
    'hot': 'hot_score DESC, app_id',
    'discount': 'discount_percent DESC, hot_score DESC',
    'price': 'current_price IS NULL, current_price ASC',
    'rating': 'review_percent IS NULL, review_percent DESC',
    'low': 'historical_low IS NULL, historical_low ASC',
}
BADGE_CN = {
    'new': '新史低',
    'equal': '平史低',
    'near': '接近史低',
    'above': '高于史低',
}
MODE_CN = {
    'single': '单人',
    'multi': '多人',
    'coop': '合作',
    'online_coop': '在线合作',
    'pvp': '对战',
}
MULTI_PARAMS = ('genre', 'discount', 'review')


# ------------------------------------------------------------------ 搜索匹配
# 旧实现用 LIKE '%' + 关键词 + '%' 拼通配符，有两个问题：
#   1) 用户输入的 % 和 _ 会被 SQLite 当成通配符，搜 "%s%" 等于搜所有含 s 的游戏；
#   2) Steam 实时搜索对 "1" 会返回 "One ..." 之类的结果，之前直接原样展示。
# 现在本地库与实时结果共用下面一套“词匹配”规则：
#   - 纯中文/字母/数字/空格：中文按子串，英文数字按整词（搜 1 不会命中 one、2012）；
#   - 含符号（如 %、_、&、:）：按字面量匹配，% 和 _ 不再当通配符。
_CJK_CHARS = '\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff'
_PLAIN_Q_RE = re.compile(r'^[0-9A-Za-z\s' + _CJK_CHARS + r']+$')
_CJK_TOKEN_RE = re.compile(r'^[' + _CJK_CHARS + r']+$')
_TOKEN_SPLIT_RE = re.compile(r'[0-9A-Za-z]+|[' + _CJK_CHARS + r']+')


@lru_cache(maxsize=512)
def _token_pattern(token):
    return re.compile(r'(?<![0-9A-Za-z])' + re.escape(token) + r'(?![0-9A-Za-z])', re.I)


def text_matches_query(term, text):
    """单段文本是否命中搜索词（本地 SQL 与 Steam 实时结果共用）。"""
    term = (term or '').strip()
    if not term or not text:
        return False
    if _PLAIN_Q_RE.match(term):
        for token in _TOKEN_SPLIT_RE.findall(term):
            if _CJK_TOKEN_RE.match(token):
                if token not in text:
                    return False
            elif not _token_pattern(token).search(text):
                return False
        return True
    # 含符号：整串按字面量查找（大小写不敏感），不做通配符解释
    return term.lower() in text.lower()


def _sql_match_term(name, name_en, term):
    return 1 if (text_matches_query(term, name or '') or text_matches_query(term, name_en or '')) else 0


def item_matches_terms(item, terms):
    """Steam 实时结果必须真正命中搜索词（或中文别名）才展示。"""
    if not terms:
        return True
    name = item.get('name') or ''
    name_en = item.get('name_en') or ''
    return any(text_matches_query(t, name) or text_matches_query(t, name_en) for t in terms)


def _escape_like(value):
    return value.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')


# ------------------------------------------------------------------ 数据库
def get_db():
    if 'db' not in g:
        g.db = sqlite3.connect(str(DB_PATH), timeout=15)
        g.db.row_factory = sqlite3.Row
        g.db.create_function('MATCH_TERM', 3, _sql_match_term, deterministic=True)
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop('db', None)
    if db is not None:
        db.close()


def query(sql, params=()):
    return get_db().execute(sql, params).fetchall()


def query_one(sql, params=()):
    return get_db().execute(sql, params).fetchone()


# ------------------------------------------------------------------ 格式化
def price_text(cents):
    if cents is None:
        return '--'
    if cents == 0:
        return '免费'
    yuan = cents / 100
    return '¥%d' % yuan if cents % 100 == 0 else '¥%.2f' % yuan


def to_game(row):
    d = dict(row)
    d['price_text'] = '免费' if d.get('price_status') == 'free' else price_text(d.get('current_price'))
    d['original_text'] = price_text(d.get('original_price'))
    d['low_text'] = price_text(d.get('historical_low'))
    d['genres_list'] = [x for x in (d.get('genres') or '').split(',') if x]
    d['modes_list'] = [MODE_CN.get(x, x) for x in (d.get('modes') or '').split(',') if x]
    d['review_cn'] = REVIEW_LEVEL_CN.get(d.get('review_level') or '', '暂无评分')
    d['badge_cn'] = BADGE_CN.get(d.get('low_badge') or '', '')
    d['is_free'] = bool(d.get('is_free'))
    d['schinese'] = bool(d.get('schinese'))
    d['is_live'] = bool(d.get('is_live'))

    cur, low = d.get('current_price'), d.get('historical_low')
    if cur is not None and low:
        gap = max(0, cur - low)
        d['gap_value'] = gap
        d['gap_text'] = '¥0' if gap == 0 else price_text(gap)
        d['premium_percent'] = round(gap / low * 100, 1)
    else:
        d['gap_value'] = None
        d['gap_text'] = ''
        d['premium_percent'] = None

    if d.get('review_percent') is not None and d.get('review_count'):
        d['review_text'] = '%s %d%%（%s 条）' % (
            d['review_cn'], int(d['review_percent']), format_count(d['review_count']))
    elif d.get('review_percent') is not None:
        d['review_text'] = '%s %d%%' % (d['review_cn'], int(d['review_percent']))
    else:
        d['review_text'] = '暂无评分'
    return d


def format_count(n):
    n = int(n or 0)
    if n >= 10000:
        return '%.1f 万' % (n / 10000)
    return str(n)


# ------------------------------------------------------------------ 筛选逻辑
def split_vals(args, name):
    """同时支持 ?review=a&review=b 和 ?review=a,b 两种写法。"""
    out = []
    seen = set()
    for raw in args.getlist(name):
        for x in raw.split(','):
            val = x.strip()
            if val and val not in seen:
                seen.add(val)
                out.append(val)
    return out


def parse_filters(args):
    try:
        page = int(args.get('page') or 1)
    except (TypeError, ValueError):
        page = 1
    live_raw = (args.get('live') or '').strip()
    return {
        'q': (args.get('q') or '').strip(),
        'genre': split_vals(args, 'genre'),
        'discount': [x for x in split_vals(args, 'discount') if x in DISCOUNT_SQL],
        'review': [x for x in split_vals(args, 'review') if x in REVIEW_LEVEL_CN],
        'low': args.get('low') or '',
        'min_price': (args.get('min_price') or '').strip(),
        'max_price': (args.get('max_price') or '').strip(),
        'free_only': args.get('free_only') == '1',
        'on_sale': args.get('on_sale') == '1',
        'schinese': args.get('schinese') == '1',
        'sort': args.get('sort') if args.get('sort') in SORT_SQL else 'hot',
        'page': max(1, page),
        'live': live_raw if live_raw in ('0', '1') else '',
    }


def build_where(f):
    where = ["price_status IN ('normal','free')", "sync_status = 'done'"]
    params = []

    if f['q']:
        terms = expand_query_terms(f['q'])
        q_parts = []
        for t in terms:
            q_parts.append('MATCH_TERM(name, name_en, ?) = 1')
            params.append(t)
        q_parts.append('CAST(app_id AS TEXT) = ?')
        params.append(f['q'])
        where.append('(' + ' OR '.join(q_parts) + ')')
    if f['genre']:
        parts = []
        for gname in f['genre']:
            parts.append("genres LIKE ? ESCAPE '\\'")
            params.append('%' + _escape_like(gname) + '%')
        where.append('(' + ' OR '.join(parts) + ')')
    if f['discount']:
        where.append('(' + ' OR '.join(DISCOUNT_SQL[x] for x in f['discount']) + ')')
    if f['review']:
        where.append('review_level IN (%s)' % ','.join('?' * len(f['review'])))
        params += f['review']
    if f['low'] in ('new', 'equal', 'near', 'above'):
        where.append('low_badge = ?')
        params.append(f['low'])
    if f['max_price'].isdigit():
        where.append('current_price IS NOT NULL AND current_price <= ?')
        params.append(int(f['max_price']) * 100)
    if f['min_price'].isdigit():
        where.append('current_price IS NOT NULL AND current_price >= ?')
        params.append(int(f['min_price']) * 100)
    if f['free_only']:
        where.append("price_status = 'free'")
    if f['on_sale']:
        where.append('discount_percent > 0')
    if f['schinese']:
        where.append('schinese = 1')

    return ' WHERE ' + ' AND '.join(where), params


def fetch_games(f):
    where_sql, params = build_where(f)
    total = query_one('SELECT COUNT(*) c FROM games' + where_sql, params)['c']

    offset = (f['page'] - 1) * PAGE_SIZE
    order = SORT_SQL[f['sort']]
    rows = query(
        'SELECT * FROM games' + where_sql + ' ORDER BY ' + order + ' LIMIT ? OFFSET ?',
        params + [PAGE_SIZE, offset])
    return [to_game(r) for r in rows], total


def _match_discount(disc, code):
    if code == 'none':
        return disc == 0
    if code == 'low':
        return 1 <= disc <= 24
    if code == 'mid':
        return 25 <= disc <= 49
    if code == 'high':
        return 50 <= disc <= 74
    if code == 'max':
        return disc >= 75
    return True


def filter_live_items(raw_items, f, exclude_ids):
    """对 Steam 实时搜索结果做「关键词命中」校验与去重，并同步过滤价格/折扣/评分条件。"""
    terms = expand_query_terms(f['q']) if f['q'] else []
    out = []
    for item in raw_items:
        if item['app_id'] in exclude_ids:
            continue
        if not item_matches_terms(item, terms):
            continue
        if f['free_only'] and item.get('price_status') != 'free':
            continue
        if f['on_sale'] and (item.get('discount_percent') or 0) <= 0:
            continue
        cur = item.get('current_price')
        if f['max_price'].isdigit() and (cur is None or cur > int(f['max_price']) * 100):
            continue
        if f['min_price'].isdigit() and (cur is None or cur < int(f['min_price']) * 100):
            continue
        if f['discount']:
            disc = item.get('discount_percent') or 0
            if not any(_match_discount(disc, c) for c in f['discount']):
                continue
        if f['review'] and item.get('review_level') not in f['review']:
            continue
        out.append(to_game(item))
    return out


def genre_options():
    counter = {}
    for r in query(
        "SELECT genres FROM games WHERE genres <> '' "
        "AND sync_status='done' AND price_status IN ('normal','free')"
    ):
        for gname in r['genres'].split(','):
            counter[gname] = counter.get(gname, 0) + 1
    return [(g, c) for g, c in sorted(counter.items(), key=lambda x: -x[1]) if c >= 3][:14]


def review_options():
    rows = query(
        "SELECT review_level lv, COUNT(*) c FROM games "
        "WHERE review_level IS NOT NULL AND review_level <> '' "
        "AND sync_status='done' AND price_status IN ('normal','free') GROUP BY 1"
    )
    counts = {r['lv']: r['c'] for r in rows}
    order = REVIEW_LEVEL_ORDER + ['few']
    return [(lv, REVIEW_LEVEL_CN[lv], counts.get(lv, 0)) for lv in order if counts.get(lv)]


def build_query(args_dict):
    """用 urlencode 拼参数，保证中文与多值参数都被正确编码。"""
    pairs = [(k, v) for k, vals in args_dict.items() for v in vals]
    return '/games?' + urlencode(pairs) if pairs else '/games'


def _normalized_args():
    """把多值参数中的逗号写法统一拆开，供删胶囊与放宽条件复用。"""
    args = {}
    for k, vals in request.args.lists():
        if k in MULTI_PARAMS:
            expanded = []
            seen = set()
            for raw in vals:
                for x in raw.split(','):
                    val = x.strip()
                    if val and val not in seen:
                        seen.add(val)
                        expanded.append(val)
            if expanded:
                args[k] = expanded
        else:
            cleaned = [v for v in vals if v != '']
            if cleaned:
                args[k] = cleaned
    return args


def _url_without(param, value=None):
    args = _normalized_args()
    if value is None:
        args.pop(param, None)
    else:
        remain = [v for v in args.get(param, []) if v != value]
        if remain:
            args[param] = remain
        else:
            args.pop(param, None)
    args.pop('page', None)
    return build_query(args)


def active_chips(f):
    """已选条件 → [(文字, 去掉该条件的链接)]，供结果区顶部的胶囊使用。"""
    chips = []
    if f['q']:
        chips.append(('搜索：' + f['q'], _url_without('q')))
    for gname in f['genre']:
        chips.append((gname, _url_without('genre', gname)))
    for code in f['discount']:
        chips.append(('折扣 ' + dict(DISCOUNT_LEVELS).get(code, code),
                      _url_without('discount', code)))
    for lv in f['review']:
        chips.append((REVIEW_LEVEL_CN.get(lv, lv), _url_without('review', lv)))
    if f['min_price'].isdigit():
        chips.append(('¥%s 以上' % f['min_price'], _url_without('min_price')))
    if f['max_price'].isdigit():
        chips.append(('¥%s 以内' % f['max_price'], _url_without('max_price')))
    if f['free_only']:
        chips.append(('仅免费', _url_without('free_only')))
    if f['on_sale']:
        chips.append(('仅打折', _url_without('on_sale')))
    if f['schinese']:
        chips.append(('支持简体中文', _url_without('schinese')))
    if f['low']:
        chips.append((BADGE_CN.get(f['low'], f['low']), _url_without('low')))
    return chips


def relax_links(f):
    """空结果页放宽单个条件时，保留其余已选条件。"""
    links = {}
    if f['max_price']:
        links['max_price'] = _url_without('max_price')
    if f['genre']:
        links['genre'] = _url_without('genre')
    if f['review']:
        links['review'] = _url_without('review')
    if f['discount']:
        links['discount'] = _url_without('discount')
    if f['q']:
        links['live_only'] = build_query({'q': [f['q']], 'live': ['1']})
    return links


def page_links(page, total):
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    base = _normalized_args()

    def url_for_page(p):
        args = dict(base)
        args['page'] = [str(p)]
        return build_query(args)

    links = [(p, url_for_page(p)) for p in range(max(1, page - 2), min(pages, page + 2) + 1)]
    prev_url = url_for_page(page - 1) if page > 1 else None
    next_url = url_for_page(page + 1) if page < pages else None
    return links, pages, prev_url, next_url


def quick_state(f):
    """判断当前命中的是哪一个快捷标签，用于高亮。"""
    if f['low'] == 'new':
        return '新史低'
    if f['low'] == 'equal':
        return '平史低'
    if f['free_only'] and not (f['on_sale'] or f['genre'] or f['discount'] or f['review']):
        return '免费'
    if f['on_sale'] and not (f['free_only'] or f['genre'] or f['discount'] or f['review']):
        return '打折'
    if not any([f['q'], f['genre'], f['discount'], f['review'], f['low'],
                f['max_price'], f['min_price'], f['free_only'], f['on_sale'],
                f['schinese']]):
        return '全部'
    return ''


def _run_live_fallback(f, items, total):
    """根据筛选状态决定是否触发 Steam 实时搜索兜底。"""
    live_items = []
    live_error = None
    live_triggered = False

    if not f['q'] or f['live'] == '0' or f['page'] != 1:
        return items, total, live_items, live_error, live_triggered

    # 纯数字 AppID 且本地查不到：直接按 AppID 缓存穿透并重新查库
    if f['q'].isdigit() and total == 0:
        ok, status, preview, err = fetch_and_cache_game(get_db(), int(f['q']))
        if ok and status == 'fetched':
            items, total = fetch_games(f)
            return items, total, [], None, True
        if ok and status == 'live_only' and preview:
            return items, total, [to_game(preview)], err, True
        return items, total, [], err, True

    has_local_only_filters = bool(f['genre'] or f['low'] or f['schinese'])
    should_search = (f['live'] == '1') or (total < 6 and not has_local_only_filters)
    if not should_search:
        return items, total, live_items, live_error, live_triggered

    live_triggered = True
    raw_live, live_error = search_steam_live(f['q'], limit=18)
    shown_ids = {g['app_id'] for g in items}
    live_items = filter_live_items(raw_live, f, shown_ids)
    return items, total, live_items, live_error, live_triggered


# ------------------------------------------------------------------ 页面
@app.route('/')
def index():
    low_deals = [to_game(r) for r in query(
        "SELECT * FROM games WHERE low_badge IN ('new','equal','near') "
        "AND discount_percent >= 40 AND price_status IN ('normal','free') "
        "AND sync_status='done' "
        'ORDER BY hot_score DESC, discount_percent DESC LIMIT 12')]
    top_rated = [to_game(r) for r in query(
        'SELECT * FROM games WHERE review_percent IS NOT NULL AND review_count >= 500 '
        "AND price_status IN ('normal','free') AND sync_status='done' "
        'ORDER BY review_percent DESC, review_count DESC LIMIT 12')]
    budget = [to_game(r) for r in query(
        "SELECT * FROM games WHERE current_price IS NOT NULL AND current_price <= 3000 "
        "AND review_percent >= 80 AND review_count >= 100 "
        "AND price_status IN ('normal','free') AND sync_status='done' "
        'ORDER BY hot_score DESC LIMIT 12')]

    total = query_one(
        "SELECT COUNT(*) c FROM games WHERE sync_status='done' AND price_status IN ('normal','free')"
    )['c']
    updated = query_one('SELECT MAX(last_synced_at) t FROM games')['t']
    new_count = query_one("SELECT COUNT(*) c FROM games WHERE low_badge='new'")['c']
    equal_count = query_one("SELECT COUNT(*) c FROM games WHERE low_badge='equal'")['c']
    on_sale_count = query_one(
        "SELECT COUNT(*) c FROM games WHERE sync_status='done' AND discount_percent > 0"
    )['c']
    try:
        region_count = query_one('SELECT COUNT(DISTINCT app_id) c FROM region_prices')['c']
    except sqlite3.OperationalError:
        region_count = 0
    return render_template('index.html', low_deals=low_deals, top_rated=top_rated,
                           budget=budget, total=total, updated=updated,
                           new_count=new_count, equal_count=equal_count,
                           on_sale_count=on_sale_count, region_count=region_count,
                           q='', mode='home')


@app.route('/games')
def games():
    f = parse_filters(request.args)
    items, total = fetch_games(f)
    items, total, live_items, live_error, live_triggered = _run_live_fallback(f, items, total)
    links, pages, prev_url, next_url = page_links(f['page'], total)

    quick = [
        ('全部', '/games'),
        ('免费', '/games?free_only=1'),
        ('打折', '/games?on_sale=1'),
        ('平史低', '/games?low=equal'),
        ('新史低', '/games?low=new'),
    ]

    live_search_url = None
    if f['q'] and not live_triggered:
        live_args = _normalized_args()
        live_args['live'] = ['1']
        live_args.pop('page', None)
        live_search_url = build_query(live_args)

    alias_terms = expand_query_terms(f['q'])[1:] if f['q'] else []

    return render_template('list.html', items=items, total=total, page=f['page'],
                           pages=pages, links=links, prev_url=prev_url,
                           next_url=next_url, filters=f, chips=active_chips(f),
                           relax=relax_links(f),
                           genre_opts=genre_options(), review_opts=review_options(),
                           discount_opts=DISCOUNT_LEVELS, sort_opts=SORT_OPTIONS,
                           quick=quick, active_quick=quick_state(f),
                           live_items=live_items, live_error=live_error,
                           live_triggered=live_triggered, live_search_url=live_search_url,
                           alias_terms=alias_terms,
                           q=f['q'], mode='list')


@app.route('/games/<int:app_id>')
def detail(app_id):
    allow_live = request.args.get('live') != '0'
    refresh = request.args.get('refresh') == '1'
    refresh_regions = request.args.get('refresh_regions') == '1'
    sync_notice = ''
    fetch_error = ''
    live_preview = None

    row = query_one('SELECT * FROM games WHERE app_id = ?', (app_id,))
    if refresh and allow_live:
        ok, status, payload, msg = fetch_and_cache_game(get_db(), app_id, force=True)
        if ok and status == 'fetched':
            row = query_one('SELECT * FROM games WHERE app_id = ?', (app_id,))
            sync_notice = msg or '已从 Steam 国区商店实时刷新最新价格与状态。'
        elif ok and status == 'live_only' and payload:
            live_preview = payload
            sync_notice = msg or '已实时获取 Steam 数据。'
        elif msg:
            sync_notice = '实时刷新失败（%s），当前展示本地缓存数据。' % msg
    elif not row and allow_live:
        ok, status, payload, msg = fetch_and_cache_game(get_db(), app_id)
        if ok and status == 'fetched':
            row = query_one('SELECT * FROM games WHERE app_id = ?', (app_id,))
            sync_notice = msg or '该游戏原先不在本地库中，已通过 Steam 实时抓取并自动缓存入库。'
        elif ok and status == 'live_only' and payload:
            live_preview = payload
            sync_notice = msg or '当前展示 Steam 实时数据。'
        elif status == 'error' and msg:
            fetch_error = msg

    if not row and not live_preview:
        http_code = 503 if fetch_error else 404
        return render_template('detail.html', game=None, app_id=app_id,
                               steam_url='https://store.steampowered.com/app/%d/' % app_id,
                               sync_notice='', fetch_error=fetch_error,
                               region_cmp=None, region_error='',
                               q='', mode='detail'), http_code

    if row:
        game = to_game(row)
        snaps = query('SELECT captured_at, price FROM price_snapshots WHERE app_id=? '
                      'ORDER BY captured_at DESC LIMIT 12', (app_id,))
        game['snapshots'] = [dict(s) for s in snaps]
        game['snapshot_count'] = query_one(
            'SELECT COUNT(*) c FROM price_snapshots WHERE app_id=?', (app_id,))['c']
    else:
        game = to_game(live_preview)
        game['snapshots'] = []
        game['snapshot_count'] = 0

    foreign_rows, region_error, fetched_reg = get_or_fetch_region_prices(
        get_db(), app_id, is_free=game['is_free'], allow_live=allow_live,
        force=(refresh or refresh_regions), persist=bool(row),
    )
    if refresh_regions and fetched_reg and not sync_notice:
        sync_notice = '已实时刷新美/日/港/土/乌 5 个海外区最新价格。'
    region_cmp = build_region_comparison(game, foreign_rows, allow_live_rates=allow_live)

    return render_template('detail.html', game=game, app_id=app_id,
                           steam_url='https://store.steampowered.com/app/%d/' % app_id,
                           sync_notice=sync_notice, fetch_error='',
                           region_cmp=region_cmp, region_error=region_error or '',
                           q='', mode='detail')


# ------------------------------------------------------------------ 接口
@app.route('/api/games')
def api_games():
    f = parse_filters(request.args)
    items, total = fetch_games(f)
    payload = {
        'items': items,
        'total': total,
        'page': f['page'],
        'page_size': PAGE_SIZE,
        'has_more': f['page'] * PAGE_SIZE < total,
    }
    if f['q'] and f['live'] == '1':
        raw_live, live_err = search_steam_live(f['q'], limit=18)
        shown_ids = {g['app_id'] for g in items}
        payload['live_items'] = filter_live_items(raw_live, f, shown_ids)
        payload['live_error'] = live_err
    return jsonify(payload)


@app.route('/api/live-search')
def api_live_search():
    q = (request.args.get('q') or '').strip()
    try:
        limit = max(1, min(30, int(request.args.get('limit') or 18)))
    except ValueError:
        limit = 18
    if not q:
        return jsonify({'query': '', 'expanded_terms': [], 'total': 0, 'items': [], 'error': None})
    raw_items, err = search_steam_live(q, limit=limit)
    terms = expand_query_terms(q)
    raw_items = [x for x in raw_items if item_matches_terms(x, terms)]
    items = [to_game(x) for x in raw_items]
    return jsonify({
        'query': q,
        'expanded_terms': terms,
        'total': len(items),
        'items': items,
        'error': err,
    })


@app.route('/api/games/<int:app_id>')
def api_game(app_id):
    allow_live = request.args.get('live') != '0'
    cached_now = False
    row = query_one('SELECT * FROM games WHERE app_id = ?', (app_id,))
    if not row and allow_live:
        ok, status, payload, msg = fetch_and_cache_game(get_db(), app_id)
        if ok and status == 'fetched':
            row = query_one('SELECT * FROM games WHERE app_id = ?', (app_id,))
            cached_now = True
        elif ok and status == 'live_only' and payload:
            return jsonify({'data': to_game(payload), 'cached_now': False, 'notice': msg})
        elif status == 'error':
            return jsonify({'error': {'code': 'STEAM_UPSTREAM_ERROR',
                                      'message': msg or 'Steam 接口暂时不可用'}}), 503
    if not row:
        return jsonify({'error': {'code': 'GAME_NOT_FOUND',
                                  'message': 'AppID %d 不存在' % app_id}}), 404
    game = to_game(row)
    reg_rows = get_cached_region_rows(get_db(), app_id)
    region_cmp = build_region_comparison(game, reg_rows, allow_live_rates=False)
    return jsonify({
        'data': game,
        'cached_now': cached_now,
        'region_prices': region_cmp['rows'],
        'region_summary': region_cmp['summary'],
    })


@app.route('/api/games/<int:app_id>/regions')
def api_game_regions(app_id):
    allow_live = request.args.get('live') != '0'
    refresh = request.args.get('refresh') == '1'
    row = query_one('SELECT * FROM games WHERE app_id = ?', (app_id,))
    if not row and allow_live:
        ok, status, _payload, _msg = fetch_and_cache_game(get_db(), app_id)
        if ok and status == 'fetched':
            row = query_one('SELECT * FROM games WHERE app_id = ?', (app_id,))
    if not row:
        return jsonify({'error': {'code': 'GAME_NOT_FOUND',
                                  'message': 'AppID %d 不存在' % app_id}}), 404
    game = to_game(row)
    foreign_rows, err, _fetched = get_or_fetch_region_prices(
        get_db(), app_id, is_free=game['is_free'], allow_live=allow_live,
        force=refresh, persist=True,
    )
    cmp_data = build_region_comparison(game, foreign_rows, allow_live_rates=allow_live)
    return jsonify({
        'app_id': app_id,
        'name': game['name'],
        'cheapest': cmp_data['cheapest'],
        'summary': cmp_data['summary'],
        'rate_source': cmp_data['rate_source'],
        'updated_at': cmp_data['updated_at'],
        'error': err,
        'regions': cmp_data['rows'],
    })


@app.route('/api/home')
def api_home():
    def pick(sql):
        return [to_game(r) for r in query(sql)]

    return jsonify({
        'new_lows': {'title': '今日新史低', 'items': pick(
            "SELECT * FROM games WHERE low_badge='new' AND sync_status='done' "
            'ORDER BY discount_percent DESC LIMIT 12')},
        'equal_lows': {'title': '平史低热销', 'items': pick(
            "SELECT * FROM games WHERE low_badge='equal' AND sync_status='done' "
            'ORDER BY hot_score DESC LIMIT 12')},
        'budget_picks': {'title': '30 元以下口碑佳作', 'items': pick(
            'SELECT * FROM games WHERE current_price IS NOT NULL AND current_price <= 3000 '
            "AND review_percent >= 80 AND review_count >= 100 AND sync_status='done' "
            'ORDER BY hot_score DESC LIMIT 12')},
    })


@app.route('/api/stats')
def api_stats():
    total = query_one("SELECT COUNT(*) c FROM games WHERE sync_status='done'")['c']
    visible = query_one(
        "SELECT COUNT(*) c FROM games WHERE sync_status='done' AND price_status IN ('normal','free')"
    )['c']
    by_level = {r['review_level'] or 'none': r['c'] for r in query(
        "SELECT review_level, COUNT(*) c FROM games WHERE sync_status='done' GROUP BY 1")}
    by_badge = {r['low_badge'] or 'none': r['c'] for r in query(
        "SELECT low_badge, COUNT(*) c FROM games WHERE sync_status='done' GROUP BY 1")}
    return jsonify({
        'total': total,
        'visible': visible,
        'by_review_level': by_level,
        'by_badge': by_badge,
    })


@app.route('/healthz')
def healthz():
    """给公网穿透/监控用的存活探针，不查库。"""
    return jsonify({'status': 'ok'})


if __name__ == '__main__':
    app.run(host='127.0.0.1', port=5000, debug=True)
