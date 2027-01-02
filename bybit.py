import hashlib, hmac, threading, time, requests, db
BASE = "https://api-demo.bybit.com"
http = requests.Session()

gate = threading.Lock()

def get(acc, path, tries=0, **params):
    qs = "&".join(f"{k}={v}" for k, v in params.items() if v not in (None, ""))
    ts = str(int(time.time() * 1000))
    sign = hmac.new(acc["secret"].encode(), (ts + acc["key"] + "5000" + qs).encode(), hashlib.sha256).hexdigest()
    head = {"X-BAPI-API-KEY": acc["key"], "X-BAPI-TIMESTAMP": ts, "X-BAPI-RECV-WINDOW": "5000", "X-BAPI-SIGN": sign}
    with gate:
        time.sleep(0.12)
    start, ok, msg = time.time(), 0, ""
    try:
        res = http.get(f"{BASE}{path}?{qs}", headers=head, timeout=10)
        data = res.json() if res.status_code != 403 else {"retCode": 10006, "retMsg": "Too many visits"}
        ok, msg = int(data.get("retCode") == 0), data.get("retMsg", "")
        if data.get("retCode") == 10006 and tries < 4:
            time.sleep(2 ** tries)
            return get(acc, path, tries + 1, **params)
        if not ok:
            raise RuntimeError(msg)
        return data["result"]
    except Exception as e:
        msg = str(e)[:200]
        raise
    finally:
        log(acc["name"], path, (time.time() - start) * 1000, ok, msg)

def log(account, call, ms, ok, detail):
    db.q("insert into telemetry(at,account,call,ms,ok,detail) values(?,?,?,?,?,?)",
         (int(time.time() * 1000), account, call, ms, ok, detail))

def pages(acc, path, **p):
    cursor = ""
    while True:
        r = get(acc, path, cursor=cursor, **p)
        yield from r["list"]
        cursor = r.get("nextPageCursor")
        if not cursor:
            return
