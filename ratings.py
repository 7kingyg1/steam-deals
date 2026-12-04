# -*- coding: utf-8 -*-
"""评分档映射：CheapShark 的英文档位 → Steam 商店的中文档位。

Steam 商店的档位文字由好评率区间决定，但具体叫法以官方为准，
所以这里只做「英文 → 中文档位」的一一映射，不按百分比自己造档位。
"""

REVIEW_LEVEL_CN = {
    'overwhelming': '好评如潮',
    'very_positive': '特别好评',
    'positive': '好评',
    'mostly_positive': '多半好评',
    'mixed': '褒贬不一',
    'mostly_negative': '多半差评',
    'negative': '差评',
    'very_negative': '差评如潮',
    'few': '评价较少',
}

REVIEW_LEVEL_ORDER = [
    'overwhelming', 'very_positive', 'positive', 'mostly_positive',
    'mixed', 'mostly_negative', 'negative', 'very_negative',
]

_MAP = {
    'overwhelmingly positive': 'overwhelming',
    'very positive': 'very_positive',
    'positive': 'positive',
    'mostly positive': 'mostly_positive',
    'mixed': 'mixed',
    'mostly negative': 'mostly_negative',
    'negative': 'negative',
    'very negative': 'very_negative',
    'overwhelmingly negative': 'very_negative',
    'no user reviews': None,
}

MIN_REVIEW_COUNT = 100  # 少于这个数降级为「评价较少」，不参与评分筛选


def map_review_level(text, count=None):
    """返回 (level, percent 占位)；text 为空或样本不足返回 None / 'few'。"""
    if count is not None:
        try:
            count = int(count)
        except (TypeError, ValueError):
            count = None
    if count is not None and count < MIN_REVIEW_COUNT:
        return 'few'
    if not text:
        return None
    return _MAP.get(text.strip().lower())


def level_cn(level):
    return REVIEW_LEVEL_CN.get(level, '')
