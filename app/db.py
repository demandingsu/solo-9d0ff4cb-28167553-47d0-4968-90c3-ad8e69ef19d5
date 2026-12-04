"""SQLite 连接与建表。

拆线采用软删除（rows.ripped=1），实织记录始终保留在库中；
查询进度时只统计 ripped=0 的有效行。
"""
import os
import sqlite3

from flask import current_app, g

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS chart (
    id          INTEGER PRIMARY KEY,
    row_no      INTEGER NOT NULL UNIQUE,
    letter      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pieces (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS palette (
    id          INTEGER PRIMARY KEY,
    color       TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS rows (
    id          INTEGER PRIMARY KEY,
    piece_id    INTEGER NOT NULL REFERENCES pieces(id),
    row_no      INTEGER NOT NULL,
    color       TEXT NOT NULL,
    ripped      INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
-- 同一袖片同一行号只允许有一条有效（未拆）记录，拆掉的历史记录仍保留。
CREATE UNIQUE INDEX IF NOT EXISTS ux_active_row
    ON rows(piece_id, row_no) WHERE ripped = 0;

CREATE TABLE IF NOT EXISTS schemes (
    id          INTEGER PRIMARY KEY,
    kind        TEXT NOT NULL CHECK (kind IN ('trial','adopted')),
    status      TEXT NOT NULL CHECK (status IN ('active','superseded')),
    mapping     TEXT NOT NULL,          -- JSON: 字母 -> 颜色
    palette     TEXT NOT NULL,          -- JSON: 试算/采用时的可用色快照
    cost_left   INTEGER NOT NULL,
    cost_right  INTEGER NOT NULL,
    total_cost  INTEGER NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS adoption_logs (
    id          INTEGER PRIMARY KEY,
    result      TEXT NOT NULL CHECK (result IN ('accepted','rejected')),
    reason      TEXT,
    mapping     TEXT NOT NULL,          -- JSON
    palette     TEXT NOT NULL,          -- JSON
    created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS rip_logs (
    id          INTEGER PRIMARY KEY,
    piece_id    INTEGER NOT NULL REFERENCES pieces(id),
    row_no      INTEGER NOT NULL,
    color       TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- 记工单：工位无电脑，先打印记工单，回来后凭单号补记实织线色。
CREATE TABLE IF NOT EXISTS tickets (
    id          INTEGER PRIMARY KEY,
    code        TEXT NOT NULL UNIQUE,       -- 单号，如 D00001
    status      TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','void')),
    created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- 领单时各袖片的快照：起始行、待织行（行号+字母）、拆线标记。
-- piece_id 不挂外键：重置样例会重建 pieces，旧单快照仍保留备查（整单已作废）。
CREATE TABLE IF NOT EXISTS ticket_pieces (
    id          INTEGER PRIMARY KEY,
    ticket_id   INTEGER NOT NULL REFERENCES tickets(id),
    piece_id    INTEGER NOT NULL,
    piece_name  TEXT NOT NULL,
    start_row   INTEGER NOT NULL,           -- 领单时该片的下一行号
    rows_json   TEXT NOT NULL,              -- JSON: [{row_no, letter}...] 待织行
    rip_mark    INTEGER NOT NULL DEFAULT 0  -- 领单时该片 rip_logs 最大 id
);
"""


def get_db():
    if "db" not in g:
        conn = sqlite3.connect(current_app.config["DATABASE"])
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        g.db = conn
    return g.db


def close_db(exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db(app):
    conn = sqlite3.connect(app.config["DATABASE"])
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()
