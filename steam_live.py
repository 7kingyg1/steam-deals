# -*- coding: utf-8 -*-
"""Steam 国区实时搜索兜底与详情页缓存穿透模块（方案二·多级容错增强版）。

职责：
    1. 中文俗名 / 简称 → Steam 官方英文搜索词扩展（解决搜中文搜不到英文原名大作）
    2. 实时调用 Steam 国区商店搜索接口，并缓存单款搜索快照供详情页二级兜底
    3. 详情页缓存穿透（三级容错）：
       - 一级：Steam 官方 appdetails 接口（含超时重试）
       - 二级：Steam 商店页 HTML 解析（应对部分机房 IP 对 api/appdetails 限流或 403/429）
       - 三级：命中搜索快照时直接渲染详情页（绝不对刚搜到的游戏误报 404），只读磁盘亦不报 500
    4. 内置线程安全的内存 TTL 缓存与超时容错，离线/限流时优雅降级不影响本地浏览
"""

import html
import re
import sqlite3
import threading
import time
from urllib.parse import urlencode

import requests

from collect import parse_appdetails, parse_release, upsert_game
from ratings import MIN_REVIEW_COUNT, REVIEW_LEVEL_CN
import reviews as review_scraper

STEAM_SEARCH_URL = 'https://store.steampowered.com/search/results/'
STEAM_DETAILS_URL = 'https://store.steampowered.com/api/appdetails'
STEAM_APP_PAGE_URL = 'https://store.steampowered.com/app/%d/?cc=cn&l=schinese'
HEADER_IMG_TMPL = 'https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/%d/header.jpg'

HEADERS = {
    'User-Agent': (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
        'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36'
    ),
    'Accept-Language': 'zh-CN,zh;q=0.9',
}

CN_TO_LEVEL = {cn: lv for lv, cn in REVIEW_LEVEL_CN.items()}

# Steam 搜索结果 data-ds-tagids → 标准中文类型与游玩模式映射（用于快速扩库与快照补全）
TAG_TO_GENRES = {
    19: ('动作',),
    21: ('冒险',),
    492: ('独立',),
    122: ('角色扮演',),
    9: ('策略',),
    599: ('模拟',),
    597: ('休闲',),
    113: ('免费开玩',),
    699: ('竞速',),
    701: ('体育',),
    128: ('大型多人在线',),
    493: ('抢先体验',),
    # 高频子类标签归并到标准 Steam 类型，避免热门游戏无类型
    1774: ('动作',),              # 射击
    1663: ('动作',),              # 第一人称射击
    3814: ('动作',),              # 第三人称射击
    1646: ('动作', '冒险'),       # 动作冒险
    4106: ('动作', '冒险'),       # 动作冒险
    4231: ('动作', '角色扮演'),   # 动作角色扮演
    4434: ('角色扮演',),          # 日式角色扮演
    21725: ('角色扮演', '策略'),  # 战术角色扮演
    1628: ('动作', '冒险'),       # 类银河战士恶魔城
    1625: ('动作',),              # 平台游戏
    1716: ('独立', '动作'),       # 类 Rogue
    3959: ('独立', '动作'),       # 轻度 Rogue
    1662: ('冒险',),              # 生存
    1695: ('冒险',),              # 开放世界
    1742: ('冒险',),              # 剧情丰富
    1667: ('冒险',),              # 恐怖
    3799: ('冒险',),              # 视觉小说
    1664: ('休闲',),              # 解谜
    1654: ('休闲',),              # 放松
    1738: ('休闲',),              # 隐藏物体
    1708: ('策略',),              # 战术
    1676: ('策略',),              # 即时战略
    1741: ('策略',),              # 回合制策略
    1666: ('策略',),              # 卡牌游戏
    1643: ('模拟',),              # 建造
    12472: ('模拟',),             # 管理
    4175: ('模拟',),              # 拟真
    1773: ('动作',),              # 街机
    1743: ('动作',),              # 格斗
}
TAG_TO_MODES = {
    4182: 'single',
    3859: 'multi',
    1685: 'coop',
    3843: 'online_coop',
    1775: 'pvp',
}
OFFICIAL_GENRES = {
    '动作', '冒险', '休闲', '独立', '大型多人在线', '竞速',
    '角色扮演', '模拟', '体育', '策略', '抢先体验', '免费开玩',
}

# 常见中文俗名 / 简称 → Steam 官方搜索词（用于本地扩展匹配 + 实时检索补充）
CN_ALIASES = {
    '荒野大镖客': ['Red Dead Redemption'],
    '大镖客': ['Red Dead Redemption'],
    '大表哥': ['Red Dead Redemption'],
    '星露谷': ['Stardew Valley'],
    '星露谷物语': ['Stardew Valley'],
    '泰拉瑞亚': ['Terraria'],
    '空洞骑士': ['Hollow Knight'],
    '丝之歌': ['Hollow Knight: Silksong'],
    '哈迪斯': ['Hades'],
    '黑帝斯': ['Hades'],
    '只狼': ['Sekiro'],
    '生化危机': ['Resident Evil'],
    '生化': ['Resident Evil'],
    '怪物猎人': ['Monster Hunter'],
    '怪猎': ['Monster Hunter'],
    '老头环': ['艾尔登法环', 'Elden Ring'],
    '法环': ['艾尔登法环', 'Elden Ring'],
    '艾尔登法环': ['Elden Ring'],
    '黑神话': ['黑神话：悟空', 'Black Myth'],
    '悟空': ['黑神话：悟空', 'Black Myth'],
    'gta': ['Grand Theft Auto'],
    '给他爱': ['Grand Theft Auto'],
    '侠盗猎车': ['Grand Theft Auto'],
    '文明': ['Civilization'],
    '黑魂': ['DARK SOULS'],
    '黑暗之魂': ['DARK SOULS'],
    '泰坦陨落': ['Titanfall'],
    '绝地潜兵': ['HELLDIVERS'],
    '地狱潜兵': ['HELLDIVERS'],
    '女神异闻录': ['Persona'],
    '死亡细胞': ['Dead Cells'],
    '杀戮尖塔': ['Slay the Spire'],
    '尖塔': ['Slay the Spire'],
    '吸血鬼幸存者': ['Vampire Survivors'],
    '求生之路': ['Left 4 Dead'],
    '传送门': ['Portal'],
    '半条命': ['Half-Life'],
    '老滚': ['Elder Scrolls'],
    '上古卷轴': ['Elder Scrolls'],
    '辐射': ['Fallout'],
    '冰汽时代': ['Frostpunk'],
    '群星': ['Stellaris'],
    '无人深空': ['No Man\'s Sky'],
    '消逝的光芒': ['Dying Light'],
    '刺客信条': ['Assassin\'s Creed'],
    '孤岛惊魂': ['Far Cry'],
    '以撒': ['Binding of Isaac'],
    '环世界': ['RimWorld'],
    '边缘世界': ['RimWorld'],
    '异星工厂': ['Factorio'],
    '幸福工厂': ['Satisfactory'],
    '戴森球': ['Dyson Sphere Program'],
    '战神': ['God of War'],
    '对马岛': ['Ghost of Tsushima'],
    '双人成行': ['It Takes Two'],
    '双影奇境': ['Split Fiction'],
    '幻兽帕鲁': ['Palworld'],
    '帕鲁': ['Palworld'],
    '巫师': ['Witcher'],
    '赛博朋克': ['Cyberpunk 2077'],
    '2077': ['Cyberpunk 2077'],
    '博德之门': ['Baldur\'s Gate'],
    '饥荒': ['Don\'t Starve'],
    '深海迷航': ['Subnautica'],
    '英灵神殿': ['Valheim'],
    '骑马与砍杀': ['Mount & Blade'],
    '骑砍': ['Mount & Blade'],
    '鬼泣': ['Devil May Cry'],
    '最终幻想': ['FINAL FANTASY'],
    '尼尔': ['NieR'],
    '极乐迪斯科': ['Disco Elysium'],
    '暗黑地牢': ['Darkest Dungeon'],
    '胡闹厨房': ['Overcooked'],
    '分手厨房': ['Overcooked'],
    '恐鬼症': ['Phasmophobia'],
    '致命公司': ['Lethal Company'],
    '都市天际线': ['Cities: Skylines'],
    '欧卡': ['Euro Truck Simulator'],
    '欧洲卡车': ['Euro Truck Simulator'],
    '反恐精英': ['Counter-Strike'],
    'cs2': ['Counter-Strike 2'],
    'csgo': ['Counter-Strike 2'],
    '茶杯头': ['Cuphead'],
    '地平线': ['Forza Horizon'],
    '底特律': ['Detroit: Become Human'],
    '死亡搁浅': ['DEATH STRANDING'],
    '全面战争': ['Total War'],
    '方舟': ['ARK:'],
    '缺氧': ['Oxygen Not Included'],
    '森林之子': ['Sons Of The Forest'],
    '战地': ['Battlefield'],
    '使命召唤': ['Call of Duty'],
    '毁灭战士': ['DOOM'],
    '光环': ['Halo'],
    '潜水员戴夫': ['DAVE THE DIVER'],
    '小小梦魇': ['Little Nightmares'],
    '彩虹六号': ['Rainbow Six'],
    '彩六': ['Rainbow Six'],
    '绝地求生': ['PUBG'],
    '吃鸡': ['PUBG'],
    '永劫无间': ['NARAKA'],
    '霍格沃茨': ['Hogwarts Legacy'],
    '漫威蜘蛛侠': ['Marvel\'s Spider-Man'],
    '蜘蛛侠': ['Spider-Man'],
    '最后生还者': ['The Last of Us'],
    '装甲核心': ['ARMORED CORE'],
    '如龙': ['Like a Dragon'],
    '街头霸王': ['Street Fighter'],
    '街霸': ['Street Fighter'],
    '铁拳': ['TEKKEN'],
    '人类一败涂地': ['Human Fall Flat'],
    '猛兽派对': ['Party Animals'],
    '鹅鸭杀': ['Goose Goose Duck'],
    '钢铁雄心': ['Hearts of Iron'],
    '欧陆风云': ['Europa Universalis'],
    '十字军之王': ['Crusader Kings'],
    '神界原罪': ['Divinity: Original Sin'],
    '生化奇兵': ['BioShock'],
    '质量效应': ['Mass Effect'],
    '心灵杀手': ['Alan Wake'],
    '寂静岭': ['SILENT HILL'],
    '合金装备': ['METAL GEAR'],
    '仁王': ['Nioh'],
    '八方旅人': ['OCTOPATH TRAVELER'],
    '星际战甲': ['Warframe'],
    '流放之路': ['Path of Exile'],
}

_CACHE_TTL = 600          # 实时搜索缓存 10 分钟
_MISS_TTL = 300           # 404 负缓存 5 分钟
_LIVE_ITEM_TTL = 1800     # 单款搜索快照缓存 30 分钟
_MAX_CACHE_SIZE = 400

_lock = threading.Lock()
_search_cache = {}        # (query_lower, limit) -> (ts, items)
_miss_cache = {}          # app_id -> ts
_live_item_cache = {}     # app_id -> (ts, item_dict)

_ROW_RE = re.compile(
    r'<a\s+href="https://store\.steampowered\.com/app/(\d+)/[^"]*"(.*?)</a>',
    re.S,
)
_APPID_ATTR_RE = re.compile(r'data-ds-appid="([^"]+)"')
_TAGIDS_RE = re.compile(r'data-ds-tagids="\[([^\]]*)\]"')
_TITLE_RE = re.compile(r'<span\s+class="title">([^<]+)</span>')
_IMG_RE = re.compile(r'<div\s+class="search_capsule">\s*<img\s+src="([^"]+)"')
_RELEASE_RE = re.compile(r'<div\s+class="search_released[^"]*">(.*?)</div>', re.S)
_TOOLTIP_RE = re.compile(r'data-tooltip-html="([^"]+)"')
_PRICE_FINAL_RE = re.compile(r'data-price-final="(\d+)"')
_DISCOUNT_RE = re.compile(r'data-discount="(\d+)"')
_ORIG_PRICE_RE = re.compile(r'<div\s+class="discount_original_price">([^<]+)</div>')
_FREE_RE = re.compile(r'class="discount_final_price[^"]*\bfree\b|免费开玩|免费\s*</div>', re.I)
_PERCENT_RE = re.compile(r'(\d+)%')
_COUNT_RE = re.compile(r'([\d,]+)\s*篇')
_MONEY_RE = re.compile(r'([\d,]+(?:\.\d+)?)')

# 商店页 HTML 兜底解析正则
_PAGE_NAME_RE = re.compile(r'<div\s+id="appHubAppName"[^>]*>(.*?)</div>', re.S)
_PAGE_DESC_RE = re.compile(r'<div\s+class="game_description_snippet">\s*(.*?)\s*</div>', re.S)
_PAGE_GENRE_BLK_RE = re.compile(r'<div\s+id="genresAndManufacturer"[^>]*>(.*?)</div>', re.S)
_PAGE_GENRE_LINK_RE = re.compile(r'https://store\.steampowered\.com/genre/[^"]+">([^<]+)</a>')
_PAGE_REL_RE = re.compile(r'<div\s+class="release_date">.*?<div\s+class="date">([^<]+)</div>', re.S)
_PAGE_SCHINESE_ROW_RE = re.compile(r'简体中文.*?</tr>', re.S)
_PAGE_FREE_AREA_RE = re.compile(r'class="game_purchase_price\s+price"[^>]*>\s*(?:免费开玩|免费|Free)', re.I)


def expand_query_terms(query):
    """返回去重后的搜索词列表：[原词, 命中别名1, ...]。"""
    q = (query or '').strip()
    if not q:
        return []
    q_low = q.lower()
    terms = [q]

    def add(t):
        if t and t.lower() not in {x.lower() for x in terms}:
            terms.append(t)

    if q_low in CN_ALIASES:
        for t in CN_ALIASES[q_low]:
            add(t)

    for key in sorted(CN_ALIASES.keys(), key=len, reverse=True):
        if len(key) >= 2 and key in q_low:
            for t in CN_ALIASES[key]:
                add(t)
    return terms


def _parse_money_cents(text):
    if not text:
        return None
    m = _MONEY_RE.search(text)
    if not m:
        return None
    try:
        return int(round(float(m.group(1).replace(',', '')) * 100))
    except ValueError:
        return None


def _parse_tooltip(raw_tooltip):
    if not raw_tooltip:
        return None, None, None
    tip = html.unescape(raw_tooltip)
    first_line = re.split(r'<br\s*/?>', tip, maxsplit=1)[0].strip()
    level = CN_TO_LEVEL.get(first_line)
    pct_m = _PERCENT_RE.search(tip)
    cnt_m = _COUNT_RE.search(tip)
    percent = float(pct_m.group(1)) if pct_m else None
    count = int(cnt_m.group(1).replace(',', '')) if cnt_m else None
    if count is not None and count < MIN_REVIEW_COUNT:
        level = 'few'
    return level, percent, count


def _tags_to_genres_and_modes(body):
    tm = _TAGIDS_RE.search(body)
    if not tm:
        return '', ''
    tids = [int(x) for x in tm.group(1).split(',') if x.strip().isdigit()]
    genres = []
    modes = []
    for tid in tids:
        for g in TAG_TO_GENRES.get(tid, ()):
            if g not in genres:
                genres.append(g)
        md = TAG_TO_MODES.get(tid)
        if md and md not in modes:
            modes.append(md)
    return ','.join(genres[:4]), ','.join(modes)


def parse_search_html(html_text, mark_live=True):
    """解析 Steam search/results 返回的 HTML 片段为结构化游戏列表。"""
    items = []
    now = time.monotonic()
    for m in _ROW_RE.finditer(html_text or ''):
        app_id = int(m.group(1))
        body = m.group(2)

        # 过滤掉多 AppID 捆绑包
        attr_m = _APPID_ATTR_RE.search(body)
        if attr_m and ',' in attr_m.group(1):
            continue

        title_m = _TITLE_RE.search(body)
        if not title_m:
            continue
        name = html.unescape(title_m.group(1)).strip()

        img_m = _IMG_RE.search(body)
        capsule_img = html.unescape(img_m.group(1)).strip() if img_m else ''
        header_img = HEADER_IMG_TMPL % app_id

        rel_m = _RELEASE_RE.search(body)
        release_date = parse_release(rel_m.group(1).strip()) if rel_m else None

        tip_m = _TOOLTIP_RE.search(body)
        level, percent, count = _parse_tooltip(tip_m.group(1) if tip_m else '')

        pf_m = _PRICE_FINAL_RE.search(body)
        disc_m = _DISCOUNT_RE.search(body)
        orig_m = _ORIG_PRICE_RE.search(body)
        is_free_txt = bool(_FREE_RE.search(body))

        discount = int(disc_m.group(1)) if disc_m else 0
        if pf_m is not None:
            cur = int(pf_m.group(1))
            if cur == 0 and is_free_txt and discount == 0:
                status, is_free, orig = 'free', 1, 0
            elif cur == 0 and discount == 0:
                status, is_free, orig = 'free', 1, 0
            else:
                status, is_free = 'normal', 0
                orig = _parse_money_cents(orig_m.group(1)) if orig_m else cur
                if orig is None or orig < cur:
                    orig = cur
        elif is_free_txt:
            status, is_free, cur, orig, discount = 'free', 1, 0, 0, 0
        else:
            status, is_free, cur, orig, discount = 'coming_soon', 0, None, None, 0

        genres_str, modes_str = _tags_to_genres_and_modes(body)

        item = {
            'app_id': app_id,
            'name': name,
            'name_en': None,
            'item_type': 'game',
            'is_free': is_free,
            'price_status': status,
            'current_price': cur,
            'original_price': orig,
            'discount_percent': discount,
            'historical_low': None,
            'previous_low': None,
            'low_date': None,
            'low_badge': None,
            'review_level': level,
            'review_percent': percent,
            'review_count': count,
            'genres': genres_str,
            'modes': modes_str,
            'schinese': 0,
            'header_image': header_img,
            'fallback_image': capsule_img,
            'short_description': '',
            'release_date': release_date,
            'metacritic': None,
            'is_live': mark_live,
        }
        if mark_live:
            with _lock:
                _live_item_cache[app_id] = (now, dict(item))
                _trim_cache(_live_item_cache)
        items.append(item)
    return items


def _fetch_search_once(term, count, timeout):
    params = {
        'term': term,
        'start': '0',
        'count': str(count),
        'cc': 'cn',
        'l': 'schinese',
        'category1': '998',   # 仅游戏本体，排除 DLC/原声带/软件
        'infinite': '1',
    }
    url = STEAM_SEARCH_URL + '?' + urlencode(params)
    resp = requests.get(url, headers=HEADERS, timeout=timeout)
    if resp.status_code != 200:
        raise RuntimeError('Steam 搜索返回 HTTP %d' % resp.status_code)
    data = resp.json()
    return parse_search_html(data.get('results_html', ''), mark_live=True)


def _trim_cache(cache_dict):
    if len(cache_dict) <= _MAX_CACHE_SIZE:
        return
    oldest = sorted(
        cache_dict.items(),
        key=lambda kv: kv[1][0] if isinstance(kv[1], tuple) else kv[1],
    )
    for k, _ in oldest[:len(cache_dict) - _MAX_CACHE_SIZE // 2]:
        cache_dict.pop(k, None)


def search_steam_live(query, limit=18, timeout=10):
    """实时检索 Steam 国区商店，返回 (items, error_msg)。异常时不抛出，优雅降级。"""
    q = (query or '').strip()
    if not q:
        return [], None

    cache_key = (q.lower(), limit)
    now = time.monotonic()
    with _lock:
        hit = _search_cache.get(cache_key)
        if hit and now - hit[0] < _CACHE_TTL:
            return [dict(x) for x in hit[1]], None

    terms = expand_query_terms(q)
    query_order = terms[:2]

    merged = []
    seen = set()
    last_err = None
    for term in query_order:
        try:
            batch = _fetch_search_once(term, max(limit, 18), timeout)
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)
            continue
        for item in batch:
            if item['app_id'] not in seen:
                seen.add(item['app_id'])
                merged.append(item)

    if not merged and last_err:
        return [], 'Steam 实时搜索暂不可用（%s），当前展示本地库结果。' % last_err

    terms_low = [t.lower() for t in terms]
    merged.sort(key=lambda it: (0 if any(t in it['name'].lower() for t in terms_low) else 1))
    merged = merged[:limit]

    with _lock:
        _search_cache[cache_key] = (now, [dict(x) for x in merged])
        _trim_cache(_search_cache)

    return merged, None


def get_cached_live_item(app_id):
    """取出最近 30 分钟内实时搜索缓存的单款快照，供详情页兜底。"""
    now = time.monotonic()
    with _lock:
        hit = _live_item_cache.get(app_id)
        if hit and now - hit[0] < _LIVE_ITEM_TTL:
            return dict(hit[1])
    return None


def _fetch_from_store_page(app_id, timeout=10):
    """二级兜底：当 api/appdetails 被限流/超时时，直接解析 Steam 商店页 HTML。"""
    try:
        r = requests.get(STEAM_APP_PAGE_URL % app_id, headers=HEADERS, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        return None, str(exc)

    if r.status_code != 200:
        return None, '商店页返回 HTTP %d' % r.status_code
    if '/app/%d' % app_id not in r.url:
        return None, None  # 被重定向到首页，说明不存在或锁区

    text = r.text
    nm = _PAGE_NAME_RE.search(text)
    if not nm:
        return None, '商店页需年龄验证或结构变化'
    name = html.unescape(re.sub(r'<[^>]+>', '', nm.group(1))).strip()

    dm = _PAGE_DESC_RE.search(text)
    desc = html.unescape(re.sub(r'<[^>]+>', '', dm.group(1))).strip()[:300] if dm else ''

    genres = []
    gblk = _PAGE_GENRE_BLK_RE.search(text)
    if gblk:
        for g in _PAGE_GENRE_LINK_RE.findall(gblk.group(1)):
            g_clean = html.unescape(g).strip()
            if g_clean in OFFICIAL_GENRES and g_clean not in genres:
                genres.append(g_clean)
    if not genres:
        for g in _PAGE_GENRE_LINK_RE.findall(text):
            g_clean = html.unescape(g).strip()
            if g_clean in OFFICIAL_GENRES and g_clean not in genres:
                genres.append(g_clean)

    # 价格与折扣（限定在购买区域前段，避免误匹配 DLC 价格）
    purchase_idx = text.find('game_area_purchase')
    price_zone = text[purchase_idx:purchase_idx + 8000] if purchase_idx != -1 else text
    pf_m = _PRICE_FINAL_RE.search(price_zone)
    disc_m = _DISCOUNT_RE.search(price_zone)
    orig_m = _ORIG_PRICE_RE.search(price_zone)
    is_free_page = bool(_PAGE_FREE_AREA_RE.search(price_zone))

    discount = int(disc_m.group(1)) if disc_m else 0
    if is_free_page and (pf_m is None or int(pf_m.group(1)) == 0):
        status, is_free, cur, orig, discount = 'free', 1, 0, 0, 0
    elif pf_m is not None:
        cur = int(pf_m.group(1))
        if cur == 0 and discount == 0:
            status, is_free, orig = 'free', 1, 0
        else:
            status, is_free = 'normal', 0
            orig = _parse_money_cents(orig_m.group(1)) if orig_m else cur
            if orig is None or orig < cur:
                orig = cur
    else:
        status, is_free, cur, orig, discount = 'unavailable', 0, None, None, 0

    rel_m = _PAGE_REL_RE.search(text)
    release_date = parse_release(rel_m.group(1).strip()) if rel_m else None

    sc_m = _PAGE_SCHINESE_ROW_RE.search(text)
    schinese = 1 if (sc_m and '不支持' not in sc_m.group(0)) else 0

    # 从同一份 HTML 里解析评价档，不额外发请求
    lv = pct = cnt = None
    rows = review_scraper.ROW_RE.findall(text)
    if rows:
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
        sm = review_scraper.SUMMARY_RE.search(block)
        summary = sm.group(1).strip() if sm else ''
        lv = CN_TO_LEVEL.get(summary)
        pm = review_scraper.PERCENT_RE.search(tooltip)
        pct = float(pm.group(1)) if pm else None
        cm = review_scraper.COUNT_RE.search(tooltip) or review_scraper.COUNT_RE.search(block)
        cnt = int(cm.group(1).replace(',', '')) if cm else None
        if cnt is not None and cnt < MIN_REVIEW_COUNT:
            lv = 'few'

    return {
        'app_id': app_id,
        'name': name,
        'item_type': 'game',
        'is_free': is_free,
        'price_status': status,
        'current_price': cur,
        'original_price': orig,
        'discount_percent': discount,
        'genres': ','.join(genres),
        'modes': '',
        'schinese': schinese,
        'header_image': HEADER_IMG_TMPL % app_id,
        'short_description': desc,
        'release_date': release_date,
        'metacritic': None,
        'review_count': cnt,
        'review_level': lv,
        'review_percent': pct,
    }, None


def _fetch_appdetails_with_retry(app_id, timeout=10, retries=2):
    """拉取 Steam appdetails，带快速重试；返回 (node_dict_or_None, error_msg_or_None)。"""
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(
                STEAM_DETAILS_URL,
                params={'appids': app_id, 'cc': 'cn', 'l': 'schinese'},
                headers=HEADERS,
                timeout=timeout,
            )
            if resp.status_code == 200:
                payload = resp.json()
                return payload.get(str(app_id)) or {}, None
            last_err = 'Steam 详情接口返回 HTTP %d' % resp.status_code
            if resp.status_code in (403, 429):
                break
        except Exception as exc:  # noqa: BLE001
            last_err = '%s: %s' % (type(exc).__name__, str(exc)[:120])
        if attempt < retries:
            time.sleep(0.8)
    return None, last_err


def _build_non_game_preview(app_id, data):
    """对搜索中点到的非本体条目（如 demo/通行证/DLC）构造只读预览，不写脏 games 表。"""
    is_free = 1 if data.get('is_free') else 0
    po = data.get('price_overview') or {}
    if is_free:
        status, cur, orig, disc = 'free', 0, 0, 0
    elif po:
        status, cur, orig, disc = 'normal', po.get('final'), po.get('initial'), int(po.get('discount_percent') or 0)
    else:
        status, cur, orig, disc = 'unavailable', None, None, 0
    genres = [g.get('description') for g in (data.get('genres') or []) if g.get('description')]
    langs = (data.get('supported_languages') or '').lower()
    schinese = 1 if ('简体中文' in langs or 'simplified chinese' in langs) else 0
    return {
        'app_id': app_id,
        'name': data.get('name') or str(app_id),
        'name_en': None,
        'item_type': (data.get('type') or 'other').lower(),
        'is_free': is_free,
        'price_status': status,
        'current_price': cur,
        'original_price': orig,
        'discount_percent': disc,
        'historical_low': None,
        'previous_low': None,
        'low_date': None,
        'low_badge': None,
        'review_level': None,
        'review_percent': None,
        'review_count': (data.get('recommendations') or {}).get('total'),
        'genres': ','.join(dict.fromkeys(genres)),
        'modes': '',
        'schinese': schinese,
        'header_image': data.get('header_image') or (HEADER_IMG_TMPL % app_id),
        'short_description': (data.get('short_description') or '')[:300],
        'release_date': parse_release((data.get('release_date') or {}).get('date')),
        'last_synced_at': None,
        'is_live': True,
    }


def fetch_and_cache_game(conn, app_id, timeout=10, force=False):
    """详情页缓存穿透 / 单款实时刷新（三级容错）。

    返回 (ok: bool, status, payload_or_none, error_msg):
      - status == 'fetched':   已拉取并写入 steam.db，调用方可重查数据库
      - status == 'live_only': 未写库（如快照兜底/非本体/只读磁盘），payload 为可直接渲染的游戏字典
      - status == 'not_found': Steam 明确返回该 AppID 不存在
      - status == 'error':     所有在线通道均受限且无快照，error_msg 为真实原因
    """
    now = time.monotonic()
    if not force:
        with _lock:
            miss_ts = _miss_cache.get(app_id)
            if miss_ts and now - miss_ts < _MISS_TTL:
                return False, 'not_found', None, None

    cached_live = get_cached_live_item(app_id)
    node, api_err = _fetch_appdetails_with_retry(app_id, timeout=timeout, retries=2)

    item = None
    source_note = None

    if node is not None:
        if not node.get('success'):
            with _lock:
                _miss_cache[app_id] = now
                _trim_cache(_miss_cache)
            return False, 'not_found', None, None
        data = node.get('data') or {}
        item = parse_appdetails(app_id, data)
        if item is None:
            # 非本体（如 demo / 好友通行证 / DLC）：直接返回只读实时预览，不误报 404
            preview = _build_non_game_preview(app_id, data)
            if cached_live and cached_live.get('review_level'):
                preview['review_level'] = cached_live['review_level']
                preview['review_percent'] = cached_live['review_percent']
                preview['review_count'] = cached_live['review_count']
            return True, 'live_only', preview, '该条目属于 Steam 非本体内容（如试玩/扩展），已实时展示但不写入游戏主表。'
    else:
        # 二级兜底：api/appdetails 超时或被机房限流时，改解析 Steam 商店页 HTML
        page_item, page_err = _fetch_from_store_page(app_id, timeout=timeout)
        if page_item is not None:
            item = page_item
            source_note = 'Steam 详情 API 暂时受限，已通过商店页实时解析并自动缓存入库。'
        elif page_err is None:
            # 商店页明确重定向回首页（不存在）且没有搜索快照
            if not cached_live:
                with _lock:
                    _miss_cache[app_id] = now
                    _trim_cache(_miss_cache)
                return False, 'not_found', None, None
        # 三级兜底：仍失败但有搜索快照，直接展示快照，绝不对刚搜到的游戏报 404
        if item is None and cached_live is not None:
            notice = 'Steam 详情接口暂时受限（%s），当前展示实时搜索快照，可点击「刷新实时价」重试完整同步。' % (
                api_err or page_err or '网络波动'
            )
            return True, 'live_only', cached_live, notice
        if item is None:
            return False, 'error', None, api_err or page_err or '无法连接 Steam 接口'

    # 合并评分档：优先搜索快照缓存 → 本地已有评分 → 商店页补抓
    existing = conn.execute(
        'SELECT review_level, review_percent, review_count FROM games WHERE app_id = ?',
        (app_id,),
    ).fetchone()
    if not item.get('review_level'):
        if cached_live and (cached_live.get('review_level') or cached_live.get('review_percent') is not None):
            item['review_level'] = cached_live.get('review_level')
            item['review_percent'] = cached_live.get('review_percent')
            if cached_live.get('review_count'):
                item['review_count'] = cached_live.get('review_count')
        elif existing and existing['review_level']:
            item['review_level'] = existing['review_level']
            item['review_percent'] = existing['review_percent']
            if existing['review_count']:
                item['review_count'] = existing['review_count']
        else:
            try:
                r_lv, r_pct, r_cnt = review_scraper.fetch(app_id, timeout=min(timeout, 6))
                if r_lv or r_pct is not None:
                    item['review_level'] = r_lv
                    item['review_percent'] = r_pct
                    if r_cnt:
                        item['review_count'] = r_cnt
            except Exception:  # noqa: BLE001
                pass

    if not item.get('genres') and cached_live and cached_live.get('genres'):
        item['genres'] = cached_live['genres']

    try:
        upsert_game(conn, item)
    except sqlite3.OperationalError as exc:
        # 容器/服务器磁盘只读时不抛 500，返回实时只读预览
        item['is_live'] = True
        return True, 'live_only', item, '已实时抓取 Steam 数据（本地数据库只读未落盘：%s）。' % exc

    with _lock:
        _miss_cache.pop(app_id, None)
    return True, 'fetched', None, source_note
