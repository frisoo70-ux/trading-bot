import tempfile, unittest
from pathlib import Path
import pandas as pd
from strategy_engine_range_manipulation_paper import RangeManipulationPaper, find_recent_sweep_reentry, count_distinct_boundary_rejections, detect_range_breakout_candidate, detect_true_consolidation_range, find_recent_validated_range

def execution(symbol, side, notional, reference):
    assert side == "BUY" or side == "SELL"
    return {"fill_price": reference, "fee_rate": 0.0}

class RangeManipPaperTests(unittest.TestCase):
    def make_engine(self):
        self.tmp=tempfile.TemporaryDirectory()
        return RangeManipulationPaper(Path(self.tmp.name)/"state.json", on_save=None)

    def frame(self, price):
        return pd.DataFrame([{"time":i,"open":price,"high":price+1,"low":price-1,"close":price,"volume":10} for i in range(30)])


    def test_shadow_detector_accepts_genuine_sideways_range(self):
        closes=[101.8,102.5,102.8,102.2,101.4,100.9,101.4,102.2,102.6]
        rows=[]
        for cycle in range(4):
            for j,close in enumerate(closes):
                high=103.8 if j==2 else close+0.5
                low=100.0 if j==5 else close-0.5
                rows.append({"time":(cycle*len(closes)+j)*300000,"open":close-0.1,
                             "high":high,"low":low,"close":close,"volume":10})
        result=detect_true_consolidation_range(pd.DataFrame(rows))
        self.assertTrue(result["valid"], str(result))
        self.assertAlmostEqual(result["high"],103.5)
        self.assertAlmostEqual(result["low"],100.0)
        self.assertGreaterEqual(result["upper_rejections"],2)
        self.assertGreaterEqual(result["lower_rejections"],2)
        self.assertGreaterEqual(result["alternating_swings"],3)

    def test_shadow_detector_rejects_directional_pause_and_levels_without_swings(self):
        rows=[]
        for i in range(36):
            close=100.0+i*0.12
            rows.append({"time":i*300000,"open":close-0.05,"high":close+0.5,
                         "low":close-0.5,"close":close,"volume":10})
        result=detect_true_consolidation_range(pd.DataFrame(rows))
        self.assertFalse(result["valid"])
        self.assertTrue(
            {"BOUNDARIES_NOT_HORIZONTAL","INSUFFICIENT_ALTERNATING_SWINGS",
             "CLOSES_NOT_CONFINED_TO_RANGE"}.intersection(result["rejection_reasons"]),
            result
        )

    def test_detects_strict_bullish_range_breakout_as_shadow_candidate(self):
        rows=pd.DataFrame([
            {"open":59.0,"high":59.2,"low":58.9,"close":59.1},
            {"open":59.1,"high":59.3,"low":59.0,"close":59.2},
            {"open":59.2,"high":59.4,"low":59.1,"close":59.3},
            {"open":59.4,"high":60.0,"low":59.35,"close":59.95},
        ])
        candidate=detect_range_breakout_candidate(rows,59.5,58.8)
        self.assertIsNotNone(candidate)
        self.assertAlmostEqual(candidate["entry_reference"],59.95)
        self.assertGreater(candidate["risk_pct"],0)

    def test_rejects_weak_or_unconfirmed_range_breakout(self):
        rows=pd.DataFrame([
            {"open":59.0,"high":59.2,"low":58.9,"close":59.1},
            {"open":59.1,"high":59.3,"low":59.0,"close":59.2},
            {"open":59.2,"high":59.4,"low":59.1,"close":59.3},
            {"open":59.4,"high":59.8,"low":59.3,"close":59.55},
        ])
        self.assertIsNone(detect_range_breakout_candidate(rows,59.5,58.8))

    def test_directional_base_is_rejected_as_not_a_consolidation(self):
        e=self.make_engine()
        rows=[]
        # Directional drift across a broad envelope, despite acceptable envelope width.
        for i in range(20):
            close=100+i*0.10
            rows.append({"time":i,"open":close,"high":close+0.8,"low":close-0.8,"close":close,"volume":10})
        rows.extend([{"time":i,"open":102,"high":103,"low":101,"close":102,"volume":10} for i in range(20,26)])
        e.process_symbol("XRP",pd.DataFrame(rows),102,25,execution)
        diag=e.load()["diagnostics"].get("XRP")
        self.assertIsNotNone(diag)
        self.assertFalse(diag["range_quality"]["quality_pass"])
        self.assertIn("RANGE_DIRECTIONAL_DRIFT_TOO_HIGH",diag["range_quality_reasons"])
        self.assertIn("RANGE_DIRECTIONAL_DRIFT_TOO_HIGH",diag["range_filter_audit"]["failed_checks"])
        self.assertGreater(diag["range_filter_audit"]["measurements"]["normalized_close_drift"],0.40)
        self.assertEqual(diag["status"],"NO_SETUP")
        trace=e.load()["decision_trace_by_symbol"]["XRP"]
        self.assertEqual(trace[-1]["event"],"RANGE_REJECTED")
        self.assertIn("RANGE_DIRECTIONAL_DRIFT_TOO_HIGH",trace[-1]["rejection_reasons"])
        self.assertIn("candle",trace[-1])
        self.tmp.cleanup()

    def test_retained_range_watch_has_nonzero_progress_score(self):
        e=self.make_engine()
        s=e.load()
        s["range_history"]=[{"id":"XRP:retained","symbol":"XRP","status":"RECENT","validated":True,"high":103.0,"low":99.0,"poc":101.0,"last_seen_eval":25}]
        rows=[]
        for i in range(20):
            close=100+i*0.10
            rows.append({"time":i,"open":close,"high":close+0.8,"low":close-0.8,"close":close,"volume":10})
        rows.extend([{"time":i,"open":102,"high":103,"low":101,"close":102,"volume":10} for i in range(20,26)])
        e.process_symbol("XRP",pd.DataFrame(rows),102,25,execution)
        diag=e.load()["diagnostics"]["XRP"]
        self.assertEqual(diag["long_trigger_stage"],"WAITING_FOR_SWEEP_RECLAIM")
        self.assertEqual(diag["long_trigger_score_pct"],15)
        self.assertEqual(diag["retained_range_watch"]["poc"],101.0)
        self.tmp.cleanup()

    def test_diagnostic_records_no_setup_reasons(self):
        e=self.make_engine()
        df=self.frame(100)
        e.process_symbol("BTC",df,100,1,execution)
        diag=e.load()["diagnostics"].get("BTC")
        self.assertIsNotNone(diag)
        self.assertIn("status",diag)
        self.tmp.cleanup()

    def test_recent_validated_range_remains_eligible_for_sweep_reclaim(self):
        history=[{"id":"SOL:range","symbol":"SOL","status":"RECENT","validated":True,
                  "high":59.4,"low":57.2,"poc":58.1,"last_seen_eval":10_000_000}]
        found=find_recent_validated_range(history,"SOL",10_000_000+6*300000)
        self.assertIsNotNone(found)
        self.assertEqual(found["id"],"SOL:range")

    def test_expired_or_unvalidated_range_is_not_reused(self):
        history=[
            {"id":"old","symbol":"SOL","status":"RECENT","validated":True,
             "high":59.4,"low":57.2,"poc":58.1,"last_seen_eval":1_000_000},
            {"id":"unvalidated","symbol":"SOL","status":"RECENT","validated":False,
             "high":59.4,"low":57.2,"poc":58.1,"last_seen_eval":10_000_000},
        ]
        self.assertIsNone(find_recent_validated_range(history,"SOL",10_000_000))

    def test_detects_sweep_that_reclaims_on_a_later_candle(self):
        rows=pd.DataFrame([
            {"time":1,"open":100.1,"high":100.3,"low":99.7,"close":99.8,"volume":10},
            {"time":2,"open":99.8,"high":100.2,"low":99.6,"close":100.1,"volume":10},
            {"time":3,"open":100.1,"high":100.4,"low":99.9,"close":100.2,"volume":10},
        ])
        result=find_recent_sweep_reentry(rows,100.0,0.1)
        self.assertIsNotNone(result)
        sweep,reclaim=result
        self.assertEqual(sweep["time"],1)
        self.assertEqual(reclaim["time"],2)

    def test_does_not_accept_sweep_without_later_reclaim(self):
        rows=pd.DataFrame([
            {"time":1,"open":100.1,"high":100.3,"low":99.7,"close":99.8,"volume":10},
            {"time":2,"open":99.8,"high":99.9,"low":99.5,"close":99.7,"volume":10},
        ])
        self.assertIsNone(find_recent_sweep_reentry(rows,100.0,0.1))

    def test_counts_two_separate_upper_rejections(self):
        rows=pd.DataFrame([
            {"high":101.2,"low":100.5,"close":100.7},
            {"high":101.1,"low":100.4,"close":100.6},
            {"high":100.8,"low":100.2,"close":100.4},
            {"high":100.9,"low":100.3,"close":100.5},
            {"high":101.2,"low":100.5,"close":100.7},
        ])
        self.assertEqual(count_distinct_boundary_rejections(rows,101.0,0.1,"upper",4),2)

    def test_consecutive_candles_in_one_reaction_count_once(self):
        rows=pd.DataFrame([
            {"high":101.2,"low":100.5,"close":100.7},
            {"high":101.1,"low":100.4,"close":100.6},
            {"high":101.2,"low":100.5,"close":100.7},
        ])
        self.assertEqual(count_distinct_boundary_rejections(rows,101.0,0.1,"upper",4),1)

    def test_counts_two_separate_lower_rejections(self):
        rows=pd.DataFrame([
            {"high":100.5,"low":98.8,"close":99.3},
            {"high":100.6,"low":99.2,"close":99.5},
            {"high":100.8,"low":99.4,"close":99.8},
            {"high":100.7,"low":99.3,"close":99.6},
            {"high":100.5,"low":98.8,"close":99.3},
        ])
        self.assertEqual(count_distinct_boundary_rejections(rows,99.0,0.1,"lower",4),2)

    def test_rejected_range_is_traced_without_opening_position(self):
        e=self.make_engine()
        rows=[]
        for i in range(20):
            rows.append({"time":i*300000,"open":101,"high":104,"low":99,"close":101,"volume":10})
        rows.extend([
            {"time":6000000,"open":101,"high":102,"low":98.6,"close":100,"volume":12},
            {"time":6300000,"open":100,"high":102,"low":99.2,"close":101,"volume":12},
            {"time":6600000,"open":100,"high":102,"low":99.5,"close":101,"volume":12},
            {"time":6900000,"open":100,"high":102,"low":99.5,"close":101,"volume":12},
            {"time":7200000,"open":100,"high":102,"low":99.5,"close":101,"volume":12},
            {"time":7500000,"open":100,"high":102,"low":99.5,"close":101,"volume":12},
        ])
        e.process_symbol("SOL",pd.DataFrame(rows),101,7500000,execution)
        self.assertEqual(len(e.load()["positions"]),0,"must not buy without sequential POC cross, retest and later confirmation")
        diag=e.load()["diagnostics"].get("SOL")
        self.assertIsNotNone(diag)
        self.assertNotEqual(diag.get("setup_stage"),"CONFIRMED")
        trace=e.load()["decision_trace_by_symbol"]["SOL"]
        self.assertTrue(trace)
        self.assertEqual(trace[-1]["event"],"RANGE_REJECTED")
        self.assertEqual(trace[-1]["stage"],"RANGE_FILTER")
        self.assertIn("RANGE_DIRECTIONAL_DRIFT_TOO_HIGH",trace[-1]["rejection_reasons"])
        self.assertIn("candle",trace[-1])
        self.assertIn("range",trace[-1])
        self.tmp.cleanup()


    def test_chart_ranges_are_time_bounded_and_not_merged_across_distant_episodes(self):
        from strategy_engine_range_manipulation_paper import consolidate_chart_ranges
        ranges=[
            {"start":0,"end":200*300,"high":103.0,"low":99.0,"samples":5},
            {"start":20*300,"end":50*300,"high":103.1,"low":99.1,"samples":2},
            {"start":80*300,"end":260*300,"high":103.0,"low":99.0,"samples":3},
        ]
        result=consolidate_chart_ranges(ranges)
        self.assertEqual(len(result),2)
        self.assertEqual(result[0]["end"],60*300)
        self.assertEqual(result[0]["samples"],7)
        self.assertEqual(result[1]["start"],80*300)
        self.assertLessEqual(result[1]["end"]-result[1]["start"],60*300)

    def test_range_history_starts_new_episode_after_60_candles_even_if_levels_overlap(self):
        e=self.make_engine();s=e.load()
        first=pd.DataFrame([{"time":i*300000,"high":103.0,"low":99.0} for i in range(20)])
        e.record_range(s,"SOL",first,103.0,99.0,20*300000)
        old_id=s["range_history"][0]["id"]
        # Same price envelope, but more than 60 candles after the original episode began.
        later_start=61*300000
        later=pd.DataFrame([{"time":later_start+i*300000,"high":103.0,"low":99.0} for i in range(20)])
        e.record_range(s,"SOL",later,103.0,99.0,later_start+20*300000)
        self.assertEqual(len(s["range_history"]),2)
        self.assertEqual(s["range_history"][0]["id"],old_id)
        self.assertEqual(s["range_history"][0]["status"],"RECENT")
        self.assertEqual(s["range_history"][1]["status"],"ACTIVE")
        self.assertNotEqual(s["range_history"][1]["id"],old_id)
        self.tmp.cleanup()

    def test_range_history_coalesces_overlapping_windows_and_starts_new_on_break(self):
        e=self.make_engine();s=e.load()
        first=pd.DataFrame([{"time":i*300000,"high":103.0,"low":99.0} for i in range(20)])
        e.record_range(s,"SOL",first,103.0,99.0,20*300000)
        shifted=pd.DataFrame([{"time":(i+1)*300000,"high":103.2,"low":98.8} for i in range(20)])
        e.record_range(s,"SOL",shifted,103.2,98.8,21*300000)
        self.assertEqual(len(s["range_history"]),1)
        self.assertEqual(s["range_history"][0]["samples"],2)
        separated=pd.DataFrame([{"time":(i+2)*300000,"high":110.0,"low":106.0} for i in range(20)])
        e.record_range(s,"SOL",separated,110.0,106.0,22*300000)
        self.assertEqual(len(s["range_history"]),2)
        self.assertEqual(s["range_history"][0]["status"],"RECENT")
        self.assertEqual(s["range_history"][1]["status"],"ACTIVE")
        self.tmp.cleanup()

    def test_stop_first_when_closed_candle_touches_stop_and_target(self):
        e=self.make_engine();s=e.load()
        s["positions"]=[{"symbol":"BTC","side":"LONG","entry_price":100,"qty":1,"notional":100,"entry_fee":0,"fee_rate":0,"stop":95,"target":105,"current_price":100}]
        df=self.frame(100)
        df.loc[df.index[-1],["time","open","high","low","close","volume"]]=[123,100,106,94,101,10]
        e.process_symbol("BTC",df,999,123,execution)
        self.assertEqual(len(e.load()["positions"]),0)
        self.assertEqual(e.load()["trades"][-1]["exit_reason"],"STOP")
        self.assertEqual(e.load()["trades"][-1]["exit_price"],95)
        self.tmp.cleanup()

    def test_snapshot_profit_factor_is_json_safe_without_losses(self):
        e=self.make_engine()
        s=e.load()
        s["trades"]=[{"net_pnl":1.5}]
        snapshot=e.snapshot()
        self.assertIsNone(snapshot["profit_factor"])
        import json
        encoded=json.dumps(snapshot,allow_nan=False)
        self.assertIn('"profit_factor": null',encoded)
        self.tmp.cleanup()

    def test_snapshot_profit_factor_is_zero_without_wins_or_losses(self):
        e=self.make_engine()
        snapshot=e.snapshot()
        self.assertEqual(snapshot["profit_factor"],0.0)
        import json
        json.dumps(snapshot,allow_nan=False)
        self.tmp.cleanup()

    def test_candidate_range_accepts_early_observation_without_authorizing_entry(self):
        from strategy_engine_range_manipulation_paper import assess_range_candidate
        result=assess_range_candidate({"width_pct":2.9371,"inside_close_ratio":1.0,"upper_rejections":1,"lower_rejections":2,"normalized_drift":0.7171,"alternating_swings":1,"upper_zone_visits":1,"lower_zone_visits":1})
        self.assertTrue(result["valid"])
        self.assertEqual(result["rejection_reasons"],[])

    def test_candidate_range_rejects_missing_boundary_reaction(self):
        from strategy_engine_range_manipulation_paper import assess_range_candidate
        result=assess_range_candidate({"width_pct":2.0,"inside_close_ratio":0.95,"upper_rejections":0,"lower_rejections":2,"normalized_drift":0.2,"alternating_swings":2,"upper_zone_visits":1,"lower_zone_visits":2})
        self.assertFalse(result["valid"])
        self.assertIn("UPPER_BOUNDARY_NOT_TOUCHED",result["rejection_reasons"])


    def test_minimum_reward_risk_ratio_sets_target_at_least_two_r(self):
        from strategy_engine_range_manipulation_paper import MIN_REWARD_RISK_RATIO
        entry=100.0
        stop=98.0
        range_high=101.0
        risk=entry-stop
        target=max(range_high,entry+MIN_REWARD_RISK_RATIO*risk)
        self.assertEqual(MIN_REWARD_RISK_RATIO,2.0)
        self.assertEqual(target,104.0)
        self.assertGreaterEqual((target-entry)/risk,2.0)

    def test_minimum_two_r_is_recalculated_after_worse_execution_fill(self):
        from strategy_engine_range_manipulation_paper import enforce_minimum_reward_risk_target
        stop=98.0
        reference_entry=100.0
        prefill_target=enforce_minimum_reward_risk_target(reference_entry,stop,101.0)
        executed_fill=101.0
        final_target=enforce_minimum_reward_risk_target(executed_fill,stop,prefill_target)
        self.assertEqual(prefill_target,104.0)
        self.assertEqual(final_target,107.0)
        self.assertGreaterEqual((final_target-executed_fill)/(executed_fill-stop),2.0)

    def test_minimum_two_r_never_lowers_existing_target(self):
        from strategy_engine_range_manipulation_paper import enforce_minimum_reward_risk_target
        target=enforce_minimum_reward_risk_target(100.0,98.0,110.0)
        self.assertEqual(target,110.0)

    def test_minimum_two_r_rejects_invalid_executed_stop(self):
        from strategy_engine_range_manipulation_paper import enforce_minimum_reward_risk_target
        self.assertIsNone(enforce_minimum_reward_risk_target(98.0,98.0,104.0))

    def test_long_stop(self):
        e=self.make_engine();s=e.load()
        s["positions"]=[{"symbol":"BTC","side":"LONG","entry_price":100,"qty":1,"notional":100,"entry_fee":0,"fee_rate":0,"stop":95,"target":105,"current_price":100}]
        e.process_symbol("BTC",self.frame(94),94,1,execution)
        self.assertEqual(len(e.load()["positions"]),0)
        self.assertEqual(e.load()["trades"][-1]["exit_reason"],"STOP")
        self.tmp.cleanup()

    def test_long_target(self):
        e=self.make_engine();s=e.load()
        s["positions"]=[{"symbol":"BTC","side":"LONG","entry_price":100,"qty":1,"notional":100,"entry_fee":0,"fee_rate":0,"stop":95,"target":105,"current_price":100}]
        e.process_symbol("BTC",self.frame(106),106,1,execution)
        self.assertEqual(len(e.load()["positions"]),0)
        self.assertEqual(e.load()["trades"][-1]["exit_reason"],"TARGET")
        self.tmp.cleanup()

if __name__=="__main__":unittest.main()
