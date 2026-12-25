"""基础表与索引。已有图片库补列后才能建立依赖这些列的索引。"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        REAL NOT NULL,
    sid       TEXT NOT NULL,
    uid       TEXT NOT NULL,
    name      TEXT NOT NULL,
    text      TEXT NOT NULL,
    is_bot    INTEGER NOT NULL DEFAULT 0,
    reply_to  TEXT NOT NULL DEFAULT '',
    to_bot    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_messages_sid_id ON messages (sid, id);
CREATE INDEX IF NOT EXISTS idx_messages_ts ON messages (ts);
CREATE INDEX IF NOT EXISTS idx_messages_person ON messages (uid, id DESC) WHERE is_bot = 0;
CREATE INDEX IF NOT EXISTS idx_messages_bot_ts ON messages (sid, ts DESC, id DESC) WHERE is_bot = 1;
-- 群聊成员、会话内的最近发言检查。原有按 id 排序的索引仍供历史分页使用。
CREATE INDEX IF NOT EXISTS idx_bf_member_ts ON messages (sid, uid, ts) WHERE is_bot = 0;

CREATE TABLE IF NOT EXISTS people (
    uid            TEXT PRIMARY KEY,
    name           TEXT NOT NULL,
    aliases        TEXT NOT NULL DEFAULT '[]',
    msgs           INTEGER NOT NULL DEFAULT 0,
    with_bot       INTEGER NOT NULL DEFAULT 0,
    last_seen      REAL NOT NULL DEFAULT 0,
    last_with_bot  REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS memories (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    subject   TEXT NOT NULL,
    scope     TEXT NOT NULL DEFAULT 'public',
    cat       TEXT NOT NULL,
    kind      TEXT NOT NULL DEFAULT 'fact',
    tier      TEXT NOT NULL DEFAULT 'long',
    content   TEXT NOT NULL,
    day       TEXT NOT NULL DEFAULT '',
    created   REAL NOT NULL,
    updated   REAL NOT NULL,
    expires   REAL NOT NULL DEFAULT 0,
    archived  INTEGER NOT NULL DEFAULT 0,
    src       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_memories_subject ON memories (subject, scope, archived);
CREATE INDEX IF NOT EXISTS idx_bf_memory_expiry ON memories (expires) WHERE archived = 0 AND expires > 0;
CREATE INDEX IF NOT EXISTS idx_bf_memory_recent ON memories (subject, updated DESC, id DESC) WHERE archived = 0;

-- 控制台只增加旁表。原始记忆与来源保持不变，停用和缩小范围均可撤回。
CREATE TABLE IF NOT EXISTS bf_card_rules (
    mid INTEGER PRIMARY KEY,
    paused INTEGER NOT NULL DEFAULT 0,
    only_sid TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS bf_card_stats (
    mid INTEGER PRIMARY KEY,
    uses INTEGER NOT NULL,
    last_ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS bf_card_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mid INTEGER NOT NULL,
    ts REAL NOT NULL,
    kind TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS bf_card_recent ON bf_card_events(mid,id);
CREATE TABLE IF NOT EXISTS digests (
    id    INTEGER PRIMARY KEY AUTOINCREMENT,
    sid   TEXT NOT NULL,
    ts    REAL NOT NULL,
    text  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_digests_sid ON digests (sid, id);

CREATE TABLE IF NOT EXISTS images (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    key         TEXT NOT NULL UNIQUE,
    url         TEXT NOT NULL DEFAULT '',
    path        TEXT NOT NULL DEFAULT '',
    is_sticker  INTEGER NOT NULL DEFAULT 0,
    seen        INTEGER NOT NULL DEFAULT 0,
    descr       TEXT NOT NULL DEFAULT '',
    category    TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'seen',
    tried       INTEGER NOT NULL DEFAULT 0,
    origin      TEXT NOT NULL DEFAULT 'unknown',
    vision_ok   INTEGER NOT NULL DEFAULT 0,
    first_ts    REAL NOT NULL DEFAULT 0,
    last_ts     REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_images_status ON images (status, category);

CREATE TABLE IF NOT EXISTS usage (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            REAL NOT NULL,
    day           TEXT NOT NULL,
    source        TEXT NOT NULL,
    model         TEXT NOT NULL DEFAULT '',
    input_other   INTEGER NOT NULL DEFAULT 0,
    input_cached  INTEGER NOT NULL DEFAULT 0,
    output        INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_usage_day ON usage (day);
CREATE INDEX IF NOT EXISTS idx_bf_usage_ts ON usage(ts);
CREATE INDEX IF NOT EXISTS idx_bf_digests_ts ON digests(ts);

CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 她自己的日子：每天一行
CREATE TABLE IF NOT EXISTS life_days (
    day        TEXT PRIMARY KEY,
    slots      TEXT NOT NULL,              -- 当天各时间段，JSON
    line       TEXT NOT NULL DEFAULT '',   -- 一句话概括这一天
    share      TEXT NOT NULL DEFAULT '',   -- 想主动跟群友说的一件事："HH:MM 内容"
    shared     INTEGER NOT NULL DEFAULT 0,
    compressed INTEGER NOT NULL DEFAULT 0, -- 已经压进"那一周"的概括里
    created    REAL NOT NULL
);

-- 记忆的向量。另起一张表，不动 memories 的结构：删掉这张表，其余功能照旧
CREATE TABLE IF NOT EXISTS vectors (
    mem_id  INTEGER PRIMARY KEY,
    model   TEXT NOT NULL,   -- 哪个嵌入模型算的；换了模型就得重算
    text    TEXT NOT NULL,   -- 算的时候那条记忆的原文；记忆改了字就得重算
    vec     BLOB NOT NULL
);

-- 记忆的出处。也是另起一张表，不动 memories 的结构
CREATE TABLE IF NOT EXISTS origins (
    mem_id    INTEGER PRIMARY KEY,
    sid       TEXT NOT NULL DEFAULT '',     -- 出自哪个会话
    msg_from  INTEGER NOT NULL DEFAULT 0,   -- 那段聊天的消息编号范围
    msg_to    INTEGER NOT NULL DEFAULT 0,
    from_ids  TEXT NOT NULL DEFAULT '',     -- 做梦时由哪几条记忆合并 / 拆开 / 归纳而来，JSON 数组
    derived   INTEGER NOT NULL DEFAULT 0,   -- 1 = 这条是归纳出来的，不是谁原话说的
    ts        REAL NOT NULL
);

-- 他明确让记的（/记住、/改记忆）。平时整理和做梦都不能动它，记忆满了也不挤它
CREATE TABLE IF NOT EXISTS pins (
    mem_id  INTEGER PRIMARY KEY,
    ts      REAL NOT NULL
);

-- 他让忘掉的事。记着原话，是为了之后聊天里再出现时不重新记上
CREATE TABLE IF NOT EXISTS forgotten (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    subject  TEXT NOT NULL,
    text     TEXT NOT NULL,
    ts       REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_forgotten_subject ON forgotten (subject);
"""


def enable_incremental_vacuum(conn):
    """在初次创建表和启用 WAL 前设置。已有库保持原模式，避免升级时全库重写。"""
    if conn.execute("PRAGMA page_count").fetchone()[0] == 0:
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")


def reclaim_pages(conn):
    """与每日删除同事务，每次最多回收 200 页。仅在支持并启用增量回收的库上运行。"""
    mode = conn.execute("PRAGMA auto_vacuum").fetchone()
    if mode and mode[0] == 2 and conn.execute("PRAGMA freelist_count").fetchone()[0]:
        # 每归还一页，SQLite 都会产生一行空结果。完整读取才会执行完整批次。
        conn.execute("PRAGMA incremental_vacuum(200)").fetchall()
