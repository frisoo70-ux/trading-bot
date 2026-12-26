"""Isolated PAPER test engine for range/sweep/volume-profile retest strategy."""
from __future__ import annotations
import json, math, threading
from pathlib import Path
from datetime import datetime
import pandas as pd

VERSION="range_manipulation_v4_multiscale_reentry"
ADAPTIVE_RANGE_MIN=12
ADAPTIVE_RANGE_MAX=60
ADAPTIVE_RANGE_REFERENCE=36
# A structural range episode may be consolidated for at most 60 five-minute candles.
# Older rectangles remain in chart history, but cannot be stretched into a multi-day range.
RANGE_EPISODE_MAX_BARS=60
RANGE_MERGE_GAP_BARS=12
RANGE_HISTORY_RETENTION_MS=48*60*60*1000
MIN_REWARD_RISK_RATIO=2.0

def consolidate_chart_ranges(ranges, max_duration_seconds=60*5*60, max_gap_seconds=12*5*60):
    """Bound chart rectangles and merge only temporally adjacent overlapping episodes."""
    bounded=[]
    for raw in sorted((dict(x) for x in (ranges or [])), key=lambda x: x.get("start", 0)):
        try:
            start=float(raw["start"]); end=float(raw["end"])
            high=float(raw["high"]); low=float(raw["low"])
        except (KeyError, TypeError, ValueError):
            continue
        if end < start or high <= low:
            continue
        raw["end"]=min(end, start+max_duration_seconds)
        raw["start"]=start
        raw["high"]=high
        raw["low"]=low
        match=None
        for existing in bounded:
            gap=max(0.0,raw["start"]-existing["end"])
            overlap=max(0.0,min(existing["high"],raw["high"])-max(existing["low"],raw["low"]))
            ratio=overlap/max(min(existing["high"]-existing["low"],raw["high"]-raw["low"]),1e-12)
            combined_end=max(existing["end"],raw["end"])
            if (0 <= gap <= max_gap_seconds and ratio >= 0.35
                    and combined_end-existing["start"] <= max_duration_seconds):
                match=existing
                break
        if match is None:
            bounded.append(raw)
        else:
            match["high"]=max(match["high"],raw["high"])
            match["low"]=min(match["low"],raw["low"])
            match["end"]=max(match["end"],raw["end"])
            match["samples"]=int(match.get("samples",1))+int(raw.get("samples",1))
    return bounded

def n(x,d=0.0):
    try: v=float(x); return v if math.isfinite(v) else d
    except Exception: return d

def enforce_minimum_reward_risk_target(entry_price, stop_price, proposed_target, min_rr=MIN_REWARD_RISK_RATIO):
    """Raise (never lower) the target so the executed-price gross RR meets the minimum."""
    entry=n(entry_price); stop=n(stop_price); proposed=n(proposed_target)
    risk=entry-stop
    if risk <= 0 or entry <= 0:
        return None
    return max(proposed, entry+float(min_rr)*risk)

def find_recent_sweep_reentry(candles, range_low, tolerance):
    """Return (sweep candle, first later reclaim candle), or None."""
    for i in range(max(0,len(candles)-6),len(candles)-1):
        sweep=candles.iloc[i]
        if n(sweep.get("low")) >= range_low-tolerance:
            continue
        for j in range(i+1,len(candles)):
            reclaim=candles.iloc[j]
            if n(reclaim.get("close")) > range_low:
                return sweep,reclaim
    return None

def find_recent_validated_range(range_history, symbol, eval_ms, max_age_bars=12):
    """Return the freshest previously validated range still eligible for a sweep/reclaim."""
    max_age_ms=int(max_age_bars)*300000
    candidates=[]
    for item in range_history or []:
        if item.get("symbol")!=str(symbol) or not item.get("validated",False):
            continue
        if item.get("status") not in ("ACTIVE","RECENT"):
            continue
        high=n(item.get("high")); low=n(item.get("low")); poc=n(item.get("poc"))
        seen=int(n(item.get("last_seen_eval",item.get("end",0))))
        age=int(eval_ms)-seen
        if age<0 or age>max_age_ms or high<=low or not (low<=poc<=high):
            continue
        candidates.append((seen,item))
    return max(candidates,key=lambda x:x[0])[1] if candidates else None


def detect_range_breakout_candidate(candles, range_high, range_low, buffer_pct=0.001):
    """Return a strict bullish breakout candidate; observation only, never an order."""
    if candles is None or len(candles)<4 or range_high<=range_low:
        return None
    last=candles.iloc[-1]
    span=max(n(last.get("high"))-n(last.get("low")),1e-12)
    body_ratio=max(0.0,n(last.get("close"))-n(last.get("open")))/span
    prior_high=max(n(v) for v in candles.iloc[-4:-1]["high"].tolist())
    buffer=max(abs(n(last.get("close")))*buffer_pct,1e-12)
    close=n(last.get("close"))
    if close<=range_high+buffer or n(last.get("close"))<=n(last.get("open")):
        return None
    if body_ratio<0.55 or close<=prior_high:
        return None
    return {"entry_reference":close,"range_high":float(range_high),"range_low":float(range_low),
            "breakout_buffer":buffer,"body_ratio":body_ratio,"prior_three_high":prior_high,
            "stop_reference":float(range_high-buffer),"risk_pct":(close-(range_high-buffer))/close*100}

def count_distinct_boundary_rejections(candles, level, tolerance, side, min_separation=4):
    """Count separated rejection events; consecutive candles in one reaction count once."""
    candidates=[]
    for i,(_,row) in enumerate(candles.iterrows()):
        if side=="upper":
            touched=n(row.get("high")) >= level-tolerance
            rejected=n(row.get("close")) < level-tolerance
        else:
            touched=n(row.get("low")) <= level+tolerance
            rejected=n(row.get("close")) > level+tolerance
        if touched and rejected:
            if not candidates or i-candidates[-1] >= min_separation:
                candidates.append(i)
    return len(candidates)

def assess_range_candidate(metrics):
    """Early observation tier; never validates or authorizes an entry."""
    if not isinstance(metrics, dict):
        return {"valid": False, "rejection_reasons": ["MISSING_RANGE_METRICS"]}
    checks = {
        "RANGE_WIDTH_OUTSIDE_LIMITS": 0.15 <= n(metrics.get("width_pct")) <= 5.0,
        "INSUFFICIENT_INSIDE_CLOSES": n(metrics.get("inside_close_ratio")) >= 0.85,
        "UPPER_BOUNDARY_NOT_TOUCHED": int(n(metrics.get("upper_rejections"))) >= 1,
        "LOWER_BOUNDARY_NOT_TOUCHED": int(n(metrics.get("lower_rejections"))) >= 1,
        "CANDIDATE_DRIFT_TOO_HIGH": n(metrics.get("normalized_drift"), 1.0) <= 0.85,
        "INSUFFICIENT_RANGE_ROTATION": int(n(metrics.get("alternating_swings"))) >= 1 and int(n(metrics.get("upper_zone_visits"))) >= 1 and int(n(metrics.get("lower_zone_visits"))) >= 1,
    }
    reasons = [reason for reason, passed in checks.items() if not passed]
    return {"valid": not reasons, "rejection_reasons": reasons,
            "thresholds": {"min_width_pct": 0.15, "max_width_pct": 5.0, "min_inside_close_ratio": 0.85,
                           "min_rejections_each_boundary": 1, "max_normalized_drift": 0.85, "min_alternating_swings": 1}}

def detect_true_consolidation_range(candles):
    """Strict structural range detector for shadow observation; never creates trades."""
    rejected = []
    if candles is None or len(candles) < 18:
        return {"valid": False, "rejection_reasons": ["INSUFFICIENT_CANDLES"]}
    required = ("high", "low", "close")
    if any(column not in candles.columns for column in required):
        return {"valid": False, "rejection_reasons": ["MISSING_OHLC_FIELDS"]}
    spans = [max(0.0, n(row.high)-n(row.low)) for _, row in candles.iterrows()]
    median_span = sorted(spans)[len(spans)//2] if spans else 0.0
    tolerance = max(median_span*0.85, n(candles.close.mean())*0.0005)
    upper_pivots, lower_pivots = [], []
    for i in range(2, len(candles)-2):
        highs = [n(candles.iloc[j].high) for j in range(i-2, i+3)]
        lows = [n(candles.iloc[j].low) for j in range(i-2, i+3)]
        if highs[2] >= max(highs) and highs.count(highs[2]) == 1:
            upper_pivots.append(highs[2])
        if lows[2] <= min(lows) and lows.count(lows[2]) == 1:
            lower_pivots.append(lows[2])
    def clusters(values):
        groups = []
        for value in sorted(values):
            if not groups or value-sum(groups[-1])/len(groups[-1]) > tolerance:
                groups.append([value])
            else:
                groups[-1].append(value)
        return groups
    upper_groups, lower_groups = clusters(upper_pivots), clusters(lower_pivots)
    def rejection_count(group, side):
        if not group:
            return 0
        center = sum(group)/len(group)
        return count_distinct_boundary_rejections(candles, center, tolerance, side, 4)
    # A boundary is eligible only when its own pivot cluster has at least
    # two separated rejection events. Prefer the outer defended boundaries;
    # interior price levels must not become the range edges.
    defended_upper = [g for g in upper_groups if rejection_count(g,"upper") >= 2]
    defended_lower = [g for g in lower_groups if rejection_count(g,"lower") >= 2]
    upper = max(defended_upper, key=lambda g:sum(g)/len(g)) if defended_upper else (
        max(upper_groups, key=lambda g:(rejection_count(g,"upper"),len(g),sum(g)/len(g))) if upper_groups else [])
    lower = min(defended_lower, key=lambda g:sum(g)/len(g)) if defended_lower else (
        max(lower_groups, key=lambda g:(rejection_count(g,"lower"),len(g),-sum(g)/len(g))) if lower_groups else [])
    high = sum(upper)/len(upper) if upper else 0.0
    low = sum(lower)/len(lower) if lower else 0.0
    upper_rejections, lower_rejections = rejection_count(upper,"upper"), rejection_count(lower,"lower")
    width = (high-low)/max((high+low)/2,1e-12) if high>low>0 else 0.0
    if not upper: rejected.append("NO_UPPER_BOUNDARY_CLUSTER")
    if not lower: rejected.append("NO_LOWER_BOUNDARY_CLUSTER")
    if upper_rejections < 2: rejected.append("UPPER_BOUNDARY_NOT_REJECTED_TWICE")
    if lower_rejections < 2: rejected.append("LOWER_BOUNDARY_NOT_REJECTED_TWICE")
    if not 0.0015 <= width <= 0.05: rejected.append("RANGE_WIDTH_OUTSIDE_LIMITS")
    if high > low:
        closes = [n(v) for v in candles.close.tolist()]
        band = (high-low)*0.05
        inside_ratio = sum(low-band <= value <= high+band for value in closes)/len(closes)
        x = list(range(len(closes))); xm=sum(x)/len(x); ym=sum(closes)/len(closes)
        denom=sum((v-xm)**2 for v in x) or 1.0
        slope=sum((v-xm)*(y-ym) for v,y in zip(x,closes))/denom
        drift = abs(slope*(len(closes)-1))/(high-low)
        lower_zone, upper_zone = low+(high-low)*0.30, high-(high-low)*0.30
        visits=[]
        for value in closes:
            zone = "LOWER" if value <= lower_zone else ("UPPER" if value >= upper_zone else None)
            if zone and (not visits or visits[-1] != zone):
                visits.append(zone)
        transitions=sum(1 for a,b in zip(visits,visits[1:]) if a != b)
        lower_visits, upper_visits = visits.count("LOWER"), visits.count("UPPER")
    else:
        inside_ratio, drift, transitions, lower_visits, upper_visits = 0.0, 1.0, 0, 0, 0
    if inside_ratio < 0.85: rejected.append("CLOSES_NOT_CONFINED_TO_RANGE")
    if drift > 0.20: rejected.append("BOUNDARIES_NOT_HORIZONTAL")
    if transitions < 3 or lower_visits < 2 or upper_visits < 2:
        rejected.append("INSUFFICIENT_ALTERNATING_SWINGS")
    return {
        "valid": not rejected, "high": high, "low": low, "width_pct": width*100,
        "upper_rejections": upper_rejections, "lower_rejections": lower_rejections,
        "inside_close_ratio": inside_ratio, "normalized_drift": drift,
        "alternating_swings": transitions, "lower_zone_visits": lower_visits,
        "upper_zone_visits": upper_visits, "lookback_candles": len(candles),
        "rejection_reasons": rejected,
        "method": "shadow_true_range_v1",
    }

class RangeManipulationPaper:
    def __init__(self,path,initial_balance=1000,trade_size=100,max_positions=5,max_exposure=500,on_save=None):
        self.path=Path(path); self.initial=float(initial_balance); self.size=float(trade_size)
        self.max_positions=int(max_positions); self.max_exposure=float(max_exposure); self.on_save=on_save
        self.lock=threading.RLock(); self.state=None
    def empty(self):
        return {"engine_version":VERSION,"initial_balance":self.initial,"realized_pnl":0.0,"positions":[],"trades":[],"diagnostics":{},"last_evaluated_candle_by_symbol":{},"range_history":[],"active_range_by_symbol":{},"setup_by_symbol":{},"decision_trace_by_symbol":{},"updated_at":None}
    def load(self):
        with self.lock:
            if self.state is None:
                s=self.empty()
                try:
                    if self.path.exists(): s.update(json.loads(self.path.read_text()))
                except Exception: pass
                if not isinstance(s.get("positions"),list): s["positions"]=[]
                if not isinstance(s.get("trades"),list): s["trades"]=[]
                if not isinstance(s.get("diagnostics"),dict): s["diagnostics"]={}
                if not isinstance(s.get("last_evaluated_candle_by_symbol"),dict): s["last_evaluated_candle_by_symbol"]={}
                if not isinstance(s.get("range_history"),list): s["range_history"]=[]
                if not isinstance(s.get("active_range_by_symbol"),dict): s["active_range_by_symbol"]={}
                if not isinstance(s.get("setup_by_symbol"),dict): s["setup_by_symbol"]={}
                if not isinstance(s.get("decision_trace_by_symbol"),dict): s["decision_trace_by_symbol"]={}
                self.state=s
            return self.state
    def save(self):
        s=self.load(); s["updated_at"]=datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.path.parent.mkdir(parents=True,exist_ok=True); tmp=self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(s,indent=2,ensure_ascii=False)); tmp.replace(self.path)
        if callable(self.on_save):
            try:self.on_save()
            except Exception:pass
    def trace_decision(self,s,symbol,event):
        """Persist a bounded candle-by-candle audit trail for setup and entry decisions."""
        traces=s.setdefault("decision_trace_by_symbol",{}).setdefault(symbol,[])
        traces.append(event)
        if len(traces)>200:
            del traces[:-200]

    def close_active_range(self,s,symbol):
        active=s.setdefault("active_range_by_symbol",{})
        range_id=active.pop(symbol,None)
        if range_id:
            for item in s.setdefault("range_history",[]):
                if item.get("id")==range_id:
                    item["status"]="RECENT"
                    break
    def record_range(self,s,symbol,base,hi,lo,ct):
        """Persist a consolidated range episode for chart audit only; never affects entries."""
        try:
            start_ms=int(float(base.iloc[0]["time"]))
            end_ms=int(float(base.iloc[-1]["time"]))+300000
            eval_ms=int(float(ct))
        except (TypeError,ValueError,KeyError,IndexError):
            return
        history=s.setdefault("range_history",[])
        active=s.setdefault("active_range_by_symbol",{})
        # Consolidate nearby, overlapping accumulation windows for chart history only.
        current_id=active.get(symbol)
        current=next((x for x in history if x.get("id")==current_id),None) if current_id else None
        retention_ms=RANGE_HISTORY_RETENTION_MS
        max_episode_ms=RANGE_EPISODE_MAX_BARS*300000
        max_merge_gap_ms=RANGE_MERGE_GAP_BARS*300000
        candidates=[x for x in history if x.get("symbol")==symbol
                    and x.get("status") in ("ACTIVE","RECENT")
                    and 0 <= eval_ms-int(n(x.get("last_seen_eval",x.get("end",0)))) <= retention_ms]
        if current and current not in candidates:
            candidates.append(current)
        chosen=None
        for item in candidates:
            previous_eval=int(n(item.get("last_seen_eval")))
            episode_start=int(n(item.get("start",previous_eval)))
            previous_high=n(item.get("high")); previous_low=n(item.get("low"))
            overlap=max(0.0,min(previous_high,hi)-max(previous_low,lo))
            denominator=max(1e-12,min(previous_high-previous_low,hi-lo))
            overlap_ratio=overlap/denominator
            gap=eval_ms-previous_eval
            episode_age=eval_ms-episode_start
            # Consolidate only nearby windows in the same bounded episode.
            # Do not let repeated detections refresh a range indefinitely.
            if (0<=gap<=max_merge_gap_ms and 0<=episode_age<=max_episode_ms
                    and overlap_ratio>=0.35):
                chosen=item
                break
        if chosen:
            chosen["high"]=max(n(chosen.get("high")),hi)
            chosen["low"]=min(n(chosen.get("low")),lo)
            chosen["start"]=min(int(chosen.get("start",start_ms)),start_ms)
            chosen["end"]=max(int(chosen.get("end",end_ms)),end_ms)
            chosen["last_seen_eval"]=eval_ms
            chosen["samples"]=int(chosen.get("samples",1))+1
            chosen["merge_count"]=int(chosen.get("merge_count",0))+1
            chosen["status"]="ACTIVE"
            active[symbol]=chosen.get("id")
            return
        if current:
            current["status"]="RECENT"
        range_id=f"{symbol}:{start_ms}:{eval_ms}"
        history.append({"id":range_id,"symbol":symbol,"start":start_ms,"end":end_ms,
                        "high":float(hi),"low":float(lo),"last_seen_eval":eval_ms,
                        "samples":1,"merge_count":0,"status":"ACTIVE","validated":True})
        active[symbol]=range_id
        if len(history)>2000:
            s["range_history"]=history[-2000:]
    def process_symbol(self,symbol,df,current_price,ct,execution):
        if df is None or len(df)<18 or not all(c in df.columns for c in ("time","open","high","low","close","volume")):return
        s=self.load(); symbol=str(symbol); price=n(current_price)
        last=df.iloc[-1]; closed_price=n(last.get("close"),price); key=str(last.get("time",ct))
        pos=next((p for p in s["positions"] if p["symbol"]==symbol),None)
        if pos:
            pos["current_price"]=closed_price
            candle_low=n(last.get("low"),closed_price); candle_high=n(last.get("high"),closed_price)
            if candle_low<=n(pos.get("stop")): self.close(pos,pos["stop"],"STOP",execution,key)
            elif candle_high>=n(pos.get("target")): self.close(pos,pos["target"],"TARGET",execution,key)
            else:
                pos["unrealized_pnl"]=(closed_price-pos["entry_price"])*pos["qty"]-pos["entry_fee"]-closed_price*pos["qty"]*pos["fee_rate"]; self.save()
            return
        if s["last_evaluated_candle_by_symbol"].get(symbol)==key:return
        s["last_evaluated_candle_by_symbol"][symbol]=key
        # Adapt consolidation lookback inversely to relative short-term volatility.
        tr=(df["high"]-df["low"]).abs()
        prev_close=df["close"].shift(1)
        tr=pd.concat([tr,(df["high"]-prev_close).abs(),(df["low"]-prev_close).abs()],axis=1).max(axis=1)
        atr_pct=(tr/df["close"].replace(0,float("nan"))).replace([float("inf"),-float("inf")],float("nan")).dropna()
        short_vol=n(atr_pct.tail(5).median(),0.0)
        baseline_vol=n(atr_pct.tail(30).median(),short_vol)
        vol_ratio=short_vol/max(baseline_vol,1e-12)
        adaptive_len=max(ADAPTIVE_RANGE_MIN,min(ADAPTIVE_RANGE_MAX,len(df)-6,int(round(ADAPTIVE_RANGE_REFERENCE/max(vol_ratio,0.5)))))
        needed=adaptive_len+6
        if len(df)<needed:return
        rows=df.tail(needed).copy()
        base=rows.iloc[:adaptive_len]; recent=rows.iloc[-6:-1]; last=rows.iloc[-1]
        # Strict independent detector runs in shadow mode; it cannot change entries or orders.
        shadow_range = detect_true_consolidation_range(base)
        # Multi-scale structure detection: use defended pivot zones, then validate
        # them against repeated candle touches. A single clean pivot may define an
        # edge when several candles defend the same price area.
        candle_spans=[max(n(r.high)-n(r.low),0.0) for _,r in base.iterrows()]
        median_span=sorted(candle_spans)[len(candle_spans)//2] if candle_spans else 0.0
        cluster_tol=max(median_span*0.85,n(base.close.mean())*0.0005)
        upper_pivots=[]; lower_pivots=[]
        for i in range(2,len(base)-2):
            h=n(base.iloc[i].high); l=n(base.iloc[i].low)
            nearby_high=[n(base.iloc[j].high) for j in range(i-2,i+3)]
            nearby_low=[n(base.iloc[j].low) for j in range(i-2,i+3)]
            if h>=max(nearby_high) and nearby_high.count(h)==1: upper_pivots.append(h)
            if l<=min(nearby_low) and nearby_low.count(l)==1: lower_pivots.append(l)
        def cluster_levels(values,tol):
            groups=[]
            for v in sorted(values):
                # Compare with cluster mean, preventing chained pivots from
                # creating an artificially wide resistance/support zone.
                if not groups or v-(sum(groups[-1])/len(groups[-1]))>tol:
                    groups.append([v])
                else:
                    groups[-1].append(v)
            return groups
        upper_clusters=cluster_levels(upper_pivots,cluster_tol)
        lower_clusters=cluster_levels(lower_pivots,cluster_tol)
        def touch_count(cluster,side):
            if not cluster: return 0
            center=sum(cluster)/len(cluster)
            return count_distinct_boundary_rejections(base,center,cluster_tol,side,min_separation=4)
        # Select the best defended zone, not simply the most extreme pivot.
        upper_cluster=max(upper_clusters,key=lambda g:(touch_count(g,"upper"),len(g),sum(g)/len(g))) if upper_clusters else []
        lower_cluster=max(lower_clusters,key=lambda g:(touch_count(g,"lower"),len(g),-sum(g)/len(g))) if lower_clusters else []
        hi=sum(upper_cluster)/len(upper_cluster) if upper_cluster else 0.0
        lo=sum(lower_cluster)/len(lower_cluster) if lower_cluster else 0.0
        upper_defended_touches=touch_count(upper_cluster,"upper") if upper_cluster else 0
        lower_defended_touches=touch_count(lower_cluster,"lower") if lower_cluster else 0
        width=(hi-lo)/max((hi+lo)/2,1e-12) if hi>lo>0 else 0.0
        diag={"symbol":symbol,"range_high":hi,"range_low":lo,"range_pct":width*100,"status":"WAIT","last_candle":key,"rejection_reasons":[],"adaptive_range":{"candles":adaptive_len,"min":ADAPTIVE_RANGE_MIN,"max":ADAPTIVE_RANGE_MAX,"reference":ADAPTIVE_RANGE_REFERENCE,"short_volatility_pct":short_vol*100,"baseline_volatility_pct":baseline_vol*100,"volatility_ratio":vol_ratio},"range_detection":{"method":"5-candle swing pivots + at least 2 distinct upper/lower rejection events","cluster_tolerance":cluster_tol,"upper_pivot_cluster":upper_cluster,"lower_pivot_cluster":lower_cluster,"upper_pivot_count":len(upper_cluster),"lower_pivot_count":len(lower_cluster),"upper_defended_touches":upper_defended_touches,"lower_defended_touches":lower_defended_touches,"min_distinct_rejections_per_boundary":2,"rejection_event_min_separation_candles":4,"lookback_mode":"extended_adaptive_up_to_60"}}
        diag["shadow_true_range"] = shadow_range
        candidate_quality = assess_range_candidate(shadow_range)
        if candidate_quality["valid"]:
            candidate_high=n(shadow_range.get("high")); candidate_low=n(shadow_range.get("low"))
            candidate_bins=24; candidate_step=(candidate_high-candidate_low)/candidate_bins
            candidate_vp=[0.0]*candidate_bins
            for _, candidate_row in base.iterrows():
                typical=(n(candidate_row.high)+n(candidate_row.low)+n(candidate_row.close))/3
                if candidate_low <= typical <= candidate_high and candidate_step>0:
                    ix=max(0,min(candidate_bins-1,int((typical-candidate_low)/candidate_step)))
                    candidate_vp[ix]+=n(candidate_row.volume)
            candidate_poc=(candidate_low+(candidate_vp.index(max(candidate_vp))+0.5)*candidate_step if candidate_step>0 and any(candidate_vp) else (candidate_high+candidate_low)/2)
            diag["range_candidate"]={"status":"OBSERVE_ONLY","high":candidate_high,"low":candidate_low,
                "poc":float(candidate_poc),"width_pct":n(shadow_range.get("width_pct")),
                "quality":candidate_quality,"note":"Zone candidate à surveiller; aucune validation d'entrée."}
            diag["long_trigger_stage"]="RANGE_CANDIDATE"
            diag["long_trigger_score_pct"]=0
            diag["long_trigger_score_label"]="Zone candidate · surveillance uniquement"
        if not candidate_quality["valid"]:
            diag["long_trigger_score_pct"]=0
            diag["long_trigger_score_label"]="Indice de progression non calibré"
            diag["long_trigger_stage"]="NO_VALID_RANGE"
        if shadow_range.get("valid"):
            shadow_range_event = {"time":key,"event":"SHADOW_TRUE_RANGE_CANDIDATE","stage":"RANGE_OBSERVATION",
                "status":"OBSERVE_ONLY","symbol":symbol,"range":{"high":shadow_range["high"],"low":shadow_range["low"]},
                "metrics":{k:shadow_range[k] for k in ("upper_rejections","lower_rejections","inside_close_ratio","normalized_drift","alternating_swings")}}
            self.trace_decision(s,symbol,shadow_range_event)
        quality_reasons=[]
        if not upper_cluster: quality_reasons.append("NO_DEFENDED_UPPER_PIVOT_CLUSTER")
        if not lower_cluster: quality_reasons.append("NO_DEFENDED_LOWER_PIVOT_CLUSTER")
        if upper_defended_touches<2: quality_reasons.append("UPPER_BOUNDARY_NOT_DEFENDED_TWICE")
        if lower_defended_touches<2: quality_reasons.append("LOWER_BOUNDARY_NOT_DEFENDED_TWICE")
        if hi<=lo: quality_reasons.append("INVALID_STRUCTURAL_BOUNDS")
        if width>0.05 or width<0.0015: quality_reasons.append("STRUCTURAL_RANGE_WIDTH_OUTSIDE_0_15_TO_5_PERCENT")
        closes_base=[n(x) for x in base.close.tolist()]
        if hi>lo:
            span=max(hi-lo,1e-12); xvals=list(range(len(closes_base))); xmean=sum(xvals)/len(xvals); ymean=sum(closes_base)/len(closes_base)
            denom=sum((x-xmean)**2 for x in xvals) or 1.0
            slope=sum((x-xmean)*(y-ymean) for x,y in zip(xvals,closes_base))/denom
            drift_pct_range=abs(slope*(len(closes_base)-1))/span
            overlap_scores=[]
            for i in range(1,len(base)):
                prev=base.iloc[i-1]; cur=base.iloc[i]
                inter=max(0.0,min(n(prev.high),n(cur.high))-max(n(prev.low),n(cur.low)))
                union=max(n(prev.high),n(cur.high))-min(n(prev.low),n(cur.low))
                overlap_scores.append(inter/max(union,1e-12))
            overlap_mean=sum(overlap_scores)/max(len(overlap_scores),1)
        else:
            drift_pct_range=1.0; overlap_mean=0.0
        upper_touches=upper_defended_touches; lower_touches=lower_defended_touches
        quality={"normalized_close_drift":drift_pct_range,"mean_candle_overlap":overlap_mean,"upper_boundary_touches":upper_touches,"lower_boundary_touches":lower_touches,"base_candles":len(base),"quality_pass":False,"pivot_cluster_tolerance":cluster_tol}
        diag["range_quality"]=quality
        diag["range_filter_audit"]={"thresholds":{"max_normalized_close_drift":0.40,"min_mean_candle_overlap":0.35,"min_boundary_rejections":2,"min_range_width_pct":0.15,"max_range_width_pct":5.0},"measurements":{"normalized_close_drift":drift_pct_range,"mean_candle_overlap":overlap_mean,"upper_boundary_rejections":upper_touches,"lower_boundary_rejections":lower_touches,"range_width_pct":width*100},"failed_checks":[],"note":"Audit only: thresholds unchanged; use replay/outcomes before changing entry filters."}
        if drift_pct_range>0.40:quality_reasons.append("RANGE_DIRECTIONAL_DRIFT_TOO_HIGH")
        if overlap_mean<0.35:quality_reasons.append("RANGE_CANDLE_OVERLAP_TOO_LOW")
        quality["quality_pass"]=not quality_reasons;diag["range_quality_reasons"]=quality_reasons
        diag["range_filter_audit"]["failed_checks"]=list(quality_reasons)
        retained=find_recent_validated_range(s.setdefault("range_history",[]),symbol,int(float(key))) if quality_reasons else None
        existing_setup=s.setdefault("setup_by_symbol",{}).get(symbol)
        if retained and existing_setup and existing_setup.get("range_id")==retained.get("id"):
            # Once a sweep/reclaim has started, keep evaluating its frozen structure
            # even if the rolling detector no longer sees a textbook consolidation.
            hi=n(existing_setup.get("range_high"));lo=n(existing_setup.get("range_low"))
            width=(hi-lo)/max((hi+lo)/2,1e-12)
            quality_reasons=[]
            quality["quality_pass"]=True
            diag["range_source"]="RETAINED_VALIDATED_RANGE"
        elif quality_reasons:
                # Experimental shadow breakout: only observe a decisive close above a
                # structurally defended range rejected for directional drift. This does
                # not bypass the production entry sequence and never submits an order.
                shadow=None
                structural_only=set(quality_reasons).issubset({"RANGE_DIRECTIONAL_DRIFT_TOO_HIGH","RANGE_CANDLE_OVERLAP_TOO_LOW"})
                if (structural_only and upper_defended_touches>=2 and lower_defended_touches>=2
                        and 0.0015<=width<=0.05 and hi>lo):
                    shadow=detect_range_breakout_candidate(rows,hi,lo)
                self.trace_decision(s,symbol,{"time":key,"event":"RANGE_REJECTED","stage":"RANGE_FILTER","status":"NO_SETUP",
                    "candle":{"open":n(last.open),"high":n(last.high),"low":n(last.low),"close":n(last.close)},
                    "range":{"high":hi,"low":lo,"width_pct":width*100,"quality":quality},
                    "rejection_reasons":list(quality_reasons)})
                if shadow:
                    shadow.update({"time":key,"event":"SHADOW_RANGE_BREAKOUT_CANDIDATE","stage":"BREAKOUT_SHADOW",
                                   "status":"OBSERVE_ONLY","symbol":symbol,
                                   "note":"Strict bullish close above defended range; no position opened",
                                   "observe_only_reason":"Breakout alone is not the configured sweep/reclaim + POC cross + retest + bullish confirmation sequence."})
                    self.trace_decision(s,symbol,shadow)
                    diag["shadow_breakout_candidate"]=shadow
                # A temporary downside break must not erase a recently validated range:
                # it may be the liquidity sweep that the manipulation setup is designed to trade.
                retained=find_recent_validated_range(s.setdefault("range_history",[]),symbol,int(float(key)))
                recent_sequence=pd.concat([recent,rows.iloc[-1:]],axis=0).reset_index(drop=True)
                sweep_reentry=find_recent_sweep_reentry(recent_sequence,n(retained.get("low")) if retained else 0.0,cluster_tol) if retained else None
                if retained and sweep_reentry:
                    sweep_candle,reclaim_candle=sweep_reentry
                    retained_id=retained.get("id")
                    retained["status"]="ACTIVE"
                    s.setdefault("active_range_by_symbol",{})[symbol]=retained_id
                    setup={"stage":"MANIPULATION","range_high":n(retained.get("high")),
                           "range_low":n(retained.get("low")),"poc":n(retained.get("poc")),
                           "sweep_low":n(sweep_candle.get("low")),"sweep_time":str(sweep_candle.get("time")),
                           "reentry_time":str(reclaim_candle.get("time")),"created_at":key,
                           "range_id":retained_id,"range_source":"RETAINED_VALIDATED_RANGE"}
                    s.setdefault("setup_by_symbol",{})[symbol]=setup
                    diag.update({"range_high":setup["range_high"],"range_low":setup["range_low"],
                        "volume_level":setup["poc"],"poc_frozen":True,"status":"WAIT",
                        "long_trigger_score_pct":35,"long_trigger_stage":"MANIPULATION",
                        "setup_stage":"MANIPULATION","low_sweep_reclaim":True,
                        "sweep_low":setup["sweep_low"],"sweep_time":setup["sweep_time"],
                        "reentry_time":setup["reentry_time"],"range_source":"RETAINED_VALIDATED_RANGE",
                        "rejection_reasons":["WAITING_FOR_CLOSE_ABOVE_POC"]})
                    self.trace_decision(s,symbol,{"time":key,"event":"RETAINED_RANGE_SWEEP_RECLAIM",
                        "stage":"MANIPULATION","status":"WAIT","range_id":retained_id,
                        "range":{"high":setup["range_high"],"low":setup["range_low"]},
                        "poc":setup["poc"],"sweep_low":setup["sweep_low"],
                        "sweep_time":setup["sweep_time"],"reentry_time":setup["reentry_time"]})
                    s["diagnostics"][symbol]=diag;self.save();return
                self.close_active_range(s,symbol)
                diag["status"]="NO_SETUP";diag["rejection_reasons"]=quality_reasons
                if retained:
                    diag["retained_range_watch"]={"id":retained.get("id"),"high":n(retained.get("high")),
                        "low":n(retained.get("low")),"poc":n(retained.get("poc")),
                        "expires_in_bars":max(0,12-int((int(float(key))-int(n(retained.get("last_seen_eval",0))))/300000))}
                    diag["long_trigger_stage"]="WAITING_FOR_SWEEP_RECLAIM"
                    diag["long_trigger_score_pct"]=15
                    diag["long_trigger_score_label"]="Indice de progression non calibré"
                    diag["long_trigger_score_note"]="Range validé surveillé; aucun sweep/reclaim confirmé pour le moment."
                s["diagnostics"][symbol]=diag;self.save();return
        self.record_range(s,symbol,base,hi,lo,key)
        # Promote repeatedly overlapping validated windows into a structural zone
        # for setup detection (not just chart drawing). Require multiple samples
        # and revalidate the consolidated envelope before using it.
        active_id=s.setdefault("active_range_by_symbol",{}).get(symbol)
        structural=next((x for x in s.setdefault("range_history",[])
                        if x.get("id")==active_id and x.get("status")=="ACTIVE"),None)
        structural_used=False
        if structural and int(n(structural.get("samples"),1))>=2:
            sh=n(structural.get("high"),hi); sl=n(structural.get("low"),lo)
            sw=(sh-sl)/max((sh+sl)/2,1e-12)
            if 0.0015<=sw<=0.05 and sh>sl:
                hi,lo=sh,sl
                width=sw
                structural_used=True
        diag["structural_range"]={"used":structural_used,"samples":int(n(structural.get("samples"),1)) if structural else 1,
                                  "high":hi,"low":lo,"width_pct":width*100}
        bins=24;step=(hi-lo)/bins;vp=[0.0]*bins
        for _,row in base.iterrows():
            typ=(n(row.high)+n(row.low)+n(row.close))/3; ix=max(0,min(bins-1,int((typ-lo)/max(step,1e-12))))
            vp[ix]+=n(row.volume)
        level=lo+(vp.index(max(vp))+0.5)*step if step>0 else (hi+lo)/2
        # Reuse an older POC only if its retained range overlaps this validated structure.
        now_ms=int(float(base.iloc[-1]["time"]))
        prior=[]
        for item in s.setdefault("range_history",[]):
            if item.get("symbol")!=symbol or item.get("id")==s.setdefault("active_range_by_symbol",{}).get(symbol):
                continue
            age=now_ms-int(n(item.get("last_seen_eval",item.get("end",0))))
            old_poc=n(item.get("poc")); old_hi=n(item.get("high")); old_lo=n(item.get("low"))
            if age<0 or age>48*60*60*1000 or old_poc<=0 or old_hi<=old_lo:
                continue
            overlap=max(0.0,min(hi,old_hi)-max(lo,old_lo))/max(min(hi-lo,old_hi-old_lo),1e-12)
            if overlap>=0.35 and lo<=old_poc<=hi:
                prior.append((age,old_poc,item))
        if prior:
            age,level,source=min(prior,key=lambda x:x[0])
            diag["historical_poc_reference"]={"price":float(level),"source_range_id":source.get("id"),"age_hours":age/3600000}
        # Persist the POC with its validated range so the chart does not depend
        # solely on the transient per-symbol diagnostics snapshot.
        active_range_id=s.setdefault("active_range_by_symbol",{}).get(symbol)
        poc_record=next((x for x in s.setdefault("range_history",[]) if x.get("id")==active_range_id),None)
        if poc_record is not None:
            poc_record["poc"]=float(level)
            poc_record["poc_time"]=int(float(base.iloc[-1]["time"]))
        # A setup is persistent and advances only on later closed candles.
        setups=s.setdefault("setup_by_symbol",{}); setup=setups.get(symbol)
        if setup and (setup.get("range_high")!=hi or setup.get("range_low")!=lo):
            # Preserve the frozen POC/range during the setup; do not silently re-anchor.
            hi=n(setup.get("range_high"),hi);lo=n(setup.get("range_low"),lo);level=n(setup.get("poc"),level)
        if not setup:
            # Detect a sweep followed by re-entry within the recent confirmation
            # window. The sweep candle itself need not close back inside the range.
            recent_sequence=pd.concat([recent,rows.iloc[-1:]],axis=0).reset_index(drop=True)
            sweep_reentry=find_recent_sweep_reentry(recent_sequence,lo,cluster_tol)
            if sweep_reentry:
                sw,reentry=sweep_reentry
                setup={"stage":"MANIPULATION","range_high":hi,"range_low":lo,"poc":level,
                       "sweep_low":n(sw.low),"sweep_time":str(sw.time),
                       "reentry_time":str(reentry.time),"created_at":key}
                setups[symbol]=setup
        tolerance=max(step*1.25,price*0.0015)
        stage=setup.get("stage") if setup else "NO_MANIPULATION"
        stage_before=stage
        # Bound setup lifetime and invalidate failed reclaims. This prevents an old
        # sweep from remaining eligible after the market has structurally rejected it.
        if setup:
            sweep_time=str(setup.get("sweep_time"))
            sweep_indices=[i for i,v in enumerate(df["time"].astype(str).tolist()) if v==sweep_time]
            age_bars=(len(df)-1-sweep_indices[-1]) if sweep_indices else 0
            invalid_reason=None
            if age_bars>12:
                invalid_reason="SETUP_EXPIRED_AFTER_12_CANDLES"
            elif n(last.close)<lo-tolerance:
                invalid_reason="CLOSE_BACK_BELOW_RANGE_LOW"
            elif stage in ("ABOVE_POC","POC_RETEST") and n(last.close)<level-tolerance:
                invalid_reason="CLOSE_BACK_BELOW_POC_TOLERANCE"
            if invalid_reason:
                self.trace_decision(s,symbol,{"time":key,"event":"SETUP_INVALIDATED","stage":stage,
                    "status":"NO_SETUP","reason":invalid_reason,"candle":{"open":n(last.open),
                    "high":n(last.high),"low":n(last.low),"close":n(last.close)},
                    "range":{"high":hi,"low":lo},"poc":level,"sweep_time":sweep_time})
                setups.pop(symbol,None)
                setup=None
                stage="NO_MANIPULATION"
        # Stages are only advanced by candles occurring strictly after the sweep candle.
        if setup and n(key)>n(setup.get("sweep_time")):
            if stage=="MANIPULATION" and n(last.close)>level:
                setup["stage"]="ABOVE_POC";setup["above_poc_time"]=key;stage="ABOVE_POC"
            elif stage=="ABOVE_POC" and n(last.low)<=level+tolerance and n(last.high)>=level-tolerance and n(last.close)>=level-tolerance:
                setup["stage"]="POC_RETEST";setup["retest_time"]=key;stage="POC_RETEST"
            elif stage=="POC_RETEST" and n(key)>n(setup.get("retest_time")) and n(last.close)>n(last.open) and n(last.close)>level:
                setup["stage"]="CONFIRMED";setup["confirmation_time"]=key;stage="CONFIRMED"
        diag["range_window_candles"]=[{"time":str(r["time"]),"open":n(r["open"]),"high":n(r["high"]),"low":n(r["low"]),"close":n(r["close"]),"volume":n(r["volume"])} for _,r in base.iterrows()]
        long_stage_scores={"NO_MANIPULATION":15,"MANIPULATION":35,"ABOVE_POC":55,"POC_RETEST":80,"CONFIRMED":100}
        diag["long_trigger_score_pct"]=long_stage_scores.get(stage,15)
        diag["long_trigger_stage"]=stage
        diag["long_trigger_score_label"]="Indice de progression non calibré"
        diag.update({"volume_level":level,"poc_frozen":bool(setup),"setup_stage":stage,"sweep_time":setup.get("sweep_time") if setup else None,"reentry_time":setup.get("reentry_time") if setup else None,"above_poc_time":setup.get("above_poc_time") if setup else None,"retest_time":setup.get("retest_time") if setup else None,"confirmation_time":setup.get("confirmation_time") if setup else None,
          "low_sweep_reclaim":bool(setup),"sweep_low":setup.get("sweep_low") if setup else None,
          "poc_crossed":stage in ("ABOVE_POC","POC_RETEST","CONFIRMED"),
          "poc_retested":stage in ("POC_RETEST","CONFIRMED"),"confirmation":stage=="CONFIRMED",
          "retest_tolerance":tolerance,"confirmation_close":n(last.close)})
        if not setup:diag["rejection_reasons"].append("NO_SWEEP_RECLAIM")
        elif stage=="MANIPULATION":diag["rejection_reasons"].append("WAITING_FOR_CLOSE_ABOVE_POC")
        elif stage=="ABOVE_POC":diag["rejection_reasons"].append("WAITING_FOR_POC_RETEST")
        elif stage=="POC_RETEST":diag["rejection_reasons"].append("WAITING_FOR_POST_RETEST_BULLISH_CONFIRMATION")
        # Shadow audit only: identify strong continuation candles that bypass the
        # strict POC retest. Never open a position from this experimental signal.
        if setup and stage=="ABOVE_POC" and not setup.get("shadow_continuation_logged"):
            candle_span=max(n(last.high)-n(last.low),1e-12)
            body_ratio=max(0.0,n(last.close)-n(last.open))/candle_span
            prior_high=max(n(x) for x in df.iloc[-4:-1]["high"].tolist()) if len(df)>=4 else float("inf")
            impulse_threshold=max(step*1.5,price*0.002)
            if n(last.close)>n(last.open) and body_ratio>=0.60 and n(last.close)>=prior_high and n(last.close)>=level+impulse_threshold:
                setup["shadow_continuation_logged"]=True
                self.trace_decision(s,symbol,{"time":key,"event":"SHADOW_CONTINUATION_CANDIDATE",
                    "stage":stage,"status":"OBSERVE_ONLY","entry_reference":n(last.close),
                    "poc":level,"range":{"high":hi,"low":lo},"sweep_low":setup.get("sweep_low"),
                    "body_ratio":body_ratio,"prior_three_high":prior_high,
                    "note":"No POC retest; shadow candidate only, not executable"})
        trace_event="STAGE_"+stage if stage!=stage_before else "CANDLE_EVALUATED"
        self.trace_decision(s,symbol,{"time":key,"event":trace_event,"stage":stage,"previous_stage":stage_before,
            "status":"SETUP" if stage=="CONFIRMED" else "WAIT",
            "candle":{"open":n(last.open),"high":n(last.high),"low":n(last.low),"close":n(last.close)},
            "range":{"high":hi,"low":lo,"width_pct":width*100,"quality":quality},
            "poc":level,"sweep_time":setup.get("sweep_time") if setup else None,
            "reentry_time":setup.get("reentry_time") if setup else None,
            "above_poc_time":setup.get("above_poc_time") if setup else None,
            "retest_time":setup.get("retest_time") if setup else None,
            "confirmation_time":setup.get("confirmation_time") if setup else None,
            "rejection_reasons":list(diag["rejection_reasons"])})
        diag["decision_trace"]=list(s.setdefault("decision_trace_by_symbol",{}).get(symbol,[])[-50:])
        diag["status"]="SETUP" if stage=="CONFIRMED" else "WAIT";s["diagnostics"][symbol]=diag
        if stage!="CONFIRMED":self.save();return
        # A confirmed setup is executable only on the candle that actually
        # produced the post-retest confirmation. Never reuse a stale CONFIRMED
        # state to enter on a later candle (e.g. after a capacity/risk skip).
        confirmation_time = setup.get("confirmation_time")
        if str(confirmation_time) != str(key):
            setups.pop(symbol, None)
            diag["status"]="STALE_CONFIRMATION"
            diag["rejection_reasons"]=["CONFIRMATION_CANDLE_NOT_CURRENT_EVALUATION"]
            self.trace_decision(s,symbol,{"time":key,"event":"ENTRY_REJECTED","stage":"ENTRY_GATE","status":diag["status"],"rejection_reasons":list(diag["rejection_reasons"])})
            s["diagnostics"][symbol]=diag
            self.save()
            return
        def candle_record(row):
            return {k:(str(row[k]) if k=="time" else n(row[k])) for k in ("time","open","high","low","close","volume")}
        audit={"audit_version":2,"strategy_version":VERSION,"symbol":symbol,"evaluated_at":datetime.now().isoformat(),
          "evaluation_candle":candle_record(last),"range_window_candles":[candle_record(r) for _,r in base.iterrows()],
          "confirmation_window_candles":[candle_record(r) for _,r in recent.iterrows()],
          "range":{"high":hi,"low":lo,"width_pct":width*100,"quality":dict(quality)},
          "volume_profile":{"method":"24 bins; typical_price=(high+low+close)/3; frozen at sweep","bins":bins,"bin_step":step,"level":level,"max_bin_volume":max(vp) if vp else 0.0,"bin_volumes":vp},
          "sweep":{"detected":True,"sweep_low":setup["sweep_low"],"range_low":lo,"sweep_time":setup["sweep_time"]},
          "sequence":{"stage":"CONFIRMED","above_poc_time":setup.get("above_poc_time"),"retest_time":setup.get("retest_time"),"confirmation_time":setup.get("confirmation_time"),"poc":level},
          "confirmation":{"bullish_body":True,"close":n(last.close),"confirmation":True},
          "decision":{"setup":True,"rejection_reasons":[]}}
        diag["entry_audit_candidate"]=audit
        entryref=n(last.close);manipulation_low=n(setup["sweep_low"]);manipulation_high=n(last.high)
        stop=manipulation_low*(1.0-0.001);risk=entryref-stop
        if risk<=0 or risk/entryref>0.025:
            diag["status"]="SKIP_RISK";diag["risk_pct"]=risk/entryref*100 if entryref else None;diag["rejection_reasons"]=["INVALID_OR_OVER_2_5_PERCENT_RISK"]
            self.trace_decision(s,symbol,{"time":key,"event":"ENTRY_REJECTED","stage":"RISK_GATE","status":diag["status"],"entry_reference":entryref,"stop":stop,"risk_pct":diag["risk_pct"],"rejection_reasons":list(diag["rejection_reasons"])})
            self.save();return
        target=max(hi,entryref+MIN_REWARD_RISK_RATIO*risk);reward=target-entryref
        if reward<=0 or reward/risk<MIN_REWARD_RISK_RATIO or target<=entryref:
            diag["status"]="SKIP_LOW_RR";diag["risk_pct"]=risk/entryref*100;diag["target_rr"]=reward/risk if risk else None;diag["rejection_reasons"]=["TARGET_OR_RR_INVALID"]
            self.trace_decision(s,symbol,{"time":key,"event":"ENTRY_REJECTED","stage":"REWARD_RISK_GATE","status":diag["status"],"entry_reference":entryref,"stop":stop,"target":target,"risk_pct":diag["risk_pct"],"target_rr":diag["target_rr"],"rejection_reasons":list(diag["rejection_reasons"])})
            self.save();return
        if len(s["positions"])>=self.max_positions or sum(p["notional"] for p in s["positions"])+self.size>self.max_exposure:
            diag["status"]="SKIP_CAPACITY";diag["rejection_reasons"]=["POSITION_OR_EXPOSURE_LIMIT"]
            self.trace_decision(s,symbol,{"time":key,"event":"ENTRY_REJECTED","stage":"CAPACITY_GATE","status":diag["status"],"open_positions":len(s["positions"]),"exposure":sum(p["notional"] for p in s["positions"]),"rejection_reasons":list(diag["rejection_reasons"])})
            self.save();return
        ex=execution(symbol,"BUY",self.size,entryref) or {};fill=n(ex.get("fill_price"),entryref);fee=n(ex.get("fee_rate"),0.00045)
        # Recalculate after the actual simulated fill: slippage can worsen the true RR.
        executed_target=enforce_minimum_reward_risk_target(fill,stop,target)
        executed_risk=fill-stop
        if executed_target is None or executed_risk<=0 or executed_risk/fill>0.025:
            diag["status"]="SKIP_EXECUTION_RISK";diag["risk_pct_after_fill"]=executed_risk/fill*100 if fill>0 else None;diag["rejection_reasons"]=["INVALID_OR_OVER_2_5_PERCENT_RISK_AFTER_EXECUTION"]
            self.trace_decision(s,symbol,{"time":key,"event":"ENTRY_REJECTED","stage":"EXECUTION_RISK_GATE","status":diag["status"],"entry_reference":entryref,"fill_price":fill,"stop":stop,"rejection_reasons":list(diag["rejection_reasons"])})
            self.save();return
        executed_rr=(executed_target-fill)/executed_risk
        if executed_rr+1e-9<MIN_REWARD_RISK_RATIO:
            diag["status"]="SKIP_EXECUTION_RR";diag["rejection_reasons"]=["MINIMUM_RR_NOT_MET_AFTER_EXECUTION"]
            self.trace_decision(s,symbol,{"time":key,"event":"ENTRY_REJECTED","stage":"EXECUTION_RR_GATE","status":diag["status"],"fill_price":fill,"stop":stop,"target":executed_target,"target_rr":executed_rr,"rejection_reasons":list(diag["rejection_reasons"])})
            self.save();return
        qty=self.size/fill
        audit["execution"]={"fill_price":fill,"stop":stop,"target":executed_target,"target_rr":executed_rr,"target_raised_after_fill":executed_target>target}
        p={"symbol":symbol,"side":"LONG","entry_price":fill,"entry_reference":entryref,"qty":qty,"notional":self.size,
          "entry_fee":qty*fill*fee,"fee_rate":fee,"stop":stop,"target":executed_target,"manipulation_low":manipulation_low,
          "manipulation_high":manipulation_high,"target_basis":"MINIMUM_2R_AFTER_EXECUTION","current_price":price,
          "entry_time":datetime.now().isoformat(),"entry_candle_time":key,"exit_reason":None,"entry_audit":audit}
        s["positions"].append(p);setups.pop(symbol,None);diag["status"]="OPEN";diag["side"]="LONG"
        self.trace_decision(s,symbol,{"time":key,"event":"ENTRY_OPENED","stage":"ENTRY_EXECUTION","status":"OPEN","side":"LONG","entry_price":fill,"stop":stop,"target":executed_target,"target_rr":executed_rr,"target_raised_after_fill":executed_target>target})
        self.save()
    def close(self,p,reference,reason,execution,exit_candle_time=None):
        s=self.load(); ex=execution(p["symbol"],"SELL",p["notional"],reference) or {}
        fill=n(ex.get("fill_price"),reference); fee=n(ex.get("fee_rate"),p["fee_rate"]); direction=1
        gross=direction*(fill-p["entry_price"])*p["qty"]; net=gross-p["entry_fee"]-abs(fill*p["qty"])*fee
        trade={**p,"exit_price":fill,"exit_fee":abs(fill*p["qty"])*fee,"gross_pnl":gross,"net_pnl":net,"fees":p["entry_fee"]+abs(fill*p["qty"])*fee,"exit_reason":reason,"closed_at":datetime.now().isoformat(),"exit_candle_time":str(exit_candle_time) if exit_candle_time is not None else None}
        s["trades"].append(trade);s["trades"]=s["trades"][-5000:];s["realized_pnl"]=n(s.get("realized_pnl"))+net
        s["positions"]=[x for x in s["positions"] if x["symbol"]!=p["symbol"]];self.save()
    def snapshot(self,default_fee_rate=0.00045):
        s=self.load();tr=s["trades"];pos=[];unreal=0
        for p in s["positions"]:
            q=dict(p);price=n(q.get("current_price"),q["entry_price"]);d=1
            u=d*(price-q["entry_price"])*q["qty"]-q["entry_fee"]-price*q["qty"]*q["fee_rate"]
            q["unrealized_pnl"]=u;pos.append(q);unreal+=u
        wins=[t for t in tr if n(t.get("net_pnl"))>0]; losses=[t for t in tr if n(t.get("net_pnl"))<0]
        grosswin=sum(n(t.get("net_pnl")) for t in wins);grossloss=abs(sum(n(t.get("net_pnl")) for t in losses))
        return {"engine_version":VERSION,"mode":"PAPER","safe":True,"order_submission_enabled":False,"initial_balance":s["initial_balance"],"balance":s["initial_balance"]+s["realized_pnl"],"equity":s["initial_balance"]+s["realized_pnl"]+unreal,"realized_pnl":s["realized_pnl"],"unrealized_pnl":unreal,"trades":len(tr),"closed_trades":len(tr),"wins":len(wins),"losses":len(losses),"winrate":100*len(wins)/len(tr) if tr else 0,"profit_factor":grosswin/grossloss if grossloss else (None if grosswin > 0 else 0.0),"positions":pos,"open_positions":len(pos),"max_positions":self.max_positions,"open_notional":sum(n(p.get("notional")) for p in pos),"max_gross_exposure":self.max_exposure,"leverage":1.0,"recent_trades":tr[-30:][::-1],"diagnostics":s["diagnostics"],"updated_at":s.get("updated_at")}
