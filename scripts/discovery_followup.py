"""Independent discovery follow-up lane. Public, delayed feeds; not an exchange-wide live scanner.
SEC index entries are filing metadata, not verified earnings/contract substance.
Keep each confirmed volume observation for the next seven actual Nasdaq sessions.
No changes to watchlists; registration remains subject to the existing verification gate.
"""
import csv, datetime as dt, hashlib, json, os, re, sys, urllib.request
from pathlib import Path
import pandas as pd
import pandas_market_calendars as mcal
import yfinance as yf

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "discovery_followup.json"
FORMS = {"8-K", "6-K", "10-Q", "10-K", "20-F", "40-F"}
SIGNALS = {"EARLY_PRE", "EARLY_PROVISIONAL", "LOW_VOLUME_REVIEW", "SHARP_DROP", "ALREADY_UP"}
UTC = dt.timezone.utc
NY = "America/New_York"
DAILY_BATCH = 180
EVENT_BATCH = 60
MINUTE_BATCH = 30

def fetch(url):
    ua = os.getenv("SEC_USER_AGENT") or "NASDAQ7-Radar 41898282+github-actions[bot]@users.noreply.github.com"
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept-Encoding": "identity"})
    with urllib.request.urlopen(req, timeout=15) as f:
        return f.read().decode("utf-8", errors="replace")

def load():
    if not OUT.exists():
        return {"queue": {}, "sec_cache": {}}
    return json.loads(OUT.read_text(encoding="utf-8"))

def save(state):
    state["updated_utc"] = dt.datetime.now(UTC).isoformat()
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    tmp.replace(OUT)

def calendar(now):
    today = pd.Timestamp(now).tz_convert(NY).date()
    cal = mcal.get_calendar("NASDAQ")
    sch = cal.schedule(start_date=today-dt.timedelta(days=50), end_date=today+dt.timedelta(days=35))
    days = [i.date().isoformat() for i in sch.index]
    closed = [i.date().isoformat() for i,v in sch.market_close.items() if v <= pd.Timestamp(now)]
    return days, closed, today.isoformat()

def expiry(days, signal_day):
    # Date of filing/observation may be non-session; count seven subsequent sessions.
    future = [d for d in days if d > signal_day]
    return future[6] if len(future) >= 7 else None

def merge(q, ticker, day, days, evidence, kind):
    until = expiry(days, day)
    if not until: return
    entry = q.setdefault(ticker, {"ticker":ticker, "event_day":None, "signal_day":None, "event_until":None, "signal_until":None})
    k = "event" if kind == "filing" else "signal"
    if not entry.get(k+"_day") or day >= entry[k+"_day"]:
        entry[k+"_day"] = day
        entry[k+"_until"] = until
        entry[k+"_evidence"] = evidence

def active(q, today):
    return {t:v for t,v in q.items() if max(v.get("event_until") or "",v.get("signal_until") or "") >= today}

def index_rows(raw):
    out=[]
    for line in raw.splitlines():
        fields=line.split("|")
        if len(fields)!=5: continue
        cik,_,form,day,path=fields
        if cik.isdigit() and form in FORMS and re.fullmatch(r"\d{4}-\d{2}-\d{2}",day):
            if path.startswith("edgar/data/"):
                out.append((int(cik),form,day,"https://www.sec.gov/Archives/"+path))
    if "CIK|Company Name|Form Type|Date Filed|Filename" not in raw:
        raise ValueError("invalid SEC daily index")
    return out

def rotate(symbols, slot, limit):
    ordered=sorted(set(symbols), key=lambda t:hashlib.sha256(t.encode()).hexdigest())
    if len(ordered)<=limit: return ordered
    n=(slot*limit)%len(ordered)
    return (ordered[n:]+ordered[:n])[:limit]

def daily_signal(series, closed, allowed):
    rows={pd.Timestamp(i).date().isoformat():float(v) for i,v in series.dropna().items() if float(v)>=0}
    for j in range(len(closed)-1,4,-1):
        day=closed[j]
        if day not in allowed: break
        dates=closed[j-5:j]
        if day not in rows or any(d not in rows for d in dates): continue
        base=sum(rows[d] for d in dates)/5
        if base>0 and rows[day]/base>=3:
            return day, {"source":"Yahoo daily completed sessions","volume":int(rows[day]),"prior_5_session_mean":round(base,2),"rvol":round(rows[day]/base,2),"verification":"PROVISIONAL"}
    return None

def collect():
    now=dt.datetime.now(UTC)
    days, closed, today = calendar(now)
    allowed=set(closed[-7:])
    earliest=closed[-14] if len(closed)>=14 else closed[0]
    universe={r["ticker"] for r in csv.DictReader((ROOT/"NASDAQ7_DISCOVERY_UNIVERSE.csv").open(encoding="utf-8-sig"))}
    state=load()
    q=active({t:v for t,v in state.get("queue",{}).items() if t in universe},today)
    cache={d:v for d,v in state.get("sec_cache",{}).items() if d>=earliest}
    errors={}
    covered=[]
    try:
        mapping=json.loads(fetch("https://www.sec.gov/files/company_tickers.json"))
        by_cik={}
        for v in mapping.values():
            ticker=str(v["ticker"]).upper()
            if ticker in universe: by_cik.setdefault(int(v["cik_str"]),[]).append(ticker)
        # SEC daily indexes can be absent until the day's indexing finishes. Keep explicit gaps.
        index_days=[d for d in days if earliest<=d<=today]
        for day in index_days:
            try:
                if day not in cache or day>=closed[-1]:
                    d=dt.date.fromisoformat(day)
                    url=f"https://www.sec.gov/Archives/edgar/daily-index/{d.year}/QTR{(d.month-1)//3+1}/master.{d:%Y%m%d}.idx"
                    cache[day]=index_rows(fetch(url))
                covered.append(day)
                for cik,form,filing_day,source in cache[day]:
                    if filing_day>=earliest:
                        for ticker in by_cik.get(cik,[]):
                            merge(q,ticker,filing_day,days,{"form":form,"url":source,"verification":"FILING_METADATA_ONLY"},"filing")
            except Exception as e: errors[day]=str(e)[:150]
    except Exception as e: errors["mapping"]=str(e)[:150]
    q=active(q,today)
    slot=int(now.timestamp()//1800)
    event_symbols=[t for t,v in q.items() if v.get("event_until","") and v["event_until"]>=today]
    batch=list(dict.fromkeys(rotate(event_symbols,slot,EVENT_BATCH)+rotate(universe,slot,DAILY_BATCH)))
    ok=set(); failures={}
    for j in range(0,len(batch),40):
        symbols=batch[j:j+40]
        try:
            data=yf.download(symbols,period="1mo",interval="1d",group_by="ticker",auto_adjust=False,progress=False,threads=8,timeout=10)
            for ticker in symbols:
                try:
                    frame=data[ticker] if isinstance(data.columns,pd.MultiIndex) else data
                    v=frame["Volume"].dropna()
                    dates={pd.Timestamp(i).date().isoformat() for i in v.index}
                    if not dates or closed[-1] not in dates: raise ValueError("latest completed daily bar missing")
                    ok.add(ticker)
                    signal=daily_signal(v,closed,allowed)
                    if signal: merge(q,ticker,signal[0],days,signal[1],"volume")
                except Exception as e: failures[ticker]=str(e)[:100]
        except Exception as e:
            for ticker in symbols: failures[ticker]=str(e)[:100]
    q=active(q,today)
    # Separate provisional volume signals from filing-only candidates, both with fair rotation.
    hot=[t for t,v in q.items() if (v.get("signal_until") or "")>=today]
    filing=[t for t in q if t not in hot]
    picked=list(dict.fromkeys(rotate(hot,slot,MINUTE_BATCH)))
    picked+=rotate(filing,slot,max(0,MINUTE_BATCH-len(picked))) if len(picked)<MINUTE_BATCH else []
    state.update(queue=q,sec_cache=cache,minute_candidates=picked,coverage={
        "universe_size":len(universe),"daily_attempted":len(batch),"daily_success":len(ok),
        "daily_failed":failures,"sec_index_days_ok":covered,"sec_errors":errors,
        "active_queue":len(q),"signal_queue":len(hot),"minute_selected":len(picked),
        "scope":"ROTATING_DAILY_PLUS_EVENT_QUEUE_NOT_MARKET_WIDE_LIVE",
        "registration":"PROVISIONAL_REVIEW; existing verified registration gate remains required"})
    save(state)

def capture():
    now=dt.datetime.now(UTC)
    days,_,today=calendar(now)
    state=load()
    q=active(state.get("queue",{}),today)
    with (ROOT/"NASDAQ7_EARLY_RESULT.csv").open(encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            if row.get("signal") not in SIGNALS or row.get("data_status")!="FREE_DELAY_POSSIBLE": continue
            try:
                age=float(row["age_min"])
                if not -2<=age<=10: continue
                day=pd.Timestamp(row["bar_time_utc"]).tz_convert(NY).date().isoformat()
                nums=[float(row[k]) for k in ("rvol5","rvol10","rvol15") if row.get(k)]
                nums=[x for x in nums if pd.notna(x)]
                if day!=today or not nums or max(nums)<3: continue
                merge(q,row["ticker"],day,days,{"source":"Yahoo minute","session":row.get("session"),"bar_time":row["bar_time_utc"],"rvol":max(nums),"signal":row["signal"],"verification":"PROVISIONAL"},"volume")
            except (ValueError,KeyError,TypeError): continue
    state["queue"]=active(q,today)
    save(state)

if __name__=="__main__":
    if len(sys.argv)!=2 or sys.argv[1] not in {"collect","capture"}: raise SystemExit("collect or capture required")
    (collect if sys.argv[1]=="collect" else capture)()
