"""Rebuilds positions from Bybit fills. Live copying, auto-import and simulation all use this."""
import time, bybit

def span(acc, start, end, symbol=None):
    """Bybit allows 7 days per request window."""
    out = []
    while start < end:
        stop = min(start + 7 * 86400000 - 1, end)
        out += bybit.pages(acc, "/v5/execution/list", category="linear", symbol=symbol, execType="Trade", startTime=start, endTime=stop, limit=100)
        start = stop + 1
    return out

def rebuild(rows):
    """Returns (closed positions, open positions). Each order that adds size is one leg."""
    live, done = {}, []
    for f in rows:
        sym, qty, price, at = f["symbol"], float(f["execQty"]), float(f["execPrice"]), int(f["execTime"])
        closing = float(f.get("closedSize") or 0)
        key = (sym, "Sell" if f["side"] == "Buy" else "Buy")
        p = live.get(key)
        if closing and p:
            used = min(closing, p["size"])
            p["size"] -= used
            p["out"] += used * price
            p["outq"] += used
            p["fee"] += float(f.get("execFee") or 0) * used / qty
            if p["size"] < 1e-9:
                kind = f.get("stopOrderType")
                p.update(closed=at, exit=p["out"] / p["outq"], why=kind if kind not in (None, "", "UNKNOWN") else f.get("orderType", "Market") + " order")
                done.append(live.pop(key))
        if qty - closing > 1e-9:
            p = live.setdefault((sym, f["side"]), {"symbol": sym, "side": f["side"], "opened": at, "size": 0, "out": 0, "outq": 0, "fee": 0, "legs": {}})
            p["size"] += qty - closing
            p["fee"] += float(f.get("execFee") or 0) * (qty - closing) / qty
            leg = p["legs"].setdefault(f.get("orderId") or at, [0, 0])
            leg[0] += qty - closing
            leg[1] += (qty - closing) * price
    return done, live

def demo(t):
    """The demo's own numbers: first fill price, average price, size multiple from averaging, times averaged."""
    legs = list(t["legs"].values())
    total = sum(v for q, v in legs)
    return legs[0][1] / legs[0][0], total / sum(q for q, v in legs), total / legs[0][1], len(legs) - 1

def position(t, s):
    """Paper position. copy_avg=1 mirrors the demo's averaging; 0 takes one entry of per_trade only."""
    first, avg, ratio, n = demo(t)
    return (first, avg, s["per_trade"] * ratio, n) if s["copy_avg"] else (first, first, s["per_trade"], n)

def costs(t, s):
    """Trading fees on both sides, including the GST charged on them."""
    if t["status"] == "skipped":
        return dict(fee=0, net=0)
    size = t["margin"] * t["leverage"]
    fee = (size + size * (t.get("exit") or t.get("mark") or t["entry"]) / t["entry"]) * s["fee_pct"] / 100 * (1 + s["gst_pct"] / 100)
    return dict(fee=fee, net=(t["pnl"] or 0) - fee)

def topups(side, first, worst, s, entry, margin):
    """Extra margin: one top-up per add_step % the coin moves against the original entry (isolated only).
    A top-up counts only if its trigger price is reached before the position would be liquidated."""
    if s["mode"] != "isolated" or s["add_step"] <= 0:
        return 0, 0
    d = 1 if side == "Buy" else -1
    amount = s["add_amount"] or s["per_trade"]
    n = 0
    while n < int(s["add_times"]):
        trigger = first * (1 - d * (n + 1) * s["add_step"] / 100)
        liquidation = entry * (1 - d * ((margin + n * amount) / (margin * s["leverage"]) - s["mm_pct"] / 100))
        eps = first * 1e-9
        if d * (worst - trigger) > eps or d * (trigger - liquidation) < -eps:
            break
        n += 1
    return n, n * amount

def worst_price(acc, t):
    mins = (t["closed"] - t["opened"]) / 60000
    iv = next(i for i in (1, 5, 15, 60, 240, 720) if mins / i < 990 or i == 720)
    k = bybit.get(acc, "/v5/market/kline", category="linear", symbol=t["symbol"], interval=iv,
                  start=t["opened"] - t["opened"] % (iv * 60000), end=t["closed"], limit=1000)["list"]
    prices = [float(c[3 if t["side"] == "Buy" else 2]) for c in k] + [t["exit"]]
    return min(prices) if t["side"] == "Buy" else max(prices)

def run(accounts, days, s, download=False, start=True, until=None):
    """Calculates from stored data only. Returns (signals, how many are still waiting for a download)."""
    import store
    if start and (download or not all(store.covers(a, days) for a in accounts)):
        store.start(accounts, days, download)
    since, pairs = int(time.time() * 1000) - days * 86400000, []
    for acc in accounts:
        pairs += [(acc, t) for t in rebuild(store.rows(acc))[0] if t["opened"] >= since and (until is None or t["closed"] <= until)]
    pairs.sort(key=lambda p: p[1]["opened"])
    known, past = store.known_worsts(), []
    for acc, t in pairs:
        if store.key(t) in known:
            first, avg, ratio, n = demo(t)
            past.append(dict(t, account=acc["name"], account_id=acc["id"], first=first, demo_avg=avg, demo_ratio=ratio, averages=n, worst=known[store.key(t)], src_opened=None))
    pending = len(pairs) - len(past)
    if pending and start:
        store.start(accounts, days)
    return past, pending

def item(r, legs=None):
    """A recorded trade turned back into a signal that any settings can be applied to."""
    ratio = r.get("demo_ratio") or (r["margin"] / r["base"] if r["base"] else 1 + (r["averages"] or 0))
    first = r["src_entry"] or r["entry"]
    prices = [r["exit"], r["worst"] or r["entry"]]
    return dict(r, legs=(legs or {}).get((r.get("account_id"), r["symbol"], r["side"], r.get("src_opened"))), first=first, demo_avg=r.get("demo_avg") or r["entry"], demo_ratio=ratio,
                worst=min(prices) if r["side"] == "Buy" else max(prices), note="")

def replay(rows, s):
    """Current settings applied to recorded closed trades. Nothing is written to the database."""
    return book([item(r) for r in sorted(rows, key=lambda r: r["opened"]) if r["exit"]], s)

def liquidation(t, mm):
    """Isolated liquidation price, and how many percent of price the trade had left before it."""
    if t["mode"] != "isolated" or not t["margin"] or t["status"] == "skipped":
        return dict(liq_price=None, liq_move=None, room=None)
    d = 1 if t["side"] == "Buy" else -1
    move = (t["margin"] + (t["extra"] or 0)) / (t["margin"] * t["leverage"]) * 100 - mm
    against = max(0, d * (t["entry"] - (t["worst"] or t["entry"])) / t["entry"] * 100)
    return dict(liq_price=t["entry"] * (1 - d * move / 100), liq_move=move, room=move - against)

def liquidated_before_average(t, s):
    """(entry, margin, price) if the position built so far would be gone before the demo's next average filled."""
    legs = list(t["legs"].values())
    side, d = t["side"], 1 if t["side"] == "Buy" else -1
    first_value = legs[0][1]
    qty = value = 0
    for (q, v), (nq, nv) in zip(legs, legs[1:]):
        qty, value = qty + q, value + v
        entry, margin, price = value / qty, s["per_trade"] * value / first_value, nv / nq
        extra = topups(side, t["first"], price, s, entry, margin)[1]
        if d * (price - entry) / entry * margin * s["leverage"] <= -(margin + extra - margin * s["leverage"] * s["mm_pct"] / 100):
            return entry, margin, price

def alone(t, s, capital=None):
    """One signal under these settings, ignoring slot and capital limits."""
    from engine import result
    side = t["side"]
    entry, ratio = (t["demo_avg"], t["demo_ratio"]) if s["copy_avg"] else (t["first"], 1)
    margin, worst = s["per_trade"] * ratio, t["worst"]
    early = None
    if s["copy_avg"] and s["mode"] == "isolated" and t.get("legs"):
        early = liquidated_before_average(t, s)
    if early:
        entry, margin, worst = early
    adds, extra = topups(side, t["first"], worst, s, entry, margin)
    pnl, dd, status = result(side, entry, t["exit"], worst, margin, s["leverage"], s["mode"], s["capital"] if capital is None else capital, extra, s["mm_pct"])
    out = dict(t, entry=entry, margin=margin, adds=adds, extra=extra, leverage=s["leverage"], mode=s["mode"],
               pnl=pnl, max_dd=dd, status=status, early=bool(early), roi=pnl / (margin + extra) * 100)
    out.update(costs(out, s))
    out.update(liquidation(out, s["mm_pct"]), base=s["per_trade"], src_entry=t["first"])
    d = 1 if side == "Buy" else -1
    out["orig"] = d * (t["exit"] - t["demo_avg"]) / t["demo_avg"] * 100 * s["leverage"] if t.get("demo_avg") else None
    out["captured"] = out["roi"] / out["orig"] * 100 if out["orig"] and out["orig"] > 0 else None
    return out

def book(items, s):
    """Signals in time order against the slot and capital limits."""
    equity = peak = s["capital"]
    max_dd = peak_cap = 0
    running, rows = [], []
    def settle(until):
        nonlocal equity, peak, max_dd
        for r in sorted([r for r in running if r["closed"] <= until], key=lambda r: r["closed"]):
            running.remove(r)
            equity += r["net"]
            peak = max(peak, equity)
            max_dd = max(max_dd, peak - equity)
    for i, signal in enumerate(items):
        settle(signal["opened"])
        t = alone(signal, s, max(equity, 0))
        t["key"] = i
        used = sum(r["margin"] + r["extra"] for r in running)
        why = "slots full" if len(running) >= s["slots"] else "not enough capital" if used + t["margin"] + t["extra"] > equity else ""
        t["overlap"] = len(running)
        if why:
            would = alone(signal, s)
            t.update(status="skipped", note=why, pnl=0, roi=0, max_dd=0, would=would, **costs(dict(t, status="skipped"), s))
        else:
            running.append(t)
            peak_cap = max(peak_cap, used + t["margin"] + t["extra"])
        rows.append(t)
    settle(float("inf"))
    taken = [r for r in rows if r["status"] != "skipped"]
    stats = {"Gross profit": sum(r["pnl"] for r in taken), "Trading fees": sum(r["fee"] for r in taken), "Net profit": equity - s["capital"], "Return %": (equity / s["capital"] - 1) * 100, "Final capital": equity,
             "Total capital": s["capital"], "Peak capital deployed": peak_cap, "Max drawdown": -max_dd, "Worst trade drawdown": min([r["max_dd"] for r in taken], default=0),
             "Win rate %": 100 * sum(r["net"] > 0 for r in taken) / len(taken) if taken else 0,
             "Trades taken": len(taken), "Liquidated": sum(r["status"] == "liquidated" for r in taken), "Missed by limits": len(rows) - len(taken)}
    return stats, rows[::-1]
