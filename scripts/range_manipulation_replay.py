#!/usr/bin/env python3
"""Replay Range Manipulation PAPER strategy on historical Hyperliquid 5m candles."""
import json, math, urllib.request, statistics
from datetime import datetime, timezone

COIN="SOL"
INTERVAL="5m"
START="2026-11-29T15:00:00Z"
END="2026-11-29T21:00:00Z"
def ms(dt): return int(datetime.fromisoformat(dt.replace("Z","+00:00")).timestamp()*1000)
def fetch():
    payload={"type":"candleSnapshot","req":{"coin":COIN,"interval":INTERVAL,"startTime":ms(START),"endTime":ms(END)}}
    req=urllib.request.Request("https://api.hyperliquid.xyz/info",data=json.dumps(payload).encode(),headers={"Content-Type":"application/json"})
    with urllib.request.urlopen(req,timeout=30) as res: raw=json.loads(res.read())
    return [{"time":int(c["t"]),"open":float(c["o"]),"high":float(c["h"]),"low":float(c["l"]),"close":float(c["c"]),"volume":float(c["v"])} for c in raw]
def n(x,d=0): 
    try: v=float(x); return v if math.isfinite(v) else d
    except: return d
def atrp(rows):
    vals=[]
    for i,r in enumerate(rows):
        prev=rows[i-1]["close"] if i else r["close"]
        tr=max(r["high"]-r["low"],abs(r["high"]-prev),abs(r["low"]-prev))
        vals.append(tr/max(r["close"],1e-12))
    return vals
def replay(rows):
    events=[]; active=None; setup=None
    for i in range(18,len(rows)):
        df=rows[:i+1]; last=df[-1]; ap=atrp(df)
        short=statistics.median(ap[-5:]); baseline=statistics.median(ap[-30:]) if len(ap)>=30 else short
        ratio=short/max(baseline,1e-12)
        length=max(12,min(36,len(df)-6,int(round(24/max(ratio,0.5)))))
        needed=length+6
        if len(df)<needed: continue
        base=df[-needed:-6]; recent=df[-5:]; hi=max(x["high"] for x in base); lo=min(x["low"] for x in base)
        width=(hi-lo)/max((hi+lo)/2,1e-12)
        closes=[x["close"] for x in base]; span=max(hi-lo,1e-12)
        xmean=(len(closes)-1)/2; ymean=sum(closes)/len(closes); denom=sum((x-xmean)**2 for x in range(len(closes))) or 1
        slope=sum((x-xmean)*(y-ymean) for x,y in enumerate(closes))/denom
        drift=abs(slope*(len(closes)-1))/span
        ov=[]
        for a,b in zip(base[:-1],base[1:]):
            inter=max(0,min(a["high"],b["high"])-max(a["low"],b["low"]))
            union=max(a["high"],b["high"])-min(a["low"],b["low"])
            ov.append(inter/max(union,1e-12))
        upper=sum(1 for x in base if x["high"]>=hi-span*.2); lower=sum(1 for x in base if x["low"]<=lo+span*.2)
        if width>.05 or width<.0015 or drift>.4 or (sum(ov)/max(len(ov),1))<.35 or upper<2 or lower<2:
            setup=None; active=None; continue
        bins=24; step=span/bins; vp=[0.]*bins
        for x in base:
            typ=(x["high"]+x["low"]+x["close"])/3; ix=max(0,min(bins-1,int((typ-lo)/max(step,1e-12)))); vp[ix]+=x["volume"]
        poc=lo+(vp.index(max(vp))+.5)*step
        if setup and (setup["hi"]!=hi or setup["lo"]!=lo): hi,lo,poc=setup["hi"],setup["lo"],setup["poc"]
        if not setup:
            sweeps=[x for x in recent if x["low"]<lo and x["close"]>lo]
            if sweeps:
                sw=min(sweeps,key=lambda x:x["low"]); setup={"stage":"MANIPULATION","hi":hi,"lo":lo,"poc":poc,"sweep":sw["low"],"sweep_time":sw["time"]}
                events.append({"event":"SWEEP_RECLAIM","time":sw["time"],"range_high":hi,"range_low":lo,"poc":poc,"sweep_low":sw["low"]})
        stage=setup["stage"] if setup else None
        if setup and last["time"]>setup["sweep_time"]:
            if stage=="MANIPULATION" and last["close"]>poc: setup["stage"]="ABOVE_POC";setup["above_time"]=last["time"]
            elif stage=="ABOVE_POC" and last["low"]<=poc+max(step*1.25,last["close"]*.0015) and last["high"]>=poc-max(step*1.25,last["close"]*.0015) and last["close"]>=poc-max(step*1.25,last["close"]*.0015): setup["stage"]="POC_RETEST";setup["retest_time"]=last["time"]
            elif stage=="POC_RETEST" and last["time"]>setup["retest_time"] and last["close"]>last["open"] and last["close"]>poc:
                entry=last["close"]; stop=setup["sweep"]*.999; risk=entry-stop; target=hi; rr=(target-entry)/risk if risk else -1
                status="ENTRY" if risk>0 and risk/entry<=.025 and rr>=1 and target>entry else ("SKIP_RISK" if risk<=0 or risk/entry>.025 else "SKIP_RR")
                events.append({"event":status,"time":last["time"],"entry":entry,"stop":stop,"target":target,"rr":rr,"poc":poc,"sweep_low":setup["sweep"],"range_high":hi,"range_low":lo})
                setup=None
    return events
if __name__=="__main__":
    candles=fetch(); out={"coin":COIN,"interval":INTERVAL,"window_utc":{"start":START,"end":END},"candle_count":len(candles),"events":replay(candles),"candles":candles}
    with open("range_manip_replay.json","w") as f: json.dump(out,f,indent=2)
    print(json.dumps({k:v for k,v in out.items() if k!="candles"},indent=2))
