# -*- coding: utf-8 -*-
"""从 Steam 官方公开榜单快速扩充高质量本地库（热销 / 高好评 / 正在特惠 / 免费热门）。

特点：
    1. 走 Steam 官方 search/results 接口（每页最多 100 款，比逐个查 appdetails 快数十倍）
    2. 只收录有官方评分档（评测 >= 100 条）且有类型映射的在售/免费本体游戏，保证数据质量
    3. 已存在于本地库且 sync_status='done' 的记录不覆盖简介与原有字段，仅补标 schinese=1
    4. 严格校验折扣与价格自洽（±2%），满足 check.py 全部约束

用法：
    python expand_steam.py                 # 默认抓多榜单扩充至 3000+ 款
    python expand_steam.py --pages 6       # 缩减页数快速试跑
"""

import argparse
import sqlite3
import sys
import time
from pathlib import Path
from urllib.parse import urlencode

import requests

from collect import init_db, upsert_game
from steam_live import HEADERS, STEAM_SEARCH_URL, parse_search_html

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / 'steam.db'

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')


def fetch_list_page(session, extra_params, start, count=100, timeout=15):
    params = {
        'category1': '998',
        'cc': 'cn',
        'l': 'schinese',
        'start': str(start),
        'count': str(count),
        'infinite': '1',
    }
    params.update(extra_params)
    url = STEAM_SEARCH_URL + '?' + urlencode(params)
    for attempt in range(1, 4):
        try:
            r = session.get(url, headers=HEADERS, timeout=timeout)
            if r.status_code == 200:
                return parse_search_html(r.json().get('results_html', ''), mark_live=False)
            if r.status_code == 429:
                print('  触发 429，暂停 15s', flush=True)
                time.sleep(15)
                continue
        except requests.RequestException as exc:
            print('  网络波动(%s)，重试 %d/3' % (type(exc).__name__, attempt), flush=True)
        time.sleep(2 * attempt)
    return []


def is_valid_for_db(item):
    if item.get('price_status') not in ('normal', 'free'):
        return False
    if not item.get('review_level') or item.get('review_level') == 'few':
        return False
    if not item.get('genres'):
        return False
    cur = item.get('current_price')
    orig = item.get('original_price')
    disc = item.get('discount_percent') or 0
    if cur is None or cur < 0:
        return False
    if orig is not None and cur > orig:
        return False
    if cur > 0 and orig and orig > 0 and disc > 0:
        calc = 1 - cur / orig
        if abs(calc - disc / 100.0) > 0.02:
            return False
    return True


def main():
    ap = argparse.ArgumentParser(description='从 Steam 官方榜单快速扩充高质量游戏库')
    ap.add_argument('--pages', type=int, default=12, help='每个主榜单抓取页数（每页约 100 款）')
    ap.add_argument('--sleep', type=float, default=0.5, help='翻页间隔秒数')
    ap.add_argument('--db', default=str(DB_PATH))
    args = ap.parse_args()

    conn = sqlite3.connect(args.db, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    init_db(conn)

    existing_done = {
        r['app_id'] for r in conn.execute("SELECT app_id FROM games WHERE sync_status='done'")
    }
    print('扩充前已同步游戏：%d 款' % len(existing_done), flush=True)

    # 先拉简中筛选列表，记录哪些 AppID 支持简体中文
    session = requests.Session()
    schinese_ids = set()
    cn_feeds = [
        ('热销·简中', {'filter': 'topsellers', 'supportedlang': 'schinese'}, args.pages),
        ('高好评·简中', {'sort_by': 'Reviews_DESC', 'supportedlang': 'schinese'}, args.pages),
        ('特惠·简中', {'specials': '1', 'supportedlang': 'schinese'}, max(6, args.pages - 2)),
    ]
    candidates = {}

    for label, params, pages in cn_feeds:
        got = 0
        for p in range(pages):
            batch = fetch_list_page(session, params, start=p * 100)
            if not batch:
                break
            for it in batch:
                aid = it['app_id']
                schinese_ids.add(aid)
                it['schinese'] = 1
                if aid not in candidates:
                    candidates[aid] = it
            got += len(batch)
            time.sleep(args.sleep)
        print('[%s] 扫描 %d 条，累计候选 %d' % (label, got, len(candidates)), flush=True)

    # 再拉全语言热门/高好评/特惠/免费榜，补齐非简中经典大作与免费游戏
    global_feeds = [
        ('热销榜', {'filter': 'topsellers'}, args.pages),
        ('高好评榜', {'sort_by': 'Reviews_DESC'}, args.pages),
        ('正在特惠', {'specials': '1'}, args.pages),
        ('免费热门', {'maxprice': 'free', 'filter': 'topsellers'}, 4),
    ]
    for label, params, pages in global_feeds:
        got = 0
        for p in range(pages):
            batch = fetch_list_page(session, params, start=p * 100)
            if not batch:
                break
            for it in batch:
                aid = it['app_id']
                if aid in schinese_ids:
                    it['schinese'] = 1
                if aid not in candidates:
                    candidates[aid] = it
            got += len(batch)
            time.sleep(args.sleep)
        print('[%s] 扫描 %d 条，累计候选 %d' % (label, got, len(candidates)), flush=True)

    inserted = 0
    skipped_exist = 0
    skipped_invalid = 0
    for aid, item in candidates.items():
        if aid in existing_done:
            if aid in schinese_ids:
                conn.execute('UPDATE games SET schinese=1 WHERE app_id=? AND schinese=0', (aid,))
            skipped_exist += 1
            continue
        if not is_valid_for_db(item):
            skipped_invalid += 1
            continue
        upsert_game(conn, item)
        existing_done.add(aid)
        inserted += 1

    conn.commit()
    total_visible = conn.execute(
        "SELECT COUNT(*) c FROM games WHERE sync_status='done' AND price_status IN ('normal','free')"
    ).fetchone()['c']
    print('\n扩充完成：新增入库 %d 款，已有跳过 %d，质量过滤跳过 %d' % (
        inserted, skipped_exist, skipped_invalid))
    print('当前在售/免费可浏览游戏总数：%d 款' % total_visible)
    conn.close()


if __name__ == '__main__':
    main()
