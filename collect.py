# -*- coding: utf-8 -*-
"""Steam 国区查价找游网站 · 第 2 步：采集骨架

功能：
    1. 建库（schema.sql）
    2. 按 AppID 逐个调用 Steam appdetails，落地价格、类型、语言、发售日
    3. 维护历史最低价 previous_low / historical_low / low_badge
    4. 价格变化时追加快照
    5. 限速 + 失败重试 + 断点续采

用法：
    python collect.py --init                      # 只建表
    python collect.py --limit 50                  # 采集种子清单里的前 50 款
    python collect.py --ids 730,570,1145360       # 指定 AppID
    python collect.py --limit 500 --sleep 1.5     # 扩量
    python collect.py --stats                     # 看当前库的采集情况

说明：
    评分档（特别好评 / 多半好评）来自 CheapShark，第 3 步补齐，本脚本先留空。
"""

import argparse
import math
import re
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

from ratings import REVIEW_LEVEL_CN, map_review_level

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / 'steam.db'
SCHEMA_PATH = BASE_DIR / 'schema.sql'
SEED_PATH = BASE_DIR / 'seeds' / 'appids.txt'

CN_TZ = timezone(timedelta(hours=8))
STEAM_DETAILS = 'https://store.steampowered.com/api/appdetails'
HEADERS = {
    'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                   'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36'),
    'Accept-Language': 'zh-CN,zh;q=0.9',
}

MODE_MAP = {2: 'single', 1: 'multi', 9: 'coop', 38: 'online_coop', 49: 'pvp'}

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')


# ------------------------------------------------------------------ 小工具
def now_str():
    return datetime.now(CN_TZ).strftime('%Y-%m-%d %H:%M:%S')


def today_str():
    return date.today().isoformat()


def log(msg):
    print(msg, flush=True)


class Pacer:
    """两次请求之间至少间隔 interval 秒，就是全套限速方案。"""

    def __init__(self, interval):
        self.interval = max(0.0, interval)
        self.last = 0.0

    def wait(self):
        gap = self.interval - (time.monotonic() - self.last)
        if gap > 0:
            time.sleep(gap)
        self.last = time.monotonic()


# ------------------------------------------------------------------ 数据库
def connect(db_path):
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    return conn


def init_db(conn):
    sql = SCHEMA_PATH.read_text(encoding='utf-8')
    conn.executescript(sql)
    conn.commit()


# ------------------------------------------------------------------ 采集
def fetch_appdetails(session, app_id, pacer, retries=3):
    """返回 appdetails 的 data 字典；游戏不存在/已下架返回 None。"""
    params = {'appids': app_id, 'cc': 'cn', 'l': 'schinese'}
    for attempt in range(1, retries + 1):
        pacer.wait()
        try:
            resp = session.get(STEAM_DETAILS, params=params, headers=HEADERS, timeout=25)
        except requests.RequestException as exc:
            if attempt == retries:
                raise
            backoff = 5 * attempt
            log('  网络异常(%s)，%ds 后重试 %d/%d' % (type(exc).__name__, backoff, attempt, retries))
            time.sleep(backoff)
            continue

        if resp.status_code == 429:
            wait = 60
            log('  触发限流 429，暂停 %ds' % wait)
            time.sleep(wait)
            continue
        if resp.status_code >= 500:
            if attempt == retries:
                raise RuntimeError('HTTP %d' % resp.status_code)
            time.sleep(10 * attempt)
            continue
        if resp.status_code != 200:
            raise RuntimeError('HTTP %d' % resp.status_code)

        try:
            payload = resp.json()
        except ValueError:
            if attempt == retries:
                raise RuntimeError('返回不是 JSON')
            time.sleep(5 * attempt)
            continue

        node = payload.get(str(app_id)) or {}
        if not node.get('success'):
            return None
        return node.get('data') or {}

    raise RuntimeError('超过最大重试次数')


def parse_release(text):
    if not text:
        return None
    m = re.search(r'(\d{4})\D+(\d{1,2})\D+(\d{1,2})', text)
    if not m:
        return None
    y, mo, d = (int(x) for x in m.groups())
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        return None


def parse_appdetails(app_id, d):
    item_type = (d.get('type') or 'game').lower()
    if item_type != 'game':
        return None

    is_free = 1 if d.get('is_free') else 0
    po = d.get('price_overview') or {}
    coming_soon = bool((d.get('release_date') or {}).get('coming_soon'))

    if is_free:
        status, cur, orig, disc = 'free', 0, 0, 0
    elif po:
        status = 'normal'
        cur = po.get('final')
        orig = po.get('initial')
        disc = int(po.get('discount_percent') or 0)
    elif coming_soon:
        status, cur, orig, disc = 'coming_soon', None, None, 0
    else:
        status, cur, orig, disc = 'unavailable', None, None, 0

    genres = [g.get('description') for g in (d.get('genres') or []) if g.get('description')]
    modes = []
    for c in (d.get('categories') or []):
        code = MODE_MAP.get(c.get('id'))
        if code and code not in modes:
            modes.append(code)

    langs = (d.get('supported_languages') or '').lower()
    schinese = 1 if ('简体中文' in langs or 'simplified chinese' in langs
                     or 'schinese' in langs) else 0

    rec = d.get('recommendations') or {}
    review_count = rec.get('total') if rec.get('total') else None
    meta = (d.get('metacritic') or {}).get('score')

    return {
        'app_id': app_id,
        'name': d.get('name') or str(app_id),
        'item_type': item_type,
        'is_free': is_free,
        'price_status': status,
        'current_price': cur,
        'original_price': orig,
        'discount_percent': disc,
        'genres': ','.join(dict.fromkeys(genres)),
        'modes': ','.join(modes),
        'schinese': schinese,
        'header_image': d.get('header_image'),
        'short_description': (d.get('short_description') or '')[:300],
        'release_date': parse_release((d.get('release_date') or {}).get('date')),
        'metacritic': meta,
        'review_count': review_count,
        'review_level': None,
        'review_percent': None,
    }


def load_ratings(path):
    """读取 CheapShark 候选池，返回 appid(str) → 评分记录。"""
    if not path or not Path(path).exists():
        return {}
    import json
    pool = json.loads(Path(path).read_text(encoding='utf-8'))
    return pool.get('items', {})


def attach_rating(item, rec):
    """把 CheapShark 的评分档并到 Steam 数据上；Steam 没有的字段由它补。"""
    if not rec:
        return item
    level = rec.get('review_level')
    if level:
        item['review_level'] = level
    if rec.get('review_percent') is not None:
        item['review_percent'] = rec.get('review_percent')
    if rec.get('review_count'):
        item['review_count'] = rec.get('review_count')
    return item


def classify_badge(cur, low, prev_low, status):
    """四类史低结论；顺序不能改：先比上一次史低。"""
    if status != 'normal' or cur is None or low is None:
        return None
    if prev_low is not None and cur < prev_low:
        return 'new'
    if cur == low:
        return 'equal'
    if cur <= round(low * 1.1):
        return 'near'
    return 'above'


def calc_hot(review_count, discount_percent, release_date, review_percent):
    rc = review_count or 0
    scale = min(math.log10(rc + 1) / 6, 1.0)
    disc = (discount_percent or 0) / 100.0
    days = 3650
    if release_date:
        try:
            days = max(0, (date.today() - date.fromisoformat(release_date)).days)
        except ValueError:
            days = 3650
    fresh = math.exp(-days / 365.0)
    rate = (review_percent or 0) / 100.0
    return round(0.45 * scale + 0.25 * disc + 0.20 * fresh + 0.10 * rate, 4)


def upsert_game(conn, item):
    """写当前状态，并按正确顺序更新史低、追加价格快照。"""
    app_id = item['app_id']
    row = conn.execute(
        'SELECT current_price, historical_low, previous_low, low_date FROM games WHERE app_id = ?',
        (app_id,)).fetchone()

    old_price = row['current_price'] if row else None
    old_low = row['historical_low'] if row else None
    old_prev = row['previous_low'] if row else None
    old_date = row['low_date'] if row else None

    cur = item['current_price']
    if cur is not None and cur > 0 and (old_low is None or cur < old_low):
        new_low, new_prev, new_date = cur, old_low, today_str()
    else:
        new_low, new_prev, new_date = old_low, old_prev, old_date

    badge = classify_badge(cur, new_low, new_prev, item['price_status'])
    hot = calc_hot(item['review_count'], item['discount_percent'],
                   item['release_date'], item['review_percent'])

    params = (
        item['name'], item['item_type'], item['is_free'], item['price_status'],
        cur, item['original_price'], item['discount_percent'],
        new_low, new_prev, new_date, badge,
        item['review_level'], item['review_percent'],
        item['genres'], item['modes'], item['schinese'],
        item['header_image'], item['short_description'], item['release_date'],
        item['metacritic'], item['review_count'], hot, now_str(), app_id,
    )

    if row:
        conn.execute(
            'UPDATE games SET name=?, item_type=?, is_free=?, price_status=?, '
            'current_price=?, original_price=?, discount_percent=?, '
            'historical_low=?, previous_low=?, low_date=?, low_badge=?, '
            'review_level=?, review_percent=?, '
            'genres=?, modes=?, schinese=?, header_image=?, short_description=?, '
            'release_date=?, metacritic=?, review_count=?, hot_score=?, '
            "last_synced_at=?, sync_status='done', last_error=NULL WHERE app_id=?",
            params)
    else:
        conn.execute(
            'INSERT INTO games (name, item_type, is_free, price_status, current_price, '
            'original_price, discount_percent, historical_low, previous_low, low_date, '
            'low_badge, review_level, review_percent, genres, modes, schinese, '
            'header_image, short_description, release_date, metacritic, review_count, '
            'hot_score, last_synced_at, sync_status, app_id) '
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'done',?)",
            params)

    if cur is not None and cur != old_price:
        conn.execute(
            'INSERT INTO price_snapshots (app_id, captured_at, price, original_price, '
            'discount_percent) VALUES (?,?,?,?,?)',
            (app_id, now_str(), cur, item['original_price'], item['discount_percent']))

    conn.commit()
    return badge


def load_ids(args):
    if args.ids:
        raw = args.ids.replace(' ', '')
        ids = [int(x) for x in raw.split(',') if x]
    elif args.ids_file:
        text = Path(args.ids_file).read_text(encoding='utf-8')
        ids = [int(x) for x in re.findall(r'\d+', text)]
    else:
        text = SEED_PATH.read_text(encoding='utf-8')
        ids = [int(x) for x in re.findall(r'\d+', text)]

    seen, uniq = set(), []
    for i in ids:
        if i not in seen:
            seen.add(i)
            uniq.append(i)
    if args.limit and args.limit > 0:
        uniq = uniq[:args.limit]
    return uniq


def should_skip(conn, app_id, refresh_hours, force):
    if force:
        return False
    row = conn.execute(
        'SELECT sync_status, last_synced_at FROM games WHERE app_id=?', (app_id,)).fetchone()
    if not row or row['sync_status'] != 'done' or not row['last_synced_at']:
        return False
    try:
        last = datetime.strptime(row['last_synced_at'], '%Y-%m-%d %H:%M:%S').replace(tzinfo=CN_TZ)
    except ValueError:
        return False
    return (datetime.now(CN_TZ) - last) < timedelta(hours=refresh_hours)


def collect(conn, ids, sleep, refresh_hours, force, ratings=None):
    session = requests.Session()
    pacer = Pacer(sleep)
    ratings = ratings or {}
    done = skipped = failed = 0

    for idx, app_id in enumerate(ids, 1):
        prefix = '[%d/%d] %d' % (idx, len(ids), app_id)
        if should_skip(conn, app_id, refresh_hours, force):
            skipped += 1
            log('%s 跳过（%d 小时内已同步）' % (prefix, refresh_hours))
            continue

        try:
            data = fetch_appdetails(session, app_id, pacer)
            if data is None:
                conn.execute(
                    'INSERT INTO games (app_id, name, price_status, sync_status, last_error, '
                    "last_synced_at) VALUES (?,?, 'unavailable', 'skipped', 'appdetails 无数据', ?) "
                    'ON CONFLICT(app_id) DO UPDATE SET price_status=?, sync_status=?, '
                    "last_error='appdetails 无数据', last_synced_at=?",
                    (app_id, str(app_id), now_str(),
                     'unavailable', 'skipped', now_str()))
                conn.commit()
                skipped += 1
                log('%s 无数据（下架/锁区/AppID 无效）' % prefix)
                continue

            item = parse_appdetails(app_id, data)
            if item is None:
                skipped += 1
                log('%s 非游戏（dlc/demo/软件），跳过' % prefix)
                continue
            attach_rating(item, ratings.get(str(app_id)))

            badge = upsert_game(conn, item)
            done += 1
            price = '免费' if item['price_status'] == 'free' else (
                '--' if item['current_price'] is None else '¥%.2f' % (item['current_price'] / 100))
            log('%s %-22s %s %s %s' % (
                prefix, item['name'][:20], price,
                ('-%d%%' % item['discount_percent']) if item['discount_percent'] else '   ',
                badge or ''))
        except Exception as exc:  # noqa: BLE001
            failed += 1
            conn.execute(
                'INSERT INTO games (app_id, name, sync_status, last_error, last_synced_at) '
                "VALUES (?,?, 'failed', ?, ?) ON CONFLICT(app_id) DO UPDATE SET "
                "sync_status='failed', last_error=?, last_synced_at=?",
                (app_id, str(app_id), str(exc)[:200], now_str(), str(exc)[:200], now_str()))
            conn.commit()
            log('%s 失败：%s' % (prefix, exc))

    return done, skipped, failed


# ------------------------------------------------------------------ 统计
def apply_ratings(conn, path):
    """把 CheapShark 池里的评分档回填到已有记录，不发任何网络请求。"""
    ratings = load_ratings(path)
    if not ratings:
        log('没有可用的评分数据：%s' % path)
        return 0
    n = 0
    for app_id, rec in ratings.items():
        level = rec.get('review_level')
        if not level:
            continue
        cur = conn.execute(
            'UPDATE games SET review_level=?, review_percent=?, '
            'review_count=COALESCE(?, review_count) WHERE app_id=?',
            (level, rec.get('review_percent'), rec.get('review_count'), int(app_id)))
        n += cur.rowcount
    conn.commit()
    return n


def print_stats(conn):
    total = conn.execute('SELECT COUNT(*) c FROM games').fetchone()['c']
    done = conn.execute("SELECT COUNT(*) c FROM games WHERE sync_status='done'").fetchone()['c']
    with_price = conn.execute('SELECT COUNT(*) c FROM games WHERE current_price > 0').fetchone()['c']
    print('\n== 采集情况 ==')
    print('总记录 %d 条，已同步 %d 条，有付费价格 %d 条' % (total, done, with_price))

    print('\n== 价格状态 ==')
    for r in conn.execute('SELECT price_status, COUNT(*) c FROM games GROUP BY 1 ORDER BY c DESC'):
        print('  %-12s %d' % (r['price_status'], r['c']))

    print('\n== 史低结论 ==')
    for r in conn.execute("SELECT COALESCE(low_badge,'（无）') b, COUNT(*) c "
                          'FROM games GROUP BY 1 ORDER BY c DESC'):
        print('  %-8s %d' % (r['b'], r['c']))

    print('\n== 评分档 ==')
    for r in conn.execute("SELECT COALESCE(review_level,'（无）') lv, COUNT(*) c "
                          'FROM games GROUP BY 1 ORDER BY c DESC'):
        print('  %-14s %s %d' % (r['lv'], REVIEW_LEVEL_CN.get(r['lv'], ''), r['c']))

    print('\n== 类型分布（前 8） ==')
    counter = {}
    for r in conn.execute("SELECT genres FROM games WHERE genres <> ''"):
        for g in r['genres'].split(','):
            counter[g] = counter.get(g, 0) + 1
    for g, c in sorted(counter.items(), key=lambda x: -x[1])[:8]:
        print('  %-10s %d' % (g, c))

    print('\n== 样例 5 条 ==')
    for r in conn.execute('SELECT app_id, name, current_price, original_price, '
                          'discount_percent, historical_low, low_badge, genres, schinese '
                          'FROM games WHERE sync_status="done" ORDER BY hot_score DESC LIMIT 5'):
        print('  %-9d %-18s %s/%s -%d%% 史低=%s %s 类型=%s 中文=%d' % (
            r['app_id'], r['name'][:16],
            '%.2f' % (r['current_price'] / 100) if r['current_price'] is not None else '--',
            '%.2f' % (r['original_price'] / 100) if r['original_price'] is not None else '--',
            r['discount_percent'],
            '%.2f' % (r['historical_low'] / 100) if r['historical_low'] else '--',
            r['low_badge'] or '', r['genres'], r['schinese']))


# ------------------------------------------------------------------ 入口
def main():
    ap = argparse.ArgumentParser(description='Steam 国区采集骨架')
    ap.add_argument('--init', action='store_true', help='只建表')
    ap.add_argument('--ids', help='逗号分隔的 AppID，如 730,570')
    ap.add_argument('--ids-file', help='AppID 文本文件，一行一个')
    ap.add_argument('--limit', type=int, default=0, help='最多采集多少款，0 表示全部')
    ap.add_argument('--sleep', type=float, default=1.5, help='每次请求间隔秒数')
    ap.add_argument('--refresh-hours', type=int, default=6, help='多少小时内同步过就跳过')
    ap.add_argument('--force', action='store_true', help='忽略断点，全部重采')
    ap.add_argument('--stats', action='store_true', help='只打印统计')
    ap.add_argument('--ratings', help='CheapShark 候选池 JSON，用于补评分档')
    ap.add_argument('--apply-ratings', help='只把池里的评分回填到已有记录')
    ap.add_argument('--db', default=str(DB_PATH), help='数据库路径')
    args = ap.parse_args()

    conn = connect(args.db)
    init_db(conn)

    if args.init:
        log('建表完成：%s' % args.db)
        print_stats(conn)
        return

    if args.stats:
        print_stats(conn)
        return

    if args.apply_ratings:
        n = apply_ratings(conn, args.apply_ratings)
        log('评分回填 %d 条' % n)
        print_stats(conn)
        return

    ids = load_ids(args)
    if not ids:
        log('没有可采集的 AppID')
        return

    log('开始采集 %d 款，间隔 %.1fs，数据库 %s' % (len(ids), args.sleep, args.db))
    started = time.time()
    ratings = load_ratings(args.ratings) if args.ratings else {}
    if ratings:
        log('评分池已载入 %d 条' % len(ratings))
    done, skipped, failed = collect(conn, ids, args.sleep, args.refresh_hours,
                                    args.force, ratings)
    cost = time.time() - started
    log('\n完成：成功 %d，跳过 %d，失败 %d，用时 %.1f 分钟' % (done, skipped, failed, cost / 60))
    print_stats(conn)


if __name__ == '__main__':
    main()
