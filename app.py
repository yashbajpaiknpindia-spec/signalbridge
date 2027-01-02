import csv, io, time, base64
from flask import Flask, request, render_template as page, redirect, Response, abort, g
import db, engine, sim, insights, store

app = Flask(__name__)
db.init()
engine.start()

@app.before_request
def guard():
    origin = request.headers.get("Origin")
    if request.method == "POST" and origin and origin.split("//")[-1] != request.host:
        abort(403)

@app.errorhandler(Exception)
def failed(e):
    if hasattr(e, "code"):
        return e
    app.logger.exception("request failed")
    return page("error.html", message=f"{type(e).__name__}: {e}"), 500

@app.template_filter()
def price(v):
    if "rate" not in g:
        g.rate = db.settings()["usdt_inr"]
    return format(v * g.rate, ",.8g") if v else "–"

@app.template_filter()
def when(ms):
    return time.strftime("%d %b %H:%M:%S UTC", time.gmtime(ms / 1000)) if ms else "–"

@app.template_filter()
def lag(ms):
    s = ms / 1000
    return f"{s:.1f}s" if s < 60 else f"{int(s//60)}m {int(s%60)}s" if s < 3600 else f"{int(s//3600)}h {int(s%3600//60)}m"

@app.template_filter()
def hold(t):
    s = int(((t["closed"] or engine.now()) - t["opened"]) / 1000)
    return f"{s//86400}d {s%86400//3600}h {s%3600//60}m"

def original(t):
    """The demo's own return at your leverage, and how much of it you captured."""
    theirs = t.get("demo_avg") or t.get("src_avg")
    price = t.get("exit") or t.get("mark")
    t["orig"] = t["captured"] = None
    if theirs and price and t["status"] != "skipped":
        t["orig"] = insights.move(t["side"], theirs, price) * t["leverage"]
        if t["orig"] > 0:
            t["captured"] = t["roi"] / t["orig"] * 100
    t.update(sim.liquidation(t, db.settings()["mm_pct"]))
    return t

def trades(where, limit=60):
    s = db.settings()
    return [original(dict(r, **sim.costs(r, s))) for r in db.q(f"select t.*, a.name account from trades t left join accounts a on a.id=t.account_id where {where} order by opened desc, t.id desc" + (f" limit {limit}" if limit else ""))]

def check(s):
    if s["mode"] not in ("isolated", "cross") or not all((0 <= float(s[k]) if k.startswith("add_") or k.endswith("_pct") or k == "copy_avg" else 0 < float(s[k])) and float(s[k]) < 1e12 for k in db.DEFAULTS if k != "mode"):
        raise ValueError("budget values must be above zero")

def entry_check():
    """Open and recent trades whose entry is not the demo's, each with the reason."""
    s, since = db.settings(), engine.now() - 86400000
    rows = db.q("select t.*, a.name account from trades t left join accounts a on a.id=t.account_id where closed is null or closed>? order by opened desc", (since,))
    off, opened, matched = [], 0, 0
    for t in rows:
        theirs = (t["src_avg"] if t["closed"] is None else None) or t["demo_avg"] or t["src_avg"]
        diff = (t["entry"] / theirs - 1) * 100 if theirs else 0
        same = t["status"] != "skipped" and abs(diff) <= 0.01
        if t["closed"] is None:
            opened, matched = opened + 1, matched + same
        if same and not (t["note"] or "").startswith("average"):
            continue
        reason = t["note"] or ("demo averaged but copying the average is switched off" if not s["copy_avg"] else
                               "closed before this update or before the average could be copied" if t["closed"] else "being synced now")
        off.append(dict(t, theirs=theirs, mine=None if t["status"] == "skipped" else t["entry"], diff=None if t["status"] == "skipped" else diff,
                        reason=("signal not taken: " if t["status"] == "skipped" else "") + reason, state="open" if t["closed"] is None else "closed"))
    errors = db.q("select account, detail, at from telemetry where call='sync' and ok=0 and at>? order by id desc limit 3", (engine.now() - 120000,))
    return dict(off=off, opened=opened, matched=matched, errors=errors)

@app.get("/")
def live():
    return page("trades.html", title="Ongoing trades", rows=trades("closed is null", 200), ongoing=True, refresh=3, capital=db.settings()["capital"], check=entry_check())

def used(rows):
    """Settings the figures are based on, and the most capital in use at once."""
    taken = [r for r in rows if r["status"] != "skipped"]
    most, peak = insights.peaks(taken)
    return dict(peak=peak, most=most, largest=max((r["margin"] + (r["extra"] or 0) for r in taken), default=0))

@app.get("/closed")
def closed():
    auto, error, pending, unmatched = request.args.get("auto") == "1", "", 0, 0
    try:
        pending, unmatched = engine.recalculate(not auto)
    except Exception as e:
        app.logger.exception("recalculation failed")
        error = f"Could not recalculate, showing stored values: {e}"
    s = db.settings()
    everything = trades(engine.CLOSED, 0)
    done = [r for r in everything if r["status"] != "skipped"]
    missed = [r for r in everything if r["status"] == "skipped"]
    a = insights.summary(done)
    a.update(gross=sum(r["pnl"] for r in done), charges=sum(r["fee"] for r in done), roi=sum(r["roi"] for r in done) / len(done) if done else 0,
             best=max((r["net"] for r in done), default=0), worst=min((r["net"] for r in done), default=0),
             dd=min((r["max_dd"] for r in done), default=0), **used(done))
    legs = store.legs()
    signals = [sim.item(r, legs) for r in sorted(everything, key=lambda r: r["opened"]) if r["exit"]]
    safety = insights.safety(done, signals, s)
    averaged = []
    for r in done:
        if r["averages"] and r["demo_ratio"]:
            base = r["base"] or s["per_trade"]
            averaged.append(dict(r, first_margin=base, used_average=r["margin"] > base * 1.001))
    return page("trades.html", title="Closed trades", a=a, s=s, averaged=averaged, safety=safety, missed_total=len(missed), pending=pending, job=store.job,
                unmatched=unmatched, error=error, rows=done[:60], all_rows=done[:200], missed=missed[:60],
                refresh=0 if pending or store.job["running"] else 30)

def to_csv(rows):
    out = io.StringIO()
    if rows:
        w = csv.writer(out)
        if "entry" in rows[0]:
            rate = db.settings()["usdt_inr"]
            rows = [{k: v * rate if v and k in ("entry", "exit", "mark", "worst", "src_entry", "src_avg", "demo_avg", "first") else v for k, v in r.items() if k not in ("acc", "legs", "out", "outq", "size", "would", "key", "holding")} for r in rows]
        w.writerow(["no"] + [k for k in rows[0] if k not in ("id", "account_id")])
        for n, r in enumerate(rows, 1):
            w.writerow([n] + [when(v) if v and k in ("opened", "closed", "src_opened", "at") else v
                              for k, v in r.items() if k not in ("id", "account_id")])
    return out.getvalue()

@app.get("/export/<kind>.csv")
def export(kind):
    where = {"all": "1=1", "closed": "status in ('closed','liquidated')", "ongoing": "closed is null"}
    if kind == "telemetry":
        rows = db.q("select * from telemetry order by id")
    elif kind in where:
        if kind != "ongoing":
            engine.recalculate()
        rows = trades(where[kind], 0)[::-1]
    else:
        abort(404)
    return Response(to_csv(rows), mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename={kind}.csv"})

def stored_until(accounts):
    times = [c[1] for c in map(store.coverage, accounts) if c]
    return min(times) if times else None

@app.route("/sim", methods=["GET", "POST"])
def simulate():
    accounts, s, out, error, note = db.q("select * from accounts"), db.settings(), None, "", ""
    rep, pending, auto = None, 0, request.form.get("auto") == "1"
    if request.method == "POST":
        try:
            f = request.form
            s.update({k: (f[k] if k == "mode" else float(f[k])) for k in db.DEFAULTS if k in f})
            check(s)
            if f.get("act") == "save":
                for k in db.DEFAULTS:
                    db.q("update settings set v=? where k=?", (str(s[k]), k))
                note = "Saved. Live paper trading now uses these values."
            else:
                chosen = [a for a in accounts if str(a["id"]) in f.getlist("account")]
                if not chosen:
                    raise ValueError("tick at least one demo account")
                signals, pending = sim.run(chosen, max(1, min(int(f["days"]), 90)), s, f.get("act") == "download" and not auto, not auto)
                if signals:
                    out = sim.book(signals, s)
                    rep = insights.from_book(out[1], signals, s)
                last.update(s=dict(s), days=int(f["days"]), ids=f.getlist("account"), until=engine.now())
        except Exception as e:
            error = f"Simulation failed: {e}"
    days = request.form.get("days", 30)
    chosen_ids = request.form.getlist("account")
    data = base64.b64encode(to_csv(out[1][::-1]).encode()).decode() if out else ""
    return page("sim.html", accounts=accounts, s=s, out=out, error=error, data=data, pending=pending, job=store.job, auto=auto, note=note, days=days, chosen_ids=chosen_ids, until=stored_until(accounts), rep=rep)

last = {}  # inputs of the latest simulation, so both pages show the same run

@app.get("/analysis")
def analysis():
    accounts, error, args = db.q("select * from accounts"), "", request.args
    s = db.settings()
    s.update(last.get("s", {}))
    try:
        s.update({k: (v if k == "mode" else float(v)) for k, v in args.items() if k in db.DEFAULTS})
        check(s)
        days = max(1, min(int(args.get("days") or last.get("days", 30)), 90))
    except ValueError:
        s, days, error = db.settings(), 30, "Those values are not valid, so your saved settings are shown."
    ids = args.getlist("account") or last.get("ids") or [str(a["id"]) for a in accounts]
    chosen = [a for a in accounts if str(a["id"]) in ids]
    auto = args.get("auto") == "1"
    until = None if args else last.get("until")
    out, rep, pending = None, None, 0
    if chosen:
        signals, pending = sim.run(chosen, days, s, False, not auto, until)
        if signals:
            out = sim.book(signals, s)
            rep = insights.from_book(out[1], signals, s)
    return page("analysis.html", accounts=accounts, ids=ids, s=s, days=days, out=out, rep=rep, error=error,
                pending=pending, job=store.job, until=until)

@app.route("/compare", methods=["GET", "POST"])
def compare():
    accounts, s, out, error, days = db.q("select * from accounts"), db.settings(), None, "", 7
    pending, auto = 0, request.form.get("auto") == "1"
    if request.method == "POST":
        try:
            days = max(1, min(int(request.form["days"]), 90))
            chosen = [a for a in accounts if str(a["id"]) in request.form.getlist("account")]
            if not chosen:
                raise ValueError("tick at least one demo account")
            past, pending = sim.run(chosen, days, s, request.form.get("act") == "download" and not auto, not auto)
            if not pending:
                engine.recalculate(not auto)
            out = insights.demo_compare(past, trades("1=1", 0), s)
        except Exception as e:
            error = f"Comparison failed: {e}"
    recorded = trades("1=1", 0)
    return page("compare.html", mine=used(recorded), accounts=accounts, out=out, error=error, days=days, s=s, pending=pending, job=store.job, auto=auto, until=stored_until(accounts))

@app.post("/apply")
def apply():
    """Save one suggested change to the settings."""
    change = {k: v for k, v in request.form.items() if k in ("add_amount", "add_step", "add_times", "leverage")}
    try:
        check({**db.settings(), **change})
    except ValueError:
        abort(400)
    for k, v in change.items():
        db.q("update settings set v=? where k=?", (v, k))
    last.clear()
    return redirect("/closed")

@app.get("/job")
def job():
    return store.job

@app.get("/performance")
def performance():
    engine.recalculate()
    rows = db.q("""select a.name, count(t.id) n, sum(t.pnl) pnl, sum(case when t.pnl>0 then 1 else 0 end) wins, sum(t.roi)/count(t.id) roi,
      min(t.max_dd) dd, (select count(*) from trades o where o.account_id=a.id and o.status='open') opened_now, (select count(*) from trades m where m.account_id=a.id and m.status='skipped') missed, avg(t.closed-t.opened)/60000 mins from accounts a
      left join trades t on t.account_id=a.id and t.status in ('closed','liquidated') group by a.id""")
    done = trades("status in ('closed','liquidated')", 0)
    rows = [dict(r, net=sum(t["net"] for t in done if t["account"] == r["name"])) for r in rows]
    return page("performance.html", rows=rows, trades=trades("status in ('closed','liquidated')"), refresh=10)

@app.get("/telemetry")
def telemetry():
    stats = db.q("select account, count(*) n, avg(ms) ms, max(ms) worst, 100.0*sum(ok)/count(*) ok, max(at) as last from telemetry where call like '/v5%' group by account")
    return page("telemetry.html", stats=stats, rows=db.q("select * from telemetry order by id desc limit 100"), refresh=5)

@app.route("/settings", methods=["GET", "POST"])
def settings():
    if request.method == "POST":
        f = request.form
        act = f["act"]
        if act == "save":
            try:
                check({**db.settings(), **f.to_dict()})
            except ValueError:
                abort(400)
            for k in db.DEFAULTS:
                db.q("update settings set v=? where k=?", (f.get(k, str(db.settings()[k])), k))
        elif act == "add":
            db.q("insert into accounts(name,key,secret,since) values(?,?,?,?)", (f["name"], f["key"].strip(), f["secret"].strip(), engine.now()))
        elif act == "remove":
            db.q("delete from trades where account_id=?", (f["id"],))
            store.forget(f["id"])
            db.q("delete from accounts where id=?", (f["id"],))
        elif act == "reset" and f["confirm"] == "DELETE":
            what = f["what"]
            if what in ("trades", "all"):
                db.q("delete from trades")
            if what in ("telemetry", "all"):
                db.q("delete from telemetry")
        return redirect("/settings")
    return page("settings.html", s=db.settings(), accounts=db.q("select id,name from accounts"))
