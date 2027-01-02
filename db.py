import os, sqlite3, time

URL = os.getenv("DATABASE_URL")  # Render Postgres; SQLite is only for local runs
PATH = os.getenv("DB_PATH", "shaker.db")
DEFAULTS = {"capital": "1000", "per_trade": "50", "leverage": "10", "slots": "5", "mode": "isolated", "add_step": "10", "add_times": "3", "add_amount": "0", "copy_avg": "1", "mm_pct": "1", "usdt_inr": "90", "fee_pct": "0.05", "gst_pct": "18"}
if URL:
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool
    pool = ConnectionPool(URL, max_size=8, kwargs={"row_factory": dict_row, "options": "-c search_path=market_shaker"}, check=ConnectionPool.check_connection)

def q(sql, args=()):
    if URL:
        with pool.connection() as c:
            cur = c.execute(sql.replace("?", "%s") if args else sql, args or None)
            return cur.fetchall() if cur.description else []
    c = sqlite3.connect(PATH, timeout=20)
    c.row_factory = sqlite3.Row
    try:
        with c:
            return [dict(r) for r in c.execute(sql, args).fetchall()]
    finally:
        c.close()

def many(sql, rows):
    if not rows:
        return
    if URL:
        with pool.connection() as c:
            c.cursor().executemany(sql.replace("?", "%s"), rows)
        return
    c = sqlite3.connect(PATH, timeout=20)
    try:
        with c:
            c.executemany(sql, rows)
    finally:
        c.close()

def init():
    if URL:
        q("create schema if not exists market_shaker")
    ident = "bigserial primary key" if URL else "integer primary key"
    real = "double precision"
    q(f"create table if not exists accounts(id {ident}, name text, key text, secret text)")
    q(f"""create table if not exists trades(id {ident}, account_id bigint, symbol text, side text,
      entry {real}, exit {real}, mark {real}, opened bigint, closed bigint, margin {real}, leverage {real}, mode text,
      status text, pnl {real}, roi {real}, max_dd {real}, overlap int, note text,
      src_opened bigint, gap {real}, size_diff {real}, close_delay bigint)""")
    q(f"create table if not exists telemetry(id {ident}, at bigint, account text, call text, ms {real}, ok int, detail text)")
    q("create table if not exists settings(k text primary key, v text)")
    for col in ("exits text", "exit_reason text", "worst " + real, "extra " + real, "src_entry " + real, "src_size " + real, "src_avg " + real, "averages int", "base " + real, "adds int", "demo_avg " + real, "demo_ratio " + real, "accounts since bigint"):
        try:
            table, col = ("accounts", col[9:]) if col.startswith("accounts ") else ("trades", col)
            q(f"alter table {table} add column {col}")
        except Exception as e:
            if "exists" not in str(e) and "duplicate" not in str(e):
                raise
    q("update accounts set since=? where since is null", (int(time.time() * 1000),))
    for k, v in DEFAULTS.items():
        q("insert into settings values(?,?) on conflict do nothing", (k, v))
    if not q("select 1 as x from settings where k='averaging_on'"):  # switch existing installs on, once
        q("update settings set v='1' where k='copy_avg'")
        q("insert into settings values('averaging_on','1')")
    q(f"create table if not exists fills(account_id bigint, exec_id text, symbol text, at bigint, data text, primary key(account_id, exec_id))")
    q("create index if not exists trades_source on trades(account_id, symbol, side, src_opened)")
    q("create index if not exists trades_open on trades(status, closed)")
    q("create index if not exists fills_time on fills(account_id, at)")
    q("create table if not exists coverage(account_id bigint primary key, lo bigint, hi bigint)")
    q(f"create table if not exists worst(k text primary key, v {real})")

def settings():
    s = {r["k"]: r["v"] for r in q("select * from settings")}
    return {k: (v if k == "mode" else float(v)) for k, v in s.items()}
