"""Missed signals, capital and slot usage, weaknesses, liquidation reasons and demo comparison."""
import time, sim

DAY = 86400000
CLEAN_MS, CLEAN_GAP = 10000, 0.2  # "got in cleanly": copied within 10 s and at most 0.2% worse

def move(side, entry, price):
    return (price - entry) / entry * (100 if side == "Buy" else -100)

def held(t):
    return (t["closed"] or int(time.time() * 1000)) - t["opened"]

def against(t):
    """Largest move against the entry, in percent."""
    d = 1 if t["side"] == "Buy" else -1
    return max(0, d * (t["entry"] - (t["worst"] or t["entry"])) / t["entry"] * 100)

def money(t):
    return t["margin"] + (t["extra"] or 0)

def full_size(t, s):
    """The trade at the size averaging needs, even if capital did not allow it at the time."""
    if not s["copy_avg"] or not t.get("demo_ratio"):
        return t
    return dict(t, margin=max(t["margin"], (t.get("base") or s["per_trade"]) * t["demo_ratio"]))

def summary(rows):
    n = len(rows)
    wins = sum(r["net"] > 0 for r in rows)
    return dict(n=n, wins=wins, losses=sum(r["net"] < 0 for r in rows), rate=100 * wins / n if n else 0,
                net=sum(r["net"] for r in rows), avg=sum(r["net"] for r in rows) / n if n else 0,
                hold=sum(held(r) for r in rows) / n if n else 0, liq=sum(r["status"] == "liquidated" for r in rows),
                move=max((against(r) for r in rows), default=0))

def peaks(rows):
    """Most positions and most money open at the same moment."""
    events = sorted([(r["opened"], 1, money(r)) for r in rows] + [(r["opened"] + held(r), -1, -money(r)) for r in rows], key=lambda e: (e[0], e[1]))
    n = used = top = most = 0
    for _, step, m in events:
        n, used = n + step, used + m
        top, most = max(top, used), max(most, n)
    return most, top

def full_time(rows, slots):
    events = sorted([(r["opened"], 1) for r in rows] + [(r["opened"] + held(r), -1) for r in rows])
    n, since, total = 0, None, 0
    for at, step in events:
        n += step
        if n >= slots and since is None:
            since = at
        elif n < slots and since is not None:
            total, since = total + at - since, None
    return total

def bucket(ms):
    h = ms / 3600000
    return "1. under 1 hour" if h < 1 else "2. 1 to 6 hours" if h < 6 else "3. 6 to 24 hours" if h < 24 else "4. 1 to 3 days" if h < 72 else "5. over 3 days"

def groups(rows, key):
    out = {}
    for r in rows:
        out.setdefault(key(r), []).append(r)
    return [dict(summary(v), name=k) for k, v in out.items()]

def why_liquidated(t, signal, s):
    size = t["margin"] * t["leverage"]
    cover = money(t) / size * 100
    lines = [f"Price moved {against(t):.2f}% against your entry. ₹{money(t):,.0f} of margin at {t['leverage']:g}x {t['mode']} covers only {cover:.2f}%."
             if t["mode"] == "isolated" else f"Price moved {against(t):.2f}% against your entry on a ₹{size:,.0f} position; the loss used up the whole ₹{s['capital']:,.0f} capital."]
    base = t.get("base") or s["per_trade"]
    if t["margin"] > base * 1.01:
        lines.append(f"Demo averaging was copied: margin grew {t['margin'] / base:.1f}x to ₹{t['margin']:,.0f}, but each top-up stayed ₹{s['add_amount'] or s['per_trade']:,.0f}.")
    if t["mode"] == "isolated":
        adds, limit = t["adds"] or 0, int(s["add_times"])
        if not adds and (s["add_step"] <= 0 or not limit):
            lines.append("Margin top-ups are switched off.")
        elif not adds and s["add_step"] > cover:
            lines.append(f"Your first top-up waits for a {s['add_step']:g}% move, but liquidation came at {cover:.2f}%, so it never ran.")
        elif adds >= limit:
            lines.append(f"All {limit} top-ups were used.")
        else:
            lines.append(f"Only {adds} of {limit} top-ups ran before the liquidation price was hit.")
    if signal:
        other = sim.alone(signal, dict(s, copy_avg=0))
        if t["margin"] > base * 1.01:
            lines.append(f"Without copying the average: {other['status']}, net ₹{other['net']:,.2f}.")
        safer = next((x for x in (10, 7, 5, 4, 3, 2, 1) if x < s["leverage"] and sim.alone(signal, dict(s, leverage=x))["status"] != "liquidated"), None)
        if safer:
            o = sim.alone(signal, dict(s, leverage=safer))
            lines.append(f"At {safer}x on current settings it survives: net ₹{o['net']:,.2f}.")
    return lines

def setup_warnings(s):
    out = []
    if s["mode"] == "isolated" and s["add_step"] > 0 and s["add_times"]:
        cover = 100 / s["leverage"]
        if s["add_step"] > cover:
            out.append(f"Your top-ups never run: at {s['leverage']:g}x you are liquidated after a {cover:.2f}% move, before the {s['add_step']:g}% trigger.")
        elif s["add_step"] > cover - 1:
            out.append(f"Top-ups trigger at {s['add_step']:g}% but liquidation at {s['leverage']:g}x is about {cover:.2f}%. A real exchange liquidates slightly earlier (maintenance margin), so set the trigger to {max(cover - 2, cover / 2):.1f}% or lower.")
    if s["copy_avg"]:
        out.append("Demo averaging is being copied, so one signal can use several times your per-trade capital.")
    return out

def findings(taken, missed, by_symbol, usage, s):
    out = setup_warnings(s)
    if not taken:
        return out
    total = summary(taken)
    wins, losses = [r for r in taken if r["net"] > 0], [r for r in taken if r["net"] < 0]
    if wins and losses:
        w, l = summary(wins), summary(losses)
        if -l["avg"] > w["avg"]:
            out.append(f"An average loss (₹{-l['avg']:,.2f}) is {-l['avg'] / w['avg']:.1f}x an average win (₹{w['avg']:,.2f}). You need more than {100 * -l['avg'] / (w['avg'] - l['avg']):.0f}% wins to break even and have {total['rate']:.0f}%.")
        if l["hold"] > w["hold"] * 1.5:
            out.append(f"Losers are held {l['hold'] / max(w['hold'], 1):.1f}x longer than winners.")
    bad = sorted((g for g in by_symbol if g["n"] >= 2 and g["net"] < 0), key=lambda g: g["net"])[:3]
    if bad:
        out.append("Repeat losers: " + ", ".join(f"{g['name']} (₹{g['net']:,.2f} over {g['n']} trades)" for g in bad) + ".")
    for g in groups(taken, lambda r: "Longs" if r["side"] == "Buy" else "Shorts"):
        if g["n"] >= 3 and g["net"] < 0:
            out.append(f"{g['name']} lose money: ₹{g['net']:,.2f} over {g['n']} trades, {g['rate']:.0f}% wins.")
    if missed:
        net = sum(r["net"] for r in missed)
        out.append(f"{len(missed)} signals were missed. Each taken on its own would total ₹{net:,.2f} net" + (", so the limits cost you money." if net > 0 else ", so the limits saved you money."))
    if usage["peak"] < usage["capital"] * 0.5:
        out.append(f"At most ₹{usage['peak']:,.0f} of ₹{usage['capital']:,.0f} was ever in use ({100 * usage['peak'] / usage['capital']:.0f}%).")
    if len(taken) < 30:
        out.append(f"Only {len(taken)} closed trades so far: treat every pattern here as a hint, not proof.")
    return out

def combined_drawdown(rows):
    """Upper bound: every trade open at the same moment sitting at its own worst at once."""
    events = sorted([(r["opened"], 1, i) for i, r in enumerate(rows)] + [(r["opened"] + held(r), -1, i) for i, r in enumerate(rows)], key=lambda e: (e[0], e[1]))
    active, total, best, names = set(), 0, 0, []
    for _, step, i in events:
        loss = -(rows[i]["max_dd"] or 0)
        if step > 0:
            active.add(i)
            total += loss
            if total > best:
                best, names = total, [rows[j]["symbol"] for j in active]
        else:
            active.discard(i)
            total -= loss
    return dict(loss=best, names=names)

def safety(taken, signals, s):
    """How near isolated trades came to liquidation, and what other settings would have done."""
    near = []
    for t in taken:
        x = sim.liquidation(t, s["mm_pct"])
        if x["room"] is not None:
            near.append(dict(t, against=against(t), **x))
    near.sort(key=lambda t: t["room"])
    worst = min(taken, key=lambda t: t["max_dd"] or 0, default=None)
    options = []
    if signals and s["mode"] == "isolated":
        tries = [("Your settings now", {})]
        tries += [(f"Add ₹{a:,.0f} margin every 10% against, up to 3 times", dict(add_amount=a, add_step=10, add_times=3))
                  for a in (round(s["per_trade"] * .25), round(s["per_trade"] * .5))]
        if s["leverage"] > 1:
            lower = max(1, int(s["leverage"] / 2))
            tries.append((f"Leverage {lower}x", dict(leverage=lower)))
        for name, change in tries:
            new = dict(s, **change)
            stats, rows = sim.book(signals, new)
            rooms = [sim.liquidation(r, new["mm_pct"])["room"] for r in rows if r["status"] != "skipped"]
            options.append(dict(name=name, change=change, net=stats["Net profit"], liq=stats["Liquidated"], peak=stats["Peak capital deployed"],
                                room=min(rooms, default=None)))
    pick = None
    if options:
        now = options[0]
        fair = [o for o in options if o["liq"] <= now["liq"] and o["net"] >= now["net"] * .9 and o["peak"] <= s["capital"] and o["room"] is not None]
        pick = max(fair, key=lambda o: o["room"], default=now)
        if now["room"] is not None and pick["room"] <= now["room"] + 1:
            pick = now
    return dict(near=near[:10], worst=worst, together=combined_drawdown(taken), options=options, pick=pick)

def report(taken, missed, signals, s, open_rows=()):
    """taken: trades that got a slot. missed: skipped ones carrying their would-be result.
    signals: every closed signal, used to test other settings."""
    every = list(taken) + list(open_rows)
    misses = []
    blockers = {}
    queue, active, i = sorted(every, key=lambda t: t["opened"]), [], 0
    for m in sorted(missed, key=lambda r: r["opened"]):
        while i < len(queue) and queue[i]["opened"] <= m["opened"]:
            active.append((queue[i]["opened"] + held(queue[i]), queue[i]))
            i += 1
        active = [x for x in active if x[0] > m["opened"]]
        holding = [t for _, t in active]
        w = dict(m["would"], note=m.get("note") or "", holding=holding)
        misses.append(w)
        for t in holding:
            b = blockers.setdefault(id(t), dict(symbol=t["symbol"], opened=t["opened"], hold=held(t), own=t.get("net"), count=0, missed=0))
            b["count"] += 1
            b["missed"] += w["net"]
    misses.reverse()
    most, deployed = peaks(every)
    everything = [full_size(t, s) for t in every] + misses
    need_slots, need_money = peaks(everything)
    usage = dict(capital=s["capital"], slots=int(s["slots"]), peak=deployed, peak_slots=most, need=need_money, need_slots=need_slots,
                 full=full_time(every, s["slots"]))
    compare, what_if = [], []
    if signals:
        for label, copy in (("One entry only (no averaging)", 0), ("Copy demo averaging", 1)):
            stats, _ = sim.book(signals, dict(s, copy_avg=copy))
            compare.append(dict(stats, name=label, on=bool(s["copy_avg"]) == bool(copy)))
        now = int(s["slots"])
        for n in sorted({max(1, now - 2), now, now + 2, now + 5, max(need_slots, 1)}):
            stats, _ = sim.book(signals, dict(s, slots=n))
            what_if.append(dict(stats, name=n, on=n == now))
    by_key = {(t.get("account_id"), t["symbol"], t["side"], t["opened"]): t for t in signals}
    liquidations = [dict(t, lines=why_liquidated(t, by_key.get((t.get("account_id"), t["symbol"], t["side"], t["opened"])), s))
                    for t in sorted(every, key=lambda r: r["opened"], reverse=True) if t["status"] == "liquidated"]
    by_symbol = sorted(groups(taken, lambda r: r["symbol"]), key=lambda g: g["net"])
    return dict(
        safety=safety(taken, signals, s), misses=misses, miss=summary(misses), usage=usage, compare=compare, what_if=what_if, liquidations=liquidations,
        blockers=sorted(blockers.values(), key=lambda b: (-b["count"], -b["hold"]))[:10],
        longest=[dict(t, hold=held(t), move=against(t)) for t in sorted(every, key=held, reverse=True)[:10]],
        by_symbol=by_symbol,
        by_side=groups(taken, lambda r: "Long" if r["side"] == "Buy" else "Short"),
        by_hold=sorted(groups(taken, lambda r: bucket(held(r))), key=lambda g: g["name"]),
        by_avg=sorted(groups(taken, lambda r: f"Demo averaged {r['averages'] or 0} times"), key=lambda g: g["name"]),
        findings=findings(taken, misses, by_symbol, usage, s))

def from_book(rows, signals, s):
    """Report for the rows that sim.book returned."""
    return report([r for r in rows if r["status"] != "skipped"], [r for r in rows if r["status"] == "skipped"], signals, s)

def demo_compare(past, recorded, s):
    """Every closed demo position next to what your system did with it."""
    mine = {(r["account_id"], r["symbol"], r["side"], r["src_opened"]): r for r in recorded}
    rows = []
    for t in sorted(past, key=lambda t: t["opened"], reverse=True):
        d = 1 if t["side"] == "Buy" else -1
        qty = sum(q for q, v in t["legs"].values())
        notional = qty * t["demo_avg"]
        gross = d * (t["exit"] - t["demo_avg"]) * qty
        demo_net = (gross - t["fee"]) * s["usdt_inr"]
        r = mine.get((t["account_id"], t["symbol"], t["side"], t["opened"]))
        got, net, ret, delay, gap = "Not recorded", None, None, None, None
        if r and r["status"] == "skipped":
            got = "Missed"
        elif r:
            if r["gap"] is None:
                got = "Imported after close"
            else:
                delay, gap = r["opened"] - r["src_opened"], r["gap"]
                got = "Clean" if delay <= CLEAN_MS and gap <= CLEAN_GAP else "Late or slipped"
            if r["status"] == "open":
                got += ", still open"
            else:
                net, ret = r["net"], r["net"] / (r["margin"] * r["leverage"]) * 100
        would = sim.alone(t, s)
        rows.append(dict(symbol=t["symbol"], side=t["side"], account=t["account"], opened=t["opened"], closed=t["closed"],
                         averages=t["averages"], demo_net=demo_net, demo_ret=demo_net / (notional * s["usdt_inr"]) * 100,
                         margin=r["margin"] if r and r["status"] != "skipped" else would["margin"],
                         leverage=r["leverage"] if r and r["status"] != "skipped" else would["leverage"],
                         need=would["margin"] + would["extra"], demo_move=move(t["side"], t["demo_avg"], t["exit"]),
                         got=got, net=net, ret=ret, delay=delay, gap=gap, would=would["net"], would_status=would["status"],
                         would_ret=would["net"] / (would["margin"] * would["leverage"]) * 100))
    def line(name, items, value, ret):
        n = len(items)
        wins = sum(r[value] > 0 for r in items)
        return dict(name=name, n=n, wins=wins, losses=sum(r[value] < 0 for r in items), rate=100 * wins / n if n else 0,
                    net=sum(r[value] for r in items), ret=sum(r[ret] for r in items) / n if n else 0,
                    hold=sum(r["closed"] - r["opened"] for r in items) / n if n else 0)
    table = [line("Demo: every closed trade", rows, "demo_net", "demo_ret")]
    for got, label in (("Clean", "got in cleanly"), ("Late or slipped", "late or slipped"), ("Imported after close", "imported after close")):
        group = [r for r in rows if r["got"] == got]
        table += [line(f"Demo: trades you {label}", group, "demo_net", "demo_ret"), line(f"Yours: {label}", group, "net", "ret")]
    for got, label in (("Missed", "you missed"), ("Not recorded", "never recorded")):
        group = [r for r in rows if r["got"] == got]
        table += [line(f"Demo: trades {label}", group, "demo_net", "demo_ret"), line(f"Yours if taken: {label}", group, "would", "would_ret")]
    both = [r for r in rows if r["net"] is not None]
    agree = {"Both won": sum(r["demo_net"] > 0 and r["net"] > 0 for r in both),
             "Both lost": sum(r["demo_net"] <= 0 and r["net"] <= 0 for r in both),
             "Demo won, you lost": sum(r["demo_net"] > 0 and r["net"] <= 0 for r in both),
             "You won, demo lost": sum(r["demo_net"] <= 0 and r["net"] > 0 for r in both)}
    slots, need = peaks([dict(opened=r["opened"], closed=r["closed"], margin=r["need"], extra=0) for r in rows])
    return dict(rows=rows, table=[t for t in table if t["n"]], agree=agree, need=need, need_slots=slots,
                most_margin=max((r["need"] for r in rows), default=0))
