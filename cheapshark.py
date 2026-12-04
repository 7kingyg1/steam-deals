# -*- coding: utf-8 -*-
"""第 3 步（上）：CheapShark 候选池

作用：
    1. 从 CheapShark 拉 Steam 商店（storeID=1）的打折清单
    2. 按 steamAppID 去重，保留折扣最深的一条
    3. 落地两份文件：
       data/pool.json    appid → {标题、折扣、评分档、好评率、评测数}
       data/appids.txt   按评测数从多到少排序的 AppID，供采集脚本用

用法：
    python cheapshark.py --pages 12 --sort "Deal Rating"
    python cheapshark.py --pages 3  --sort "Reviews" --append

注意：
    CheapShark 有频率限制，默认每次请求间隔 2 秒，遇到 429 暂停 30 秒。
"""

import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from ratings import level_cn, map_review_level

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / 'data'
POOL_PATH = DATA_DIR / 'pool.json'
IDS_PATH = DATA_DIR / 'appids.txt'
API = 'https://www.cheapshark.com/api/1.0/deals'
HEADERS = {'User-Agent': 'Mozilla/5.0 (student project)'}
CN_TZ = timezone(timedelta(hours=8))

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')


def log(msg):
    print(msg, flush=True)


def fetch_page(page, sort, page_size, retries=3):
    params = {
        'storeID': '1',          # 只取 Steam
        'onSale': '1',           # 只看打折
        'pageSize': str(page_size),
        'pageNumber': str(page),
        'sortBy': sort,
        'desc': '1',
    }
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(API, params=params, headers=HEADERS, timeout=25)
        except requests.RequestException as exc:
            if attempt == retries:
                raise
            log('  网络异常 %s，%ds 后重试' % (type(exc).__name__, 5 * attempt))
            time.sleep(5 * attempt)
            continue
        if resp.status_code == 429:
            log('  触发限流 429，暂停 30s')
            time.sleep(30)
            continue
        if resp.status_code != 200:
            if attempt == retries:
                raise RuntimeError('HTTP %d' % resp.status_code)
            time.sleep(5 * attempt)
            continue
        return resp.json()
    return []


def to_float(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def to_int(x, default=0):
    try:
        return int(float(x))
    except (TypeError, ValueError):
        return default


def build_id_list(items, limit):
    """分档保底选游戏：每个评分档先占坑，再用评测数最多的补齐。

    这样页面上「好评如潮 / 特别好评 / 多半好评 / 褒贬不一」点下去都不会是空的。
    """
    rated = [x for x in items.values() if (x.get('review_count') or 0) >= 100]
    others = [x for x in items.values() if (x.get('review_count') or 0) < 100]

    caps = {
        'overwhelming': 25, 'very_positive': 40, 'positive': 40,
        'mostly_positive': 40, 'mostly_negative': 25,
        'negative': 15, 'very_negative': 10,
    }
    chosen, used = [], set()
    for level, cap in caps.items():
        group = sorted([x for x in rated if x.get('review_level') == level],
                       key=lambda x: -(x.get('review_count') or 0))
        for x in group[:cap]:
            chosen.append(x)
            used.add(x['app_id'])

    rest = sorted([x for x in rated if x['app_id'] not in used],
                  key=lambda x: -(x.get('review_count') or 0))
    for x in rest:
        if len(chosen) >= limit:
            break
        chosen.append(x)
        used.add(x['app_id'])

    if len(chosen) < limit:
        for x in sorted(others, key=lambda x: -(x.get('savings') or 0)):
            if len(chosen) >= limit:
                break
            chosen.append(x)
            used.add(x['app_id'])

    return chosen[:limit]


def main():
    ap = argparse.ArgumentParser(description='拉取 CheapShark 候选池')
    ap.add_argument('--pages', type=int, default=12)
    ap.add_argument('--start-page', type=int, default=1)
    ap.add_argument('--page-size', type=int, default=60)
    ap.add_argument('--sort', default='Deal Rating',
                    help='Deal Rating / Savings / Price / Metacritic / Reviews / Release')
    ap.add_argument('--sleep', type=float, default=2.0)
    ap.add_argument('--append', action='store_true', help='合并到已有 pool.json')
    ap.add_argument('--pick', type=int, default=500, help='写多少个 AppID 供采集')
    args = ap.parse_args()

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    items = {}
    if args.append and POOL_PATH.exists():
        old = json.loads(POOL_PATH.read_text(encoding='utf-8'))
        items = old.get('items', {})
        log('已存在候选池 %d 条，本次合并' % len(items))

    added = 0
    for page in range(args.start_page, args.start_page + args.pages):
        deals = fetch_page(page, args.sort, args.page_size)
        if not deals:
            log('第 %d 页没有数据，停止翻页' % page)
            break
        for d in deals:
            appid = to_int(d.get('steamAppID'))
            if not appid:
                continue                      # 非 Steam 商品，丢弃
            savings = to_float(d.get('savings'))
            old = items.get(str(appid))
            if old and to_float(old.get('savings')) >= savings:
                continue
            count = to_int(d.get('steamRatingCount'))
            level = map_review_level(d.get('steamRatingText'), count)
            items[str(appid)] = {
                'app_id': appid,
                'title': d.get('title'),
                'savings': round(savings, 2),
                'sale_price': to_float(d.get('salePrice')),
                'normal_price': to_float(d.get('normalPrice')),
                'rating_text': d.get('steamRatingText'),
                'review_level': level,
                'review_percent': to_int(d.get('steamRatingPercent')) or None,
                'review_count': count or None,
                'deal_id': d.get('dealID'),
                'release_ts': to_int(d.get('releaseDate')) or None,
                'thumb': d.get('thumb'),
            }
            added += 1
        log('第 %d/%d 页：%d 条，累计 %d 个 AppID'
            % (page, args.start_page + args.pages - 1, len(deals), len(items)))
        time.sleep(args.sleep)

    pool = {
        'generated_at': datetime.now(CN_TZ).strftime('%Y-%m-%d %H:%M:%S'),
        'source': 'cheapshark.com/api/1.0/deals storeID=1',
        'sorts': [args.sort],
        'count': len(items),
        'items': items,
    }
    POOL_PATH.write_text(json.dumps(pool, ensure_ascii=False, indent=1), encoding='utf-8')

    picked = build_id_list(items, args.pick)
    IDS_PATH.write_text('\n'.join(str(x['app_id']) for x in picked) + '\n', encoding='utf-8')
    log('按分档保底挑出 %d 个 AppID 待采集' % len(picked))

    log('\n候选池：%d 个 Steam AppID（本次新增/更新 %d）' % (len(items), added))
    log('rating 分布：')
    counter = {}
    for x in items.values():
        counter[x.get('review_level') or '（无）'] = counter.get(x.get('review_level') or '（无）', 0) + 1
    for k, v in sorted(counter.items(), key=lambda kv: -kv[1]):
        log('  %-14s %s %d' % (k, level_cn(k), v))
    log('已写入 %s 与 %s' % (POOL_PATH, IDS_PATH))


if __name__ == '__main__':
    main()
