"""Independent read-only rule screening. Never trades, alerts, or mutates radar data."""
import argparse
import concurrent.futures
import datetime as dt
import json
import math
import os
import re
from pathlib import Path

UTC = dt.timezone.utc
ROLES = ("ray", "chess", "noah", "zero", "jade", "luna", "theo", "lucky")
FILES = {
    "signals": "early_boost/mobile_signals.json",
    "watch": "watchlist.json",
    "collection": "toss_collection_status.json",
    "follow": "discovery_followup.json",
    "official": "gpt_monitor_events.json",
}
ROLE_INPUTS = {
    "ray": ("signals", "watch", "follow", "collection"),
    "chess": ("official",),
    "noah": ("official", "follow"),
    "zero": ("signals", "collection", "official"),
    "jade": ("signals", "watch", "collection"),
    "luna": ("signals", "collection"),
    "theo": ("official",),
    "lucky": tuple(FILES),
}
TICKER = re.compile(r"^[A-Z0-9.\-]{1,15}$")
RISK = re.compile(r"ATM|ELOC|PIPE|RESALE|WARRANT|CONVERT|DILUT|OFFERING|희석|재판매|워런트|전환|공모|공급", re.I)
EVENT = re.compile(r"MERGER|ACQUI|CONTRACT|EARNINGS|SPLIT|NASDAQ|OFFERING|병합|합병|계약|실적|상장|공모|승인", re.I)
SPLIT = re.compile(r"REVERSE.?SPLIT|역분할|주식병합|주식 병합", re.I)

def iso(t=None):
    return (t or dt.datetime.now(UTC)).isoformat().replace("+00:00", "Z")

def stamp(s):
    try:
        v = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return v.astimezone(UTC) if v.tzinfo else None
    except (TypeError, ValueError):
        return None

def num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)

def ticker(x):
    return isinstance(x, str) and bool(TICKER.fullmatch(x))
    
def collection(d):
    s = d.get("collection", {})
    n, total = s.get("success_unique"), s.get("watchlist_unique")
    if not (num(n) and num(total) and 0 <= n <= total and total > 0):
        return {"received": None, "target": None, "pct": None}
    return {"received": n, "target": total, "pct": round(n / total * 100, 1),
            "missing": total - n, "http_404": s.get("failure_reasons", {}).get("HTTP_404"),
            "stale_or_closed": s.get("failure_reasons", {}).get("STALE_OR_MARKET_CLOSED")}

def membership(d, cat):
    return {x for x in d.get("watch", {}).get("categories", {}).get(cat, []) if ticker(x)}

def raw(d, now):
    s = d.get("signals", {})
    snap = stamp(s.get("updated_utc"))
    if not snap or not -60 <= (now - snap).total_seconds() <= 600:
        return [], False
    seen = {}
    for x in s.get("events", []):
        if not isinstance(x, dict):
            continue
        t = stamp(x.get("detected_utc"))
        if (not t or not 0 <= (snap-t).total_seconds() <= 600
                or not ticker(x.get("ticker")) or x.get("category") not in ("nasdaq7", "china1")
                or not stamp(x.get("bar_time")) or not num(x.get("volume_ratio"))
                or not num(x.get("minute_change_pct"))):
            continue
        key = (x["category"], x["ticker"], x["bar_time"])
        if key not in seen or x["volume_ratio"] > seen[key]["volume_ratio"]:
            seen[key] = x
    return sorted(seen.values(), key=lambda v: v["volume_ratio"], reverse=True), True

def raw_sample(rows):
    return [{"ticker": x["ticker"], "radar": x["category"], "ratio": x["volume_ratio"],
             "minute_change_pct": x["minute_change_pct"], "detected_utc": x["detected_utc"],
             "evidence": "PROVISIONAL_RAW_ONLY"} for x in rows[:5]]

def official(d, now, days=2):
    unique = {}
    for x in d.get("official", {}).get("events", []):
        if not isinstance(x, dict) or not ticker(x.get("ticker")) or not x.get("id"):
            continue
        t = stamp(x.get("detected_utc"))
        if t and 0 <= (now-t).total_seconds() <= days*86400:
            unique[str(x["id"])] = x
    return list(unique.values())

def sec_ref(x):
    return isinstance(x.get("source_url"), str) and x["source_url"].startswith("https://www.sec.gov/") and x.get("verification") == "VERIFIED"

def recorded_sample(rows):
    return [{"ticker": x["ticker"], "detected_utc": x["detected_utc"],
             "prior_sec_record": sec_ref(x)} for x in rows[-5:]]

def active_queue(d, now):
    day = now.date().isoformat()
    return [k for k,v in d.get("follow",{}).get("queue",{}).items()
            if ticker(k) and isinstance(v, dict) and any(
                isinstance(v.get(f), str) and len(v[f]) == 10 and v[f] >= day
                for f in ("signal_until","event_until"))]

def analyze(role, d, now):
    cov = collection(d)
    events, fresh = raw(d, now)
    nas, china = membership(d, "nas"), membership(d, "china")
    recent = official(d, now)
    # Every role does only read-only preliminary work. No trade/alert decisions.
    if role == "ray":
        queue = [x for x in active_queue(d,now) if x not in nas|china]
        unseen = [x for x in events if x["ticker"] not in nas|china]
        return {"summary": f"미등록 원시신호 {len(unseen)}건 / 미등록 재감시 큐 {len(queue)}종",
                "metrics": {"unregistered_raw":len(unseen),"active_unregistered_queue":len(queue),
                            "http_404":cov.get("http_404"),"raw_fresh":fresh},
                "examples":raw_sample(unseen),"limits":"전시장·티커 변경·SEC 적격성 미검증, 자동등록 없음"}
    if role == "chess":
        a=[x for x in recent if RISK.search(str(x.get("category",""))+" "+str(x.get("summary","")))]
        return {"summary":f"최근 48시간 공급·희석 관련 기존 기록 {len(a)}건",
                "metrics":{"risk_records":len(a),"prior_verified_sec":sum(sec_ref(x) for x in a)},
                "examples":recorded_sample(a),"limits":"기존 공시 기록 분류만 수행; SEC 최신 원문·실제 매도 가능 공급량 독립 검증 필요"}
    if role == "noah":
        a=[x for x in recent if EVENT.search(str(x.get("category","")))]
        return {"summary":f"최근 48시간 기존 기업 이벤트 {len(a)}건 / 재감시 큐 {len(active_queue(d,now))}종",
                "metrics":{"event_records":len(a),"prior_verified_sec":sum(sec_ref(x) for x in a),"active_queue":len(active_queue(d,now))},
                "examples":recorded_sample(a),"limits":"공시 신규 발생 시각과 D+7/D+30 일정 독립 확인 필요; 기록 분석만"}
    if role == "zero":
        a=[x for x in events if x["minute_change_pct"]<0]
        return {"summary":f"10분 원시 하락 신호 {len(a)}건 / 수집률 {cov.get('pct')}%",
                "metrics":{"down_events":len(a),"coverage":cov,"raw_fresh":fresh},
                "examples":raw_sample(a),"limits":"연속봉·공급·손익비·최악 손실률 검증 전 매매 판단 없음"}
    if role == "jade":
        s=d.get("collection",{}); embedded=d.get("signals",{}).get("collection_status",{})
        coherent=bool(s.get("updated_utc") and s.get("updated_utc")==embedded.get("updated_utc") and
                      s.get("china_watchlist")==len(china) and isinstance(s.get("failures"),dict))
        got=sum(x not in s["failures"] for x in china) if coherent else None
        a=[x for x in events if x["category"]=="china1"]
        return {"summary":f"중국계 원시 신호 {len(a)}건 / 수집 {got if got is not None else '미확인'}/{len(china)}종",
                "metrics":{"raw_events":len(a),"coverage_received":got,"coverage_target":len(china),"raw_fresh":fresh},
                "examples":raw_sample(a),"limits":"중국계 분리; 전체 시세·공시 검증 미완, 겹치는 NASDAQ 신호 합산 금지"}
    if role == "luna":
        a=[x for x in events if x["minute_change_pct"]>0 and x["volume_ratio"]>=4]
        return {"summary":f"10분 원시신호 {len(events)}건 / 4배 이상 양봉 {len(a)}건 / 확정 매수타이밍 없음",
                "metrics":{"raw_events":len(events),"positive_4x":len(a),"confirmed":0,"raw_fresh":fresh},
                "examples":raw_sample(a),"limits":"원시신호 분류만; 5~15분 연속봉·저점·최신 독립가격·별도 위험 필수"}
    if role == "theo":
        a=[x for x in official(d,now,30) if SPLIT.search(str(x.get("category",""))+" "+str(x.get("summary","")))]
        return {"summary":f"30일 기존 병합 관련 기록 {len(a)}건 / 신규 검증 백테스트 0건",
                "metrics":{"reverse_split_related_records":len(a),"prior_verified_sec":sum(sec_ref(x) for x in a),"completed_backtests":0},
                "examples":recorded_sample(a),"limits":"D0·병합 조정 OHLCV·성공/실패 표본 미확인; 연구 후보 기록만 선별"}
    if role == "lucky":
        return {"summary":f"원본 수집 {cov.get('received')}/{cov.get('target')}종 / 원시 최신성 {'확인' if fresh else '미확인'}",
                "metrics":{"coverage":cov,"raw_fresh":fresh,"input_count":len(d),"raw_events":len(events)},
                "examples":[],"limits":"실행기 원본 점검; GPT 독립 분석 및 종합 브리핑은 기존 자동화 유지"}
    raise ValueError("unknown role")

def work(role, root, now, run, source_sha):
    start=iso()
    data, errors={},[]
    for key in ROLE_INPUTS[role]:
        try:
            doc=json.loads((Path(root)/FILES[key]).read_text(encoding="utf-8"))
            if not isinstance(doc,dict): raise ValueError("not an object")
            data[key]=doc
        except (ValueError,OSError):
            errors.append(key)
    sources={k: v.get("updated_utc") for k,v in data.items()}
    base={"role":role,"pid":os.getpid(),"run_id":run,"source_sha":source_sha,"started_at":start,
          "sources":sources,"missing_inputs":errors}
    try:
        if errors: raise ValueError("input missing or invalid")
        result=analyze(role,data,now)
        return {**base,**result,"execution_state":"completed","analysis_state":"partial",
                "completed_at":iso()}
    except Exception as e:
        return {**base,"execution_state":"error","analysis_state":"unknown",
                "summary":"입력 또는 처리 오류","limits":type(e).__name__,
                "metrics":{},"examples":[],"completed_at":iso()}

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--root",default=".")
    p.add_argument("--output",required=True)
    p.add_argument("--now")
    args=p.parse_args()
    now=stamp(args.now) if args.now else dt.datetime.now(UTC)
    if now is None: raise SystemExit("bad time")
    run=os.environ.get("GITHUB_RUN_ID","local-test")
    sha=os.environ.get("GITHUB_SHA","local-fixture")
    started=iso()
    with concurrent.futures.ProcessPoolExecutor(max_workers=8, max_tasks_per_child=1) as pool:
        tasks={pool.submit(work,role,args.root,now,run,sha):role for role in ROLES}
        workers={tasks[f]:f.result() for f in concurrent.futures.as_completed(tasks)}
    result={"schema":1,"origin":"github_event_rule_worker","run_id":run,"source_sha":sha,
            "started_at":started,"completed_at":iso(),"as_of":iso(now),
            "workers":workers,"verified_trade_signals":0,
            "mode":"read-only preliminary rules; independent processes; not AI or continuous live monitoring"}
    encoded=json.dumps(result,ensure_ascii=False,indent=2)
    Path(args.output).write_text(encoded+"\n",encoding="utf-8")
    for role in ROLES:
        w=workers[role]
        print(f"{role}: {w['execution_state']} / {w['analysis_state']} / {w['summary']}")
    print("Independent process IDs:",len({w["pid"] for w in workers.values()}))
if __name__=="__main__":
    main()
