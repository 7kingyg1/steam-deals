# -*- coding: utf-8 -*-
"""从 Steam 商店页补评分：官方档位文字 + 好评率 + 评测数。

用法：
    python reviews.py --missing            # 只补库里 review_level 为空的
    python reviews.py --limit 20           # 只补 20 条，先看效果
    python reviews.py --all                # 全库按官方数字覆盖
    python reviews.py --missing --sleep 1.5

为什么用商店页而不是接口：
    store.steampowered.com/appreviews 在本机被重定向到商店首页，
    但商店页 HTML 里带「全部评测」的档位、好评率、评测数，正好够用。
"""

import argparse
import re
import sqlite3
import sys
import time
from pathlib import Path

import requests

from ratings import REVIEW_LEVEL_CN, MIN_REVIEW_COUNT

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / 'steam.db'
URL = 'https://store.steampowered.com/app/%d/?cc=cn&l=schinese'
HEADERS = {
    'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                   '(KHTML, like Gecko) Chrome/122.0 Safari/537.36'),
    'Accept-Language': 'zh-CN,zh;q=0.9',
}
CN_TO_LEVEL = {cn: lv for lv, cn in REVIEW_LEVEL_CN.items()}

ROW_RE = re.compile(
    r'<a class="user_reviews_summary_row"[^>]*data-tooltip-html="([^"]*)"[^>]*>(.*?)</a>',
    re.S)
SUMMARY_RE = re.compile(r'class="game_review_summary[^"]*"[^>]*>(.*?)</span>', re.S)
PERCENT_RE = re.compile(r'(\d+)%')
COUNT_RE = re.compile(r'([\d,]+)\s*篇')


def log(msg):
    print(msg, flush=True)


def fetch(app_id, timeout=20):
    """返回 (level, percent, count)；解析失败返回 (None, None, None)。

    商店页会给两行评测摘要：最近 30 天、以及「当前语言」的累计评测。
    优先取带 itemprop="aggregateRating" 的那行（= 累计口径），
    避免把「最近 30 天」当成总评。
    """
    r = requests.get(URL % app_id, headers=HEADERS, timeout=timeout)
    if r.status_code != 200:
        raise RuntimeError('HTTP %d' % r.status_code)

    rows = ROW_RE.findall(r.text)
    if not rows:
        return None, None, None

    tooltip, block = rows[0]
    for tp, blk in rows:
        if 'aggregateRating' in blk:
            tooltip, block = tp, blk
            break
    else:
        for tp, blk in rows:
            if '最近评测' not in blk and 'Recent Reviews' not in blk:
                tooltip, block = tp, blk
                break

    m = SUMMARY_RE.search(block)
    summary = m.group(1).strip() if m else ''
    level = CN_TO_LEVEL.get(summary)

    pct = PERCENT_RE.search(tooltip)
    percent = float(pct.group(1)) if pct else None

    cnt = COUNT_RE.search(tooltip)
    count = int(cnt.group(1).replace(',', '')) if cnt else None
    if count is None:
        cnt = COUNT_RE.search(block)
        count = int(cnt.group(1).replace(',', '')) if cnt else None

    if count is not None and count < MIN_REVIEW_COUNT:
        level = 'few'
    return level, percent, count


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--missing', action='store_true', help='只补 review_level 为空的')
    ap.add_argument('--all', action='store_true', help='全库覆盖')
    ap.add_argument('--ids', default='', help='指定 AppID，逗号分隔')
    ap.add_argument('--limit', type=int, default=0)
    ap.add_argument('--sleep', type=float, default=1.2)
    args = ap.parse_args()

    conn = sqlite3.connect(str(DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row

    if args.ids:
        targets = [int(x) for x in args.ids.split(',') if x.strip()]
    elif args.all:
        targets = [r['app_id'] for r in conn.execute(
            "SELECT app_id FROM games WHERE sync_status='done' ORDER BY hot_score DESC")]
    else:
        targets = [r['app_id'] for r in conn.execute(
            "SELECT app_id FROM games WHERE sync_status='done' "
            'AND (review_level IS NULL OR review_level = "") '
            'ORDER BY hot_score DESC')]

    if args.limit:
        targets = targets[:args.limit]

    log('待补评分 %d 条，间隔 %.1fs' % (len(targets), args.sleep))
    ok = miss = fail = 0
    for i, app_id in enumerate(targets, 1):
        try:
            level, percent, count = fetch(app_id)
        except Exception as exc:                      # 网络类错误跳过，下次再补
            fail += 1
            log('[%d/%d] %d 失败：%s' % (i, len(targets), app_id, type(exc).__name__))
            time.sleep(args.sleep)
            continue

        if not level and percent is None:
            miss += 1
            log('[%d/%d] %d 商店页没有评测信息' % (i, len(targets), app_id))
        else:
            conn.execute(
                'UPDATE games SET review_level=?, review_percent=?, review_count=? '
                'WHERE app_id=?', (level, percent, count, app_id))
            conn.commit()
            ok += 1
            log('[%d/%d] %d → %s %s%%（%s 条）' % (
                i, len(targets), app_id, REVIEW_LEVEL_CN.get(level or '', '—'),
                int(percent) if percent is not None else '--',
                count if count is not None else '--'))
        time.sleep(args.sleep)

    log('完成：成功 %d，无数据 %d，失败 %d' % (ok, miss, fail))
    return 0 if not fail else 1


if __name__ == '__main__':
    sys.exit(main())
