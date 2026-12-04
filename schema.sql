-- Steam 国区查价找游网站 · 建表脚本（SQLite 3）
-- 两张表：games 存当前状态，price_snapshots 存价格轨迹
-- 字段口径见 docs/01-字段与档位口径.md

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS games (
    app_id           INTEGER PRIMARY KEY,          -- Steam AppID
    name             TEXT    NOT NULL,             -- 中文名（l=schinese）
    name_en          TEXT,                         -- 英文名（CheapShark title）

    item_type        TEXT    DEFAULT 'game',       -- game / dlc / demo，本作业只留 game
    is_free          INTEGER DEFAULT 0,            -- 1 = 永久免费
    price_status     TEXT    DEFAULT 'normal',     -- normal/free/coming_soon/unavailable
    current_price    INTEGER,                      -- 国区现价（分），0 表示限时免费
    original_price   INTEGER,                      -- 原价（分）
    discount_percent INTEGER DEFAULT 0,            -- 0-100，以 Steam 返回为准
    currency         TEXT    DEFAULT 'CNY',

    historical_low   INTEGER,                      -- 历史最低价（分），只统计付费价
    previous_low     INTEGER,                      -- 上一次史低（分），判定 new 用
    low_date         TEXT,                         -- 史低发生日期 YYYY-MM-DD
    low_badge        TEXT,                         -- new/equal/near/above

    review_level     TEXT,                         -- overwhelming/very_positive/positive/
                                                   -- mostly_positive/mixed/mostly_negative/
                                                   -- negative/very_negative/few
    review_percent   REAL,                         -- 好评率 0-100
    review_count     INTEGER,                      -- 评测总数

    genres           TEXT    DEFAULT '',           -- 逗号分隔，如 '动作,独立,角色扮演'
    modes            TEXT    DEFAULT '',           -- 逗号分隔，如 'single,coop'
    schinese         INTEGER DEFAULT 0,            -- 1 = 支持简体中文

    header_image     TEXT,
    short_description TEXT,
    release_date     TEXT,                         -- YYYY-MM-DD
    metacritic       INTEGER,

    hot_score        REAL    DEFAULT 0,
    last_synced_at   TEXT,                         -- 北京时间 YYYY-MM-DD HH:MM:SS
    sync_status      TEXT    DEFAULT 'pending',    -- pending/done/failed/skipped
    last_error       TEXT,

    CHECK (current_price IS NULL OR current_price >= 0),
    CHECK (discount_percent BETWEEN 0 AND 100),
    CHECK (price_status IN ('normal','free','coming_soon','unavailable')),
    CHECK (low_badge IS NULL OR low_badge IN ('new','equal','near','above')),
    CHECK (sync_status IN ('pending','done','failed','skipped'))
);

CREATE TABLE IF NOT EXISTS price_snapshots (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    app_id      INTEGER NOT NULL,
    captured_at TEXT    NOT NULL,
    price       INTEGER NOT NULL,
    original_price INTEGER,
    discount_percent INTEGER DEFAULT 0,
    FOREIGN KEY (app_id) REFERENCES games(app_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS region_prices (
    app_id           INTEGER NOT NULL,
    region           TEXT    NOT NULL,             -- us / jp / hk / tr / ua
    currency         TEXT    NOT NULL,             -- USD / JPY / HKD / UAH
    current_price    INTEGER,                      -- 该区现价（Steam 原始 *100 整数）
    original_price   INTEGER,                      -- 该区原价（Steam 原始 *100 整数）
    discount_percent INTEGER DEFAULT 0,
    formatted_price  TEXT,                         -- Steam 官方格式化现价
    formatted_orig   TEXT,                         -- Steam 官方格式化原价
    cny_equiv        INTEGER,                      -- 按参考汇率折合人民币（分）
    price_status     TEXT    DEFAULT 'normal',     -- normal / free / unavailable
    updated_at       TEXT    NOT NULL,
    PRIMARY KEY (app_id, region),
    FOREIGN KEY (app_id) REFERENCES games(app_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_games_price  ON games(current_price);
CREATE INDEX IF NOT EXISTS idx_games_low    ON games(historical_low);
CREATE INDEX IF NOT EXISTS idx_games_badge  ON games(low_badge, discount_percent DESC);
CREATE INDEX IF NOT EXISTS idx_games_level  ON games(review_level);
CREATE INDEX IF NOT EXISTS idx_snap_app     ON price_snapshots(app_id, captured_at DESC);
CREATE INDEX IF NOT EXISTS idx_region_app   ON region_prices(app_id);
