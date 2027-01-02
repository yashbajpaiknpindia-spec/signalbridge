import time, threading, db, bybit, sim, store
now = lambda: int(time.time() * 1000)
lock = threading.Lock()
waiting, imported, tried = {}, {}, {}

def result(side, entry, price, worst, margin, lev, mode, capital, extra=0, mm=0):
    """PnL and drawdown (USDT). Isolated can lose margin plus top-ups, cross the total capital."""
    d = 1 if side == "Buy" else -1
    size = margin * lev
    limit = margin + extra if mode == "isolated" else capital
    dd = min(0, d * (worst - entry) / entry * size)
    if dd <= -(limit - size * mm / 100):
        return -limit, -limit, "liquidated"
    return max(d * (price - entry) / entry * size, -limit), dd, "closed"

def save(ident, **v):
    db.q(f"update trades set {','.join(k + '=?' for k in v)} where id=?", (*v.values(), ident))

def insert(**v):
    db.q(f"insert into trades({','.join(v)}) values({','.join('?' * len(v))})", tuple(v.values()))

def known(acc, t):
    return db.q("select 1 as x from trades where account_id=? and symbol=? and side=? and src_opened=?", (acc["id"], t["symbol"], t["side"], t["opened"]))

def blocked(s, need, at=None):
    """Why the limits refuse `need` rupees, now or as they stood at `at`. Empty when they allow it."""
    if at is None:
        used = db.q("select count(*) n, coalesce(sum(margin+coalesce(extra,0)),0) m from trades where status='open'")[0]
        done = db.q("select * from trades where status in ('closed','liquidated')")
    else:
        used = db.q("select count(*) n, coalesce(sum(margin+coalesce(extra,0)),0) m from trades where status!='skipped' and opened<=? and (closed is null or closed>?)", (at, at))[0]
        done = db.q("select * from trades where status in ('closed','liquidated') and closed<=?", (at,))
    free = s["capital"] + sum(sim.costs(r, s)["net"] for r in done) - used["m"]
    if used["n"] >= s["slots"]:
        return f"slots full ({used['n']} of {int(s['slots'])} in use)"
    return f"not enough capital: needs ₹{need:,.0f}, ₹{max(free, 0):,.0f} free" if need > free else ""

def follow(t, cur, s, shown=None):
    """Make the paper position match the demo's entry and averaged size. Records why when it cannot."""
    _, avg, ratio, n = sim.demo(cur)
    save(t["id"], averages=n, demo_avg=avg, demo_ratio=ratio)
    old = t.get("note") or ""
    if not s["copy_avg"]:
        note = "demo averaged but copying the average is switched off" if n else ""
    else:
        margin = (t["base"] or s["per_trade"]) * ratio
        more = margin - t["margin"]
        why = blocked(dict(s, slots=1e9), more) if more > 1e-6 else ""
        if why:
            note = f"average not copied, {why}"
        else:
            entry = shown or avg  # Bybit's own average while open, which also handles partial closes
            margin = max(margin, t["margin"])
            late = old.startswith("average not copied") or old.startswith("average copied late")
            note = "average copied late, at the demo's price, once capital was free" if late else ""
            t.update(entry=entry, margin=margin)
            save(t["id"], entry=entry, margin=margin)
    t["note"] = note
    save(t["id"], note=note)

done_for = [None]  # settings and data the stored closed trades were last calculated with
recalc_lock = threading.Lock()
CLOSED = "closed is not null and status!='open'"

def recalculate(start=True):
    """Rewrite every closed trade from the demo's own fills at the current settings, with the same
    calculation as Simulation. Returns (still waiting for downloads, trades with no stored demo fills)."""
    with recalc_lock:
        s = db.settings()
        rows = db.q(f"select * from trades where {CLOSED} order by opened, id")
        stamp = (tuple(sorted(s.items())), len(rows), max((r["closed"] for r in rows), default=0))
        if done_for[0] and done_for[0][0] == stamp:
            return 0, done_for[0][1]
        dated = [r["src_opened"] for r in rows if r["src_opened"]]
        if not dated:
            return 0, len(rows)
        ids = {r["account_id"] for r in rows}
        accounts = [a for a in db.q("select * from accounts") if a["id"] in ids]
        signals, pending = sim.run(accounts, min(90, int((now() - min(dated)) / 86400000) + 2), s, False, start)
        if pending or store.job["running"]:
            return pending or 1, 0  # never write a half-known result
        demo = {(x["account_id"], x["symbol"], x["side"], x["opened"]): x for x in signals}
        pairs = [(r, demo[k]) for r in rows if (k := (r["account_id"], r["symbol"], r["side"], r["src_opened"])) in demo]
        unmatched = len(rows) - len(pairs)
        if pairs:
            db.q("create table if not exists trades_before_recalc as select * from trades")  # one-time backup
            pairs.sort(key=lambda p: p[1]["opened"])
            out = sim.book([x for r, x in pairs], s)[1]
            updates = []
            for t in out:
                r, x = pairs[t["key"]]
                v = t["would"] if t["status"] == "skipped" else t
                skipped = t["status"] == "skipped"
                updates.append((v["entry"], x["first"], t["exit"], t["closed"], v["worst"], v["margin"], s["per_trade"], v["leverage"], v["mode"], v["extra"], v["adds"], x["averages"],
                                x["demo_avg"], x["demo_ratio"], 0 if skipped else v["pnl"], 0 if skipped else v["roi"], 0 if skipped else v["max_dd"],
                                t["status"], t["note"] if skipped else "liquidated before the demo's average filled" if v["early"] else "",
                                t["overlap"], r["id"]))
            db.many("update trades set entry=?, src_entry=?, exit=?, closed=?, worst=?, margin=?, base=?, leverage=?, mode=?, extra=?, adds=?, averages=?, "
                    "demo_avg=?, demo_ratio=?, pnl=?, roi=?, max_dd=?, status=?, note=?, overlap=? where id=?", updates)
        rows = db.q(f"select * from trades where {CLOSED}")
        done_for[0] = ((tuple(sorted(s.items())), len(rows), max((r["closed"] for r in rows), default=0)), unmatched)
        return 0, unmatched

def update(t, price, s, closed=None, p=None, **more):
    """Apply a new price: top up margin if due, then PnL, drawdown and liquidation."""
    side, extra, adds = t["side"], t["extra"] or 0, t["adds"] or 0
    worst = (min if side == "Buy" else max)(t["worst"] or t["entry"], price)
    n, total = sim.topups(side, t["src_entry"] or t["entry"], worst, dict(s, leverage=t["leverage"], mode=t["mode"]), t["entry"], t["margin"])
    if n > adds and (total - extra) <= s["capital"]:
        adds, extra = n, total
    pnl, dd, status = result(side, t["entry"], price, worst, t["margin"], t["leverage"], t["mode"], s["capital"], extra, s["mm_pct"])
    dd = min(dd, t["max_dd"] or 0)
    done = closed or status == "liquidated"
    if status == "liquidated" and not closed:
        more["note"] = "liquidated while the demo was still open, so its later averages are not copied"
    save(t["id"], mark=price, worst=worst, extra=extra, adds=adds, pnl=pnl, roi=pnl / (t["margin"] + extra) * 100, max_dd=dd,
         status=status if done else "open", closed=(closed or now()) if done else None, exit=price if done else None, **more)

def sync(acc):
    s = db.settings()
    live = {(p["symbol"], p["side"]): p for p in bybit.pages(acc, "/v5/position/list", category="linear", settleCoin="USDT", limit=200) if float(p["size"]) > 0}
    orders = list(bybit.pages(acc, "/v5/order/realtime", category="linear", settleCoin="USDT", limit=50)) if live else []
    cache = {}
    def lifecycle(symbol):
        if symbol not in cache:
            cache[symbol] = sim.rebuild(store.latest(acc, symbol))
        return cache[symbol]
    for t in db.q("select * from trades where account_id=? and closed is null and status in ('open','skipped')", (acc["id"],)):
        key = (t["symbol"], t["side"])
        p = live.get(key)
        changed = p and (float(p["size"]) != t["src_size"] or float(p["avgPrice"]) != t["src_avg"])
        unmatched = (p and t["status"] == "open" and s["copy_avg"] and abs(t["entry"] / float(p["avgPrice"]) - 1) > 1e-4
                     and time.time() - tried.get(t["id"], 0) > 30)  # keep retrying until the entry matches
        cur = lifecycle(t["symbol"])[1].get(key) if changed or unmatched else None
        if p and not (cur and t["src_opened"] and cur["opened"] != t["src_opened"]):
            live.pop(key)  # same position as before
            if t["status"] == "skipped":
                continue
            if cur:
                tried[t["id"]] = time.time()
                size = float(p["size"])
                if abs(cur["size"] - size) > 1e-9 * max(1, size):  # don't mark as seen: look again next second
                    save(t["id"], note="waiting for the demo's fills to arrive from Bybit (if this stays, the position is older than the stored history)")
                else:
                    follow(t, cur, s, float(p["avgPrice"]))
                    save(t["id"], src_size=size, src_avg=float(p["avgPrice"]))
            update(t, float(p["markPrice"]), s, exits=sim_exits(p, orders, s["usdt_inr"]))
            continue
        if t["status"] == "skipped":
            real = next((d for d in lifecycle(t["symbol"])[0] if d["side"] == t["side"] and d["opened"] == t["src_opened"]), None)
            if real:  # keep the exit so a missed trade can be replayed later
                save(t["id"], closed=real["closed"], exit=real["exit"], worst=store.worst(acc, real))
            else:
                save(t["id"], closed=now())
            continue
        real = next((d for d in lifecycle(t["symbol"])[0] if d["side"] == t["side"] and d["opened"] == t["src_opened"]), None)
        if real:  # exact fill price and time of this very position
            follow(t, real, s)  # an average filled just before the close must still be copied
            update(t, real["exit"], s, closed=real["closed"], exit_reason=real["why"], close_delay=max(0, now() - real["closed"]))
        else:
            waiting[t["id"]] = waiting.get(t["id"], 0) + 1
            if waiting[t["id"]] > 30:
                update(t, t["mark"], s, closed=now(), exit_reason="close fill not found, last mark price used")
    for (symbol, side), p in live.items():
        cur = lifecycle(symbol)[1].get((symbol, side))
        if not cur or known(acc, cur):
            continue  # fills not published yet, or this exact position was already copied
        with lock:
            first, entry, margin, n = sim.position(cur, s)
            if s["copy_avg"]:
                entry = float(p["avgPrice"])
            note = blocked(s, margin)
            _, avg, ratio, _ = sim.demo(cur)
            size, mark = float(p["size"]), float(p["markPrice"])
            original = size * float(p["avgPrice"]) * s["usdt_inr"]
            insert(account_id=acc["id"], symbol=symbol, side=side, entry=entry, src_entry=first, mark=mark, worst=entry,
                   opened=now(), src_opened=cur["opened"], src_size=size, src_avg=float(p["avgPrice"]), margin=margin, base=s["per_trade"], averages=n, demo_avg=avg, demo_ratio=ratio,
                   adds=0, extra=0, leverage=s["leverage"], mode=s["mode"], status="skipped" if note else "open", note=note, pnl=0, roi=0, max_dd=0,
                   overlap=db.q("select count(*) n from trades where status='open'")[0]["n"], gap=(mark - entry) / entry * 100 * (1 if side == "Buy" else -1),
                   size_diff=(margin * s["leverage"] - original) / original * 100, exits=sim_exits(p, orders, s["usdt_inr"]))
        bybit.log(acc["name"], f"signal to paper order {symbol}", max(0, now() - cur["opened"]), int(not note), note or "filled")
    if now() - imported.get(acc["id"], 0) > 30000:
        imported[acc["id"]] = now()
        catch_up(acc, s)
        recalculate()  # keeps stored closed trades on the current settings; does nothing if unchanged

def sim_exits(p, orders, rate):
    out = [f"{o.get('stopOrderType') or 'Close ' + o.get('orderType', '')} at ₹{(float(o.get('triggerPrice') or 0) or float(o.get('price') or 0)) * rate:,.8g}"
           for o in orders if o["symbol"] == p["symbol"] and o["side"] != p["side"] and (o.get("reduceOnly") or o.get("closeOnTrigger"))]
    if float(p.get("trailingStop") or 0):
        out.append(f"Trailing distance ₹{float(p['trailingStop']) * rate:,.8g}")
    return ", ".join(out)

def catch_up(acc, s):
    """Record trades that opened and closed without being seen (fast exits, restarts)."""
    store.refresh(acc)
    warm = 3
    known_worst = None
    for t in sim.rebuild(store.rows(acc, since=now() - 8 * 86400000))[0]:
        if t["closed"] < (acc["since"] or now()):
            continue
        if known(acc, t):  # fetch worst prices ahead of time so simulations stay instant
            known_worst = store.known_worsts() if known_worst is None else known_worst
            if warm and store.key(t) not in known_worst:
                warm -= 1
                store.worst(acc, t)
            continue
        first, entry, margin, n = sim.position(t, s)
        worst = store.worst(acc, t)
        adds, extra = sim.topups(t["side"], first, worst, s, entry, margin)
        _, avg, ratio, _ = sim.demo(t)
        with lock:
            note = blocked(s, margin + extra, t["opened"])
            pnl, dd, status = (0, 0, "skipped") if note else result(t["side"], entry, t["exit"], worst, margin, s["leverage"], s["mode"], s["capital"], extra, s["mm_pct"])
            insert(account_id=acc["id"], symbol=t["symbol"], side=t["side"], entry=entry, src_entry=first, exit=t["exit"], opened=t["opened"],
                   src_opened=t["opened"], closed=t["closed"], margin=margin, base=s["per_trade"], averages=n, demo_avg=avg, demo_ratio=ratio, adds=adds, extra=extra, worst=worst, leverage=s["leverage"],
                   mode=s["mode"], status=status, note=note, pnl=pnl, roi=pnl / (margin + extra) * 100, max_dd=dd,
                   overlap=db.q("select count(*) n from trades where status!='skipped' and opened<=? and (closed is null or closed>?)", (t["opened"], t["opened"]))[0]["n"], exit_reason=t["why"])

def safe(acc):
    try:
        sync(acc)
    except Exception as e:
        bybit.log(acc["name"], "sync", 0, 0, str(e)[:200])

def loop():
    busy = {}
    while True:
        try:
            for acc in db.q("select * from accounts"):
                if acc["id"] not in busy or not busy[acc["id"]].is_alive():
                    busy[acc["id"]] = threading.Thread(target=safe, args=(acc,), daemon=True)
                    busy[acc["id"]].start()
            db.q("delete from telemetry where at<?", (now() - 86400000,))
        except Exception as e:
            print("poller:", e)
        time.sleep(1)

def start():
    threading.Thread(target=loop, daemon=True).start()
