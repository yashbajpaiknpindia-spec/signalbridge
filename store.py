"""Demo fills and worst prices are downloaded once, kept in the database and reused."""
import json, time, threading
from concurrent.futures import ThreadPoolExecutor
import db, sim

DAY = 86400000
KEEP = ("execId", "symbol", "side", "execQty", "execPrice", "execTime", "closedSize", "orderId", "execFee", "stopOrderType", "orderType")
locks = {}

def save(acc, fills):
    db.many("insert into fills(account_id,exec_id,symbol,at,data) values(?,?,?,?,?) on conflict do nothing",
            [(acc["id"], f.get("execId") or f"{f.get('orderId')}:{f['execTime']}:{f['execQty']}:{f['execPrice']}", f["symbol"], int(f["execTime"]),
              json.dumps({k: f[k] for k in KEEP if k in f})) for f in fills])

def coverage(acc):
    r = db.q("select lo, hi from coverage where account_id=?", (acc["id"],))
    return (r[0]["lo"], r[0]["hi"]) if r else None

def refresh(acc, days=7):
    """Fetches only what is not stored yet: older days if asked, and anything after the last download."""
    with locks.setdefault(acc["id"], threading.Lock()):
        now = int(time.time() * 1000)
        start, have = now - days * DAY, coverage(acc)
        if not have:
            save(acc, sim.span(acc, start, now))
            lo = start
        else:
            lo, hi = have
            if start < lo - 3600000:
                save(acc, sim.span(acc, start, lo))
                lo = start
            save(acc, sim.span(acc, hi - 600000, now))  # overlap catches late fills
        db.q("insert into coverage(account_id,lo,hi) values(?,?,?) on conflict(account_id) do update set lo=excluded.lo, hi=excluded.hi", (acc["id"], lo, now))

def ensure(acc, days, download=False):
    """Stored data is enough unless it does not reach back far enough or new trades were asked for."""
    if download or not covers(acc, days):
        refresh(acc, days)

def covers(acc, days):
    have = coverage(acc)
    return bool(have) and int(time.time() * 1000) - days * DAY >= have[0] - 3600000

job = dict(running=False, step="", done=0, total=0, failed=0, error="")
job_gate = threading.Lock()

def start(accounts, days, download=False):
    """Fetch missing fills and worst prices on a separate thread. One job at a time."""
    with job_gate:
        if job["running"]:
            return
        job.update(running=True, step="Downloading trades", done=0, total=0, failed=0, error="")
    threading.Thread(target=work, args=(list(accounts), days, download), daemon=True).start()

def work(accounts, days, download):
    def one(pair):
        try:
            worst(*pair)
        except Exception as e:
            job["failed"] += 1
            job["error"] = str(e)[:200]
        job["done"] += 1
    try:
        pairs, since = [], int(time.time() * 1000) - days * DAY
        for acc in accounts:
            ensure(acc, days, download)
            pairs += [(acc, t) for t in sim.rebuild(rows(acc))[0] if t["opened"] >= since]
        stored = {r["k"] for r in db.q("select k from worst")}
        missing = [(a, t) for a, t in pairs if key(t) not in stored]
        job.update(step="Downloading price ranges", total=len(missing))
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(one, missing))
    except Exception as e:
        job["error"] = str(e)[:200]
    finally:
        job["running"] = False

def rows(acc, symbol=None, since=0):
    sql, args = "select data from fills where account_id=? and at>=?", (acc["id"], since)
    if symbol:
        sql, args = sql + " and symbol=?", args + (symbol,)
    return sorted((json.loads(r["data"]) for r in db.q(sql, args)), key=lambda f: int(f["execTime"]))

def latest(acc, symbol):
    """Live copying: pull this coin's newest fills, then return its whole stored history."""
    now = int(time.time() * 1000)
    have = coverage(acc)
    save(acc, sim.span(acc, max(now - 7 * DAY, have[1] - 600000) if have else now - 7 * DAY, now, symbol))
    return rows(acc, symbol)

def key(t):
    return f"{t['symbol']}:{t['side']}:{t['opened']}:{t['closed']}"

def worst(acc, t):
    r = db.q("select v from worst where k=?", (key(t),))
    if r:
        return r[0]["v"]
    v = sim.worst_price(acc, t)
    db.q("insert into worst(k,v) values(?,?) on conflict do nothing", (key(t), v))
    return v

def known_worsts():
    return {r["k"]: r["v"] for r in db.q("select * from worst")}

def legs():
    """Each stored position's orders, so a replay can tell when each average happened."""
    out = {}
    for acc in db.q("select * from accounts"):
        done, live = sim.rebuild(rows(acc))
        for t in done + list(live.values()):
            out[(acc["id"], t["symbol"], t["side"], t["opened"])] = t["legs"]
    return out

def forget(account_id):
    db.q("delete from fills where account_id=?", (account_id,))
    db.q("delete from coverage where account_id=?", (account_id,))
