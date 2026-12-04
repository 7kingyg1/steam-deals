# -*- coding: utf-8 -*-
"""Steam 跨区比价模块：支持国区 + 美/日/港/土/乌 5 个海外区价格采集、汇率折算与按需缓存。

特点：
    1. 5 个代表性海外区：美区(US)、日区(JP)、港区(HK)、土耳其区(TR/MENA-USD)、乌克兰区(UA)
    2. 批量采集走 Steam appdetails?filters=price_overview（一次可查 35 款，速度提升数十倍）
    3. 详情页按需补全走 5 线程并发抓取（约 0.8s 完成），自动落库 region_prices 表，只读磁盘亦安全降级
    4. 参考汇率默认内置最新基准值，有网时每 12 小时自动刷新一次，离线可用

CLI 用法：
    python regions.py --top 600             # 为库内热度最高的 600 款游戏预置 5 个海外区价格
    python regions.py --ids 292030,1174180  # 指定 AppID 抓取海外区价格
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import sys
import threading
import time

import requests

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / 'steam.db'
CN_TZ = timezone(timedelta(hours=8))

STEAM_DETAILS_URL = 'https://store.steampowered.com/api/appdetails'
RATE_API_URL = 'https://open.er-api.com/v6/latest/CNY'
HEADERS = {
    'User-Agent': (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
        'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36'
    ),
}

# (region_code, 中文名, 标识, 默认币种)
FOREIGN_REGIONS = [
    ('us', '美区', 'US', 'USD'),
    ('jp', '日区', 'JP', 'JPY'),
    ('hk', '港区', 'HK', 'HKD'),
    ('tr', '土耳其区', 'TR', 'USD'),
    ('ua', '乌克兰区', 'UA', 'UAH'),
]
REGION_META = {
    'cn': ('国区', 'CN', 'CNY'),
    **{code: (name, tag, cur) for code, name, tag, cur in FOREIGN_REGIONS},
}

# 1 单位外币折合人民币（CNY）的参考基准汇率（2026-12-04，联网时自动刷新）
DEFAULT_RATES_TO_CNY = {
    'CNY': 1.0,
    'USD': 6.6734,
    'JPY': 0.0415,
    'HKD': 0.8519,
    'UAH': 0.1472,
    'EUR': 7.2169,
    'GBP': 8.6538,
    'RUB': 0.0802,
    'TWD': 0.2120,
    'KRW': 0.0046,
    'TRY': 0.1800,
}

_RATE_TTL = 12 * 3600
_rate_lock = threading.Lock()
_rate_cache = {
    'ts': 0.0,
    'rates': dict(DEFAULT_RATES_TO_CNY),
    'source': '参考基准汇率',
}

REGION_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS region_prices (
    app_id           INTEGER NOT NULL,
    region           TEXT    NOT NULL,
    currency         TEXT    NOT NULL,
    current_price    INTEGER,
    original_price   INTEGER,
    discount_percent INTEGER DEFAULT 0,
    formatted_price  TEXT,
    formatted_orig   TEXT,
    cny_equiv        INTEGER,
    price_status     TEXT    DEFAULT 'normal',
    updated_at       TEXT    NOT NULL,
    PRIMARY KEY (app_id, region),
    FOREIGN KEY (app_id) REFERENCES games(app_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_region_app ON region_prices(app_id);
"""


def now_str():
    return datetime.now(CN_TZ).strftime('%Y-%m-%d %H:%M:%S')


def ensure_region_table(conn):
    conn.executescript(REGION_TABLE_SQL)


def get_cny_rates(allow_live=True):
    """返回 (rates_to_cny: dict, source_label: str)。失败时无缝使用内置参考汇率。"""
    now = time.monotonic()
    with _rate_lock:
        if not allow_live or (now - _rate_cache['ts'] < _RATE_TTL and _rate_cache['ts'] > 0):
            return dict(_rate_cache['rates']), _rate_cache['source']

    if allow_live:
        try:
            resp = requests.get(RATE_API_URL, headers=HEADERS, timeout=4)
            if resp.status_code == 200:
                data = resp.json()
                raw_rates = data.get('rates') or {}
                if raw_rates.get('USD'):
                    updated = dict(DEFAULT_RATES_TO_CNY)
                    for cur, per_cny in raw_rates.items():
                        if per_cny and per_cny > 0:
                            updated[cur] = round(1.0 / float(per_cny), 6)
                    updated['CNY'] = 1.0
                    with _rate_lock:
                        _rate_cache['ts'] = now
                        _rate_cache['rates'] = updated
                        _rate_cache['source'] = '实时参考汇率（%s）' % now_str()[:10]
                    return dict(updated), _rate_cache['source']
        except Exception:  # noqa: BLE001
            pass

    with _rate_lock:
        _rate_cache['ts'] = now
        return dict(_rate_cache['rates']), _rate_cache['source']


def to_cny_cents(raw_steam_amount, currency, rates):
    """Steam price_overview.final 统一为实际金额 × 100，乘以汇率即得人民币分。"""
    if raw_steam_amount is None:
        return None
    if raw_steam_amount == 0:
        return 0
    rate = rates.get((currency or '').upper())
    if not rate:
        return None
    return int(round(raw_steam_amount * rate))


def format_cny(cents):
    if cents is None:
        return '--'
    if cents == 0:
        return '免费'
    yuan = cents / 100.0
    return '¥%d' % yuan if cents % 100 == 0 else '¥%.2f' % yuan


def _parse_region_node(app_id, region, default_cur, node, is_free, rates, ts):
    if not node or not node.get('success'):
        return {
            'app_id': app_id,
            'region': region,
            'currency': default_cur,
            'current_price': None,
            'original_price': None,
            'discount_percent': 0,
            'formatted_price': '暂无售价',
            'formatted_orig': '',
            'cny_equiv': None,
            'price_status': 'unavailable',
            'updated_at': ts,
        }
    data = node.get('data')
    po = data.get('price_overview') if isinstance(data, dict) else None
    if not po:
        if is_free:
            return {
                'app_id': app_id,
                'region': region,
                'currency': default_cur,
                'current_price': 0,
                'original_price': 0,
                'discount_percent': 0,
                'formatted_price': '免费',
                'formatted_orig': '',
                'cny_equiv': 0,
                'price_status': 'free',
                'updated_at': ts,
            }
        return {
            'app_id': app_id,
            'region': region,
            'currency': default_cur,
            'current_price': None,
            'original_price': None,
            'discount_percent': 0,
            'formatted_price': '暂无售价',
            'formatted_orig': '',
            'cny_equiv': None,
            'price_status': 'unavailable',
            'updated_at': ts,
        }

    cur_code = (po.get('currency') or default_cur).upper()
    final_val = po.get('final')
    orig_val = po.get('initial')
    disc = int(po.get('discount_percent') or 0)
    fmt_final = (po.get('final_formatted') or '').strip()
    fmt_orig = (po.get('initial_formatted') or '').strip()
    cny_equiv = to_cny_cents(final_val, cur_code, rates)

    return {
        'app_id': app_id,
        'region': region,
        'currency': cur_code,
        'current_price': final_val,
        'original_price': orig_val,
        'discount_percent': disc,
        'formatted_price': fmt_final or ('%s %.2f' % (cur_code, (final_val or 0) / 100.0)),
        'formatted_orig': fmt_orig,
        'cny_equiv': cny_equiv,
        'price_status': 'free' if final_val == 0 and disc == 0 else 'normal',
        'updated_at': ts,
    }


def _fetch_one_region(app_ids, region, timeout=10):
    params = {
        'appids': ','.join(str(x) for x in app_ids),
        'cc': region,
        'filters': 'price_overview',
    }
    resp = requests.get(STEAM_DETAILS_URL, params=params, headers=HEADERS, timeout=timeout)
    if resp.status_code != 200:
        raise RuntimeError('HTTP %d' % resp.status_code)
    return resp.json()


def save_region_rows(conn, rows):
    if not rows:
        return
    ensure_region_table(conn)
    conn.executemany(
        'INSERT INTO region_prices '
        '(app_id, region, currency, current_price, original_price, discount_percent, '
        'formatted_price, formatted_orig, cny_equiv, price_status, updated_at) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?) '
        'ON CONFLICT(app_id, region) DO UPDATE SET '
        'currency=excluded.currency, current_price=excluded.current_price, '
        'original_price=excluded.original_price, discount_percent=excluded.discount_percent, '
        'formatted_price=excluded.formatted_price, formatted_orig=excluded.formatted_orig, '
        'cny_equiv=excluded.cny_equiv, price_status=excluded.price_status, '
        'updated_at=excluded.updated_at',
        [
            (
                r['app_id'], r['region'], r['currency'], r['current_price'],
                r['original_price'], r['discount_percent'], r['formatted_price'],
                r['formatted_orig'], r['cny_equiv'], r['price_status'], r['updated_at'],
            )
            for r in rows
        ],
    )
    conn.commit()


def fetch_regions_for_app(app_id, is_free=False, timeout=7):
    """5 线程并发拉取单款游戏的 5 个海外区价格，返回 (rows_list, errors_list)。"""
    rates, _ = get_cny_rates(allow_live=True)
    ts = now_str()
    if is_free:
        return [
            {
                'app_id': app_id, 'region': code, 'currency': cur,
                'current_price': 0, 'original_price': 0, 'discount_percent': 0,
                'formatted_price': '免费', 'formatted_orig': '',
                'cny_equiv': 0, 'price_status': 'free', 'updated_at': ts,
            }
            for code, _name, _tag, cur in FOREIGN_REGIONS
        ], []

    rows = []
    errors = []
    with ThreadPoolExecutor(max_workers=len(FOREIGN_REGIONS)) as pool:
        futures = {
            pool.submit(_fetch_one_region, [app_id], code, timeout): (code, cur)
            for code, _name, _tag, cur in FOREIGN_REGIONS
        }
        for fut in as_completed(futures):
            code, default_cur = futures[fut]
            try:
                payload = fut.result()
                node = payload.get(str(app_id)) or {}
                rows.append(_parse_region_node(app_id, code, default_cur, node, False, rates, ts))
            except Exception as exc:  # noqa: BLE001
                errors.append('%s(%s)' % (code.upper(), type(exc).__name__))
    return rows, errors


def get_cached_region_rows(conn, app_id):
    try:
        rows = conn.execute(
            'SELECT * FROM region_prices WHERE app_id = ?', (app_id,)
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        return []


def get_or_fetch_region_prices(conn, app_id, is_free=False, allow_live=True, force=False, persist=True):
    """优先读本地 region_prices 缓存；缺失或 force=True 时并发实时抓取并缓存入库。"""
    cached = get_cached_region_rows(conn, app_id)
    if not force and len(cached) >= len(FOREIGN_REGIONS):
        return cached, None, False
    if not allow_live:
        return cached, None, False

    fetched, errors = fetch_regions_for_app(app_id, is_free=is_free)
    if fetched and persist:
        try:
            save_region_rows(conn, fetched)
            cached = get_cached_region_rows(conn, app_id)
        except sqlite3.OperationalError:
            # 磁盘只读或尚未入 games 主表（如搜索快照只读预览）时直接用内存结果
            cached = fetched
    elif fetched:
        cached = fetched

    err_msg = ('部分区域获取超时：' + '、'.join(errors)) if errors else None
    return cached, err_msg, bool(fetched)


def build_region_comparison(cn_game, foreign_rows, allow_live_rates=False):
    """把国区与 5 个海外区组装成按折合人民币排序的比价数据结构。"""
    rates, rate_source = get_cny_rates(allow_live=allow_live_rates)

    cn_price = cn_game.get('current_price')
    cn_status = cn_game.get('price_status') or 'normal'
    cn_disc = int(cn_game.get('discount_percent') or 0)
    cn_row = {
        'region': 'cn',
        'region_name': '国区',
        'region_tag': 'CN',
        'currency': 'CNY',
        'current_price': cn_price,
        'original_price': cn_game.get('original_price'),
        'discount_percent': cn_disc,
        'formatted_price': cn_game.get('price_text') or format_cny(cn_price),
        'formatted_orig': cn_game.get('original_text') or '',
        'cny_equiv': 0 if cn_status == 'free' else cn_price,
        'cny_text': '免费' if cn_status == 'free' else format_cny(cn_price),
        'price_status': cn_status,
        'updated_at': cn_game.get('last_synced_at') or '',
        'is_cn': True,
    }

    by_code = {r['region']: r for r in foreign_rows}
    all_rows = [cn_row]
    latest_ts = cn_row['updated_at']

    for code, name, tag, default_cur in FOREIGN_REGIONS:
        raw = by_code.get(code)
        if not raw:
            continue
        cny_val = raw.get('cny_equiv')
        if cny_val is None and raw.get('current_price') is not None:
            cny_val = to_cny_cents(raw.get('current_price'), raw.get('currency'), rates)
        status = raw.get('price_status') or 'normal'
        ts = raw.get('updated_at') or ''
        if ts and ts > latest_ts:
            latest_ts = ts
        all_rows.append({
            'region': code,
            'region_name': name,
            'region_tag': tag,
            'currency': raw.get('currency') or default_cur,
            'current_price': raw.get('current_price'),
            'original_price': raw.get('original_price'),
            'discount_percent': int(raw.get('discount_percent') or 0),
            'formatted_price': raw.get('formatted_price') or '--',
            'formatted_orig': raw.get('formatted_orig') or '',
            'cny_equiv': 0 if status == 'free' else cny_val,
            'cny_text': '免费' if status == 'free' else format_cny(cny_val),
            'price_status': status,
            'updated_at': ts,
            'is_cn': False,
        })

    # 按折合人民币从低到高排，暂无售价放最后；同价时国区优先
    all_rows.sort(key=lambda r: (
        1 if r['cny_equiv'] is None else 0,
        r['cny_equiv'] if r['cny_equiv'] is not None else 10**12,
        0 if r['is_cn'] else 1,
    ))

    priced = [r for r in all_rows if r['cny_equiv'] is not None and r['price_status'] in ('normal', 'free')]
    min_cny = priced[0]['cny_equiv'] if priced else None
    max_cny = max((r['cny_equiv'] for r in priced if r['cny_equiv'] is not None), default=0)
    cn_base = cn_row['cny_equiv']

    for r in all_rows:
        cny_v = r['cny_equiv']
        r['is_cheapest'] = (min_cny is not None and cny_v is not None and cny_v == min_cny)
        if cny_v is not None and max_cny and max_cny > 0:
            r['bar_width'] = max(8, min(100, int(round(cny_v / max_cny * 100))))
        else:
            r['bar_width'] = 0
        if r['is_cn']:
            r['diff_percent'] = 0.0
            r['diff_text'] = '基准（国区）'
            r['diff_class'] = 'diff-cn'
        elif cny_v is None or r['price_status'] == 'unavailable':
            r['diff_percent'] = None
            r['diff_text'] = '锁区 / 无售价'
            r['diff_class'] = 'diff-na'
        elif cn_base is None or cn_base == 0:
            r['diff_percent'] = None
            r['diff_text'] = '免费' if cny_v == 0 else '—'
            r['diff_class'] = 'diff-eq'
        else:
            diff_pct = round((cny_v - cn_base) / cn_base * 100.0, 1)
            r['diff_percent'] = diff_pct
            if abs(diff_pct) < 0.5:
                r['diff_text'] = '与国区基本持平'
                r['diff_class'] = 'diff-eq'
            elif diff_pct < 0:
                r['diff_text'] = '比国区便宜 %.1f%%' % abs(diff_pct)
                r['diff_class'] = 'diff-cheaper'
            else:
                r['diff_text'] = '比国区贵 %.1f%%' % diff_pct
                r['diff_class'] = 'diff-higher'

    # 生成一句话比价结论
    cheapest = priced[0] if priced else None
    summary = ''
    if cheapest and len(priced) >= 2:
        if cheapest['is_cn']:
            us_row = next((r for r in priced if r['region'] == 'us'), None)
            if us_row and us_row['cny_equiv'] and cn_base and us_row['cny_equiv'] > cn_base:
                save_pct = round((1 - cn_base / us_row['cny_equiv']) * 100.0, 1)
                summary = '当前 %d 个可售区中「国区」最低（%s），比美区便宜 %.1f%%。' % (
                    len(priced), cn_row['cny_text'], save_pct)
            else:
                summary = '当前 %d 个可售区中「国区」最低（%s）。' % (len(priced), cn_row['cny_text'])
        else:
            cn_rank = next((idx + 1 for idx, r in enumerate(priced) if r['is_cn']), None)
            if cn_rank:
                summary = '当前 %d 个可售区中「%s」最低（折合 %s），国区排第 %d（%s）。' % (
                    len(priced), cheapest['region_name'], cheapest['cny_text'], cn_rank, cn_row['cny_text'])
            else:
                summary = '当前 %d 个可售区中「%s」最低（折合 %s）。' % (
                    len(priced), cheapest['region_name'], cheapest['cny_text'])

    return {
        'rows': all_rows,
        'cheapest': cheapest['region'] if cheapest else None,
        'summary': summary,
        'rate_source': rate_source,
        'updated_at': latest_ts,
        'foreign_count': len(all_rows) - 1,
    }


def batch_collect(conn, app_rows, batch_size=35, sleep=0.6):
    """按批次为多款游戏抓取 5 个海外区价格，每批每区只发 1 次 HTTP 请求。"""
    ensure_region_table(conn)
    rates, rate_source = get_cny_rates(allow_live=True)
    print('汇率已载入：%s（USD=%.4f, JPY=%.4f, HKD=%.4f, UAH=%.4f）' % (
        rate_source, rates['USD'], rates['JPY'], rates['HKD'], rates['UAH']), flush=True)

    free_apps = [r for r in app_rows if r['is_free']]
    paid_apps = [r for r in app_rows if not r['is_free']]
    ts = now_str()

    if free_apps:
        free_rows = [
            {
                'app_id': r['app_id'], 'region': code, 'currency': cur,
                'current_price': 0, 'original_price': 0, 'discount_percent': 0,
                'formatted_price': '免费', 'formatted_orig': '',
                'cny_equiv': 0, 'price_status': 'free', 'updated_at': ts,
            }
            for r in free_apps
            for code, _name, _tag, cur in FOREIGN_REGIONS
        ]
        save_region_rows(conn, free_rows)
        print('免费游戏直接写入 %d 款 × 5 区' % len(free_apps), flush=True)

    total_batches = (len(paid_apps) + batch_size - 1) // batch_size
    written = 0
    for b_idx in range(total_batches):
        chunk = paid_apps[b_idx * batch_size:(b_idx + 1) * batch_size]
        ids = [r['app_id'] for r in chunk]
        batch_rows = []
        ts = now_str()

        for code, _name, _tag, default_cur in FOREIGN_REGIONS:
            payload = None
            for attempt in range(1, 4):
                try:
                    payload = _fetch_one_region(ids, code, timeout=15)
                    break
                except Exception as exc:  # noqa: BLE001
                    wait = 20 if '429' in str(exc) else 3 * attempt
                    print('  [%d/%d][%s] 重试 %d/3（%s），等待 %ds' % (
                        b_idx + 1, total_batches, code, attempt, exc, wait), flush=True)
                    time.sleep(wait)
            if payload is None:
                continue
            for aid in ids:
                node = payload.get(str(aid)) or {}
                batch_rows.append(_parse_region_node(aid, code, default_cur, node, False, rates, ts))
            time.sleep(sleep)

        if batch_rows:
            save_region_rows(conn, batch_rows)
            written += len(batch_rows)
        print('批次 %d/%d 完成（%d 款，累计写入 %d 条区域价）' % (
            b_idx + 1, total_batches, len(chunk), written), flush=True)

    return written


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')

    ap = argparse.ArgumentParser(description='批量采集 Steam 海外 5 区价格（US/JP/HK/TR/UA）')
    ap.add_argument('--top', type=int, default=500, help='按热度预置前 N 款热门游戏')
    ap.add_argument('--ids', default='', help='指定 AppID，逗号分隔')
    ap.add_argument('--batch-size', type=int, default=35)
    ap.add_argument('--sleep', type=float, default=0.5)
    ap.add_argument('--force', action='store_true', help='忽略已缓存记录全部重抓')
    ap.add_argument('--db', default=str(DB_PATH))
    args = ap.parse_args()

    conn = sqlite3.connect(args.db, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    ensure_region_table(conn)

    if args.ids:
        id_list = [int(x.strip()) for x in args.ids.split(',') if x.strip().isdigit()]
        targets = conn.execute(
            'SELECT app_id, is_free FROM games WHERE app_id IN (%s)' % ','.join('?' * len(id_list)),
            id_list,
        ).fetchall()
    else:
        targets = conn.execute(
            "SELECT app_id, is_free FROM games WHERE sync_status='done' "
            "AND price_status IN ('normal','free') "
            'ORDER BY hot_score DESC, review_count DESC LIMIT ?',
            (args.top,),
        ).fetchall()

    if not args.force:
        done_ids = {
            r[0] for r in conn.execute(
                'SELECT app_id FROM region_prices GROUP BY app_id HAVING COUNT(*) >= ?',
                (len(FOREIGN_REGIONS),),
            )
        }
        targets = [r for r in targets if r['app_id'] not in done_ids]

    print('待采集海外 5 区价格：%d 款游戏' % len(targets), flush=True)
    if targets:
        batch_collect(conn, targets, batch_size=args.batch_size, sleep=args.sleep)

    cnt_games = conn.execute('SELECT COUNT(DISTINCT app_id) FROM region_prices').fetchone()[0]
    cnt_rows = conn.execute('SELECT COUNT(*) FROM region_prices').fetchone()[0]
    print('\n当前 region_prices 共覆盖 %d 款游戏（%d 条海外区价格）' % (cnt_games, cnt_rows))
    conn.close()


if __name__ == '__main__':
    main()
