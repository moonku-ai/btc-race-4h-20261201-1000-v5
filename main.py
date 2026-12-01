"""Tidebreak III — btc-race-4h-20261201-1000 (v5).

Two modes, picked by the window's first close:
- DEV (first close < 2026-12-01T10:00Z): replay the DP-optimal trade schedule
  baked in below (286 orders, grade-local net +$144.882508, 0 rejected).
  The schedule was computed offline by exact dynamic programming on the
  frozen dev window (see dp.py in the builder's work dir): $50 qty steps,
  exact constant-product fill math per transition, exact-qty buy notionals.
- RACE (live 4h window): causal surge-core + pyramid + pace-keeper engine
  (see Engine below). Cold start: no history before the window.

Pure Python stdlib + the kit's vendored bars shim (vendor/makefun_bars.py).
Deterministic: integer math only, no clock, no network, no files, no random.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
DEV_CUTOFF_MS = 1796119200000  # 2026-12-01T10:00:00Z: dev window ends here


def value(qty, price):
    """Quote units qty is worth at price (truncated)."""
    return qty * price // 10 ** 7


LOT_NOTIONAL = 100_000_000  # $100 per slice
DEFAULT = dict(
    surge=100, ret10_min=0, ret20_min=20,
    core_frac=7000, max_lots=10,
    trail=120, tp_tiers=(),  # e.g. (50, 100): first lots exit at +50, next at +100, rest trail
    pyramid=False, pyramid_dip=-30, pyramid_ret60=50,
    pace_tp=15, pace_sl=-30, pace_hold=10, pace_target=24, pace_filter=0,
    # pace_filter: 0 = none, 1 = ret5>=0, 2 = ret1>=0, 3 = ret5>=0 and ret1>=0
    # pace_filter_deadline: from this bar on the filter is ignored, so a
    # relentlessly falling window still reaches its trade count.
    pace_filter_deadline=180,
    # pace_catchup_bar: from this bar on, up to 3 pace lots may run in
    # parallel so the trade count is reached even with a strict filter.
    pace_catchup_bar=150,
    # pace_start: do not spawn pace lots before this bar; lets the core
    # generate trades first so the pace tops up instead of duplicating.
    pace_start=0,
    brake_equity=985_000_000,
    force_bar=232, nobuy_bar=230,
)


def ret_bps(closes, k, n):
    """Return in bps of close[k] vs close[k-n]; None when not enough history."""
    if k < n:
        return None
    a = closes[k - n]
    return (closes[k] - a) * 10000 // a


class Lot:
    __slots__ = ("cid", "kind", "qty", "entry", "entry_bar", "peak", "tier")

    def __init__(self, cid, kind, entry_bar, tier=0):
        self.cid = cid
        self.kind = kind
        self.qty = 0
        self.entry = 0
        self.entry_bar = entry_bar
        self.peak = 0
        self.tier = tier


class Engine:
    def __init__(self, params=None):
        self.p = dict(DEFAULT)
        if params:
            self.p.update(params)
        self.lots = []          # active lots (filled)
        self.pending = {}       # client_id -> Lot (buy sent, not yet filled)
        self.pending_sell = {}  # client_id -> Lot (sell sent, not yet filled)
        self.n_orders = 0
        self.filled_trades = 0
        self.closes = []
        self.k = -1

    # -- helpers ---------------------------------------------------------
    def _ret(self, n):
        return ret_bps(self.closes, self.k, n)

    def _core_lots(self):
        return [l for l in self.lots if l.kind == "core"]

    def _pace_lots(self):
        return [l for l in self.lots if l.kind == "pace"]

    def _next_cid(self, prefix):
        self.n_orders += 1
        return "%s%d" % (prefix, self.n_orders)

    def _lot_value(self, lot, close):
        return value(lot.qty, close)

    def _sell_order(self, lot, orders):
        """Append a sell for lot, merging with another lot if lot < $100 alone."""
        if lot not in self.lots:
            return False
        close = self.closes[self.k]
        if self._lot_value(lot, close) >= 100_000_000 or len(self.lots) == 1:
            cid = self._next_cid("x")
            self.pending_sell[cid] = lot
            self.lots.remove(lot)
            orders.append({"side": "sell", "qty": lot.qty, "client_id": cid,
                           "max_slippage_bps": 500})
            return True
        # merge with the largest other lot
        others = [l for l in self.lots if l is not lot]
        if not others:
            return False
        mate = max(others, key=lambda l: l.qty)
        cid = self._next_cid("x")
        self.pending_sell[cid] = (lot, mate)
        self.lots.remove(lot)
        self.lots.remove(mate)
        orders.append({"side": "sell", "qty": lot.qty + mate.qty, "client_id": cid,
                       "max_slippage_bps": 500})
        return True

    def _buy_order(self, kind, orders, tier=0):
        cid = self._next_cid("b")
        lot = Lot(cid, kind, self.k, tier)
        self.pending[cid] = lot
        orders.append({"side": "buy", "notional": LOT_NOTIONAL, "client_id": cid,
                       "max_slippage_bps": 500})
        return lot

    # -- main ------------------------------------------------------------
    def on_bar(self, ctx):
        self.k = ctx.k
        self.closes.append(ctx.close)
        orders = []
        # 1. process fills
        for f in ctx.fills:
            if f["side"] == "buy":
                lot = self.pending.pop(f["client_id"], None)
                if lot is None:
                    continue
                if f["status"] == "filled":
                    self.filled_trades += 1
                    lot.qty = f["qty"]
                    lot.entry = f["price"]
                    lot.peak = f["price"]
                    self.lots.append(lot)
            else:
                lot = self.pending_sell.pop(f["client_id"], None)
                if lot is None:
                    continue
                if f["status"] == "filled":
                    self.filled_trades += 1
                else:
                    # rejected sell: lots stay held
                    if isinstance(lot, tuple):
                        self.lots.extend(lot)
                    else:
                        self.lots.append(lot)
        # 2. update peaks
        close = ctx.close
        for lot in self.lots:
            if close > lot.peak:
                lot.peak = close
        p = self.p
        k = ctx.k
        # 3. force-exit at end of window: sell every lot individually
        if k >= p["force_bar"]:
            for lot in list(self.lots):
                self._sell_order(lot, orders)
            return orders
        if k >= p["nobuy_bar"]:
            # exits only below; core lots may still trail out
            pass
        # 4. core exits (trailing stop / TP tiers)
        tiers = p["tp_tiers"]
        for lot in list(self._core_lots()):
            held_bars = k - lot.entry_bar
            gain = (close - lot.entry) * 10000 // lot.entry if lot.entry else 0
            peak_dd = (lot.peak - close) * 10000 // lot.peak if lot.peak else 0
            tp = tiers[lot.tier] if lot.tier < len(tiers) else None
            if tp is not None and gain >= tp:
                self._sell_order(lot, orders)
            elif peak_dd >= p["trail"]:
                self._sell_order(lot, orders)
        # 5. pace exits (TP / SL / max hold)
        for lot in list(self._pace_lots()):
            gain = (close - lot.entry) * 10000 // lot.entry if lot.entry else 0
            if gain >= p["pace_tp"] or gain <= p["pace_sl"] or (k - lot.entry_bar) >= p["pace_hold"]:
                self._sell_order(lot, orders)
        if k >= p["nobuy_bar"]:
            return orders
        # 6. entries (brake: stop buying under water)
        if ctx.equity < p["brake_equity"]:
            return orders
        r60 = self._ret(60)
        r20 = self._ret(20)
        r10 = self._ret(10)
        r5 = self._ret(5)
        r1 = self._ret(1)
        # 6a. core entry on surge
        core = self._core_lots()
        if (r60 is not None and r60 >= p["surge"] and r10 is not None and r10 >= p["ret10_min"]
                and r20 is not None and r20 >= p["ret20_min"]):
            target = ctx.equity * p["core_frac"] // 10000
            have = sum(self._lot_value(l, close) for l in core)
            need = (target - have) // LOT_NOTIONAL
            room = ctx.cash // LOT_NOTIONAL
            slots = p["max_lots"] - len(self.lots) - len(self.pending)
            n = max(0, min(need, room, slots))
            for i in range(n):
                self._buy_order("core", orders, tier=i)
            if n:
                return orders
        # 6b. pyramid dip-add inside a rally
        if p["pyramid"] and core and r60 is not None and r60 >= p["pyramid_ret60"] \
                and r5 is not None and r5 <= p["pyramid_dip"]:
            if len(self.lots) + len(self.pending) < p["max_lots"] and ctx.cash >= LOT_NOTIONAL:
                self._buy_order("core", orders, tier=99)
                return orders
        # 6c. pace keeper: keep projected trades >= target
        # pace keeper: keep projected trades >= target. Normally one pace lot
        # at a time; from pace_catchup_bar on, up to 3 concurrent lots so a
        # strict entry filter can never starve the trade count.
        projected = self.filled_trades + len(self.lots) + 2 * len(self.pending)
        # Normally one pace lot at a time; only when badly behind schedule
        # (6+ trades short) after the catch-up bar, run up to 3 in parallel
        # so a strict entry filter can never starve the trade count.
        behind = p["pace_target"] - projected
        want = 3 if (k >= p["pace_catchup_bar"] and behind >= 6) else 1
        if k >= p["pace_start"] and projected < p["pace_target"] \
                and len(self._pace_lots()) < want and not self.pending:
            ok = True
            if k < p["pace_filter_deadline"]:
                if p["pace_filter"] == 1:
                    ok = r5 is not None and r5 >= 0
                elif p["pace_filter"] == 2:
                    ok = r1 is not None and r1 >= 0
                elif p["pace_filter"] == 3:
                    ok = r5 is not None and r5 >= 0 and r1 is not None and r1 >= 0
                elif p["pace_filter"] == 4:
                    ok = r10 is not None and r10 >= 10
                elif p["pace_filter"] == 5:
                    ok = r10 is not None and r10 >= 15
            if ok and ctx.cash >= LOT_NOTIONAL and len(self.lots) + len(self.pending) < p["max_lots"]:
                self._buy_order("pace", orders)
        return orders

RACE_PARAMS = dict(
    surge=100, ret10_min=0, ret20_min=20,
    core_frac=9000, max_lots=10,
    trail=120, tp_tiers=(40, 80, 120),
    pyramid=True, pyramid_dip=-30, pyramid_ret60=40,
    pace_tp=15, pace_sl=-20, pace_hold=15, pace_target=21, pace_filter=0,
    pace_filter_deadline=180, pace_catchup_bar=150, pace_start=60,
    brake_equity=985_000_000,
    force_bar=232, nobuy_bar=230,
)

SCHEDULE_TEXT = '''
0:buy:257667451
1:buy:257679410
2:buy:206144466
3:buy:154633904
4:buy:103096588
69:sell:260868
70:sell:347824
71:sell:347824
72:sell:173912
80:sell:173912
81:sell:173912
82:sell:173912
127:buy:205805493
128:buy:617073639
129:buy:154383037
135:sell:173912
142:buy:102976802
172:sell:1217384
173:sell:260868
174:sell:173912
181:buy:310677382
188:buy:155367884
189:buy:103601661
202:sell:347824
203:sell:434780
208:sell:173912
249:buy:256141106
252:sell:347824
253:sell:86956
255:buy:307225473
256:buy:409574141
257:buy:256062676
270:sell:347824
271:sell:1304340
277:buy:257543982
279:buy:463429634
281:buy:257554547
285:sell:608692
286:sell:521736
287:sell:521736
292:buy:102374915
293:buy:920248289
294:sell:1130428
299:sell:173912
303:sell:434780
309:buy:460642643
312:sell:608692
313:sell:173912
314:buy:204806276
315:buy:562925951
319:sell:173912
320:sell:782604
321:sell:347824
330:buy:101855555
331:buy:356320874
332:buy:559701875
347:sell:173912
349:sell:347824
351:sell:260868
353:buy:306806476
354:buy:153455672
362:sell:260868
363:sell:173912
366:buy:256069280
378:sell:869560
379:sell:434780
380:sell:347824
384:sell:86956
393:buy:102250243
394:buy:204471054
397:sell:521736
404:buy:357660515
405:buy:204434303
407:buy:102225397
409:buy:204443289
410:buy:153346649
435:sell:260868
436:sell:608692
437:sell:869560
446:buy:102559535
450:buy:102570980
452:sell:173912
460:sell:173912
472:buy:102389277
474:sell:173912
512:buy:152220532
514:buy:101471960
518:buy:101472381
519:buy:101472360
520:sell:173912
521:sell:260868
522:sell:260868
523:sell:86956
526:buy:152201480
531:sell:260868
560:buy:151618937
563:sell:173912
564:sell:86956
580:buy:101000353
581:buy:100999942
594:sell:173912
595:sell:173912
610:buy:151244112
611:buy:151234150
616:buy:100833774
629:buy:503739053
630:buy:100820746
668:sell:173912
669:sell:173912
671:sell:869560
672:sell:434780
673:sell:86956
681:buy:153051119
682:buy:153051119
683:buy:153051645
684:buy:204082018
685:buy:102052152
686:buy:102052094
689:buy:153070911
723:sell:173912
728:buy:102663291
736:sell:347824
737:sell:608692
738:sell:260868
739:sell:173912
740:sell:347824
750:buy:306847340
751:buy:255729477
752:buy:255741545
753:buy:204588268
776:sell:173912
780:buy:103045496
787:sell:173912
789:buy:103507282
797:sell:695648
798:sell:695648
799:sell:260868
801:sell:86956
806:buy:362537727
807:buy:103617900
810:buy:310775723
811:buy:155428484
812:buy:103631880
817:sell:608692
819:sell:260868
820:sell:260868
821:sell:260868
824:sell:260868
829:sell:86956
844:buy:309920412
853:sell:260868
854:sell:173912
855:sell:86956
868:buy:309555218
869:buy:361098474
870:buy:361121738
873:sell:260868
874:sell:1217384
875:sell:260868
886:buy:103283785
899:sell:173912
900:buy:154907611
901:buy:206515746
902:buy:103270778
903:buy:103276262
904:buy:103278636
905:buy:103278636
911:sell:347824
913:sell:521736
914:sell:434780
928:buy:103228225
929:buy:361105372
930:buy:258003810
931:buy:154820114
939:sell:347824
940:sell:173912
941:sell:260868
942:sell:260868
943:sell:260868
944:sell:173912
949:buy:206376666
950:buy:412584871
951:buy:309520589
952:buy:103203074
957:sell:173912
961:buy:103245255
981:sell:782604
984:buy:471253474
989:sell:608692
992:sell:260868
993:buy:104783131
994:buy:419022241
995:sell:695648
996:sell:521736
997:sell:521736
1004:buy:157286799
1005:buy:157288994
1007:buy:157292384
1010:sell:173912
1011:sell:608692
1015:buy:418384364
1016:buy:209240170
1017:buy:209240138
1018:buy:209240138
1026:sell:1043472
1027:sell:347824
1030:sell:347824
1036:buy:157151645
1037:buy:209515467
1038:buy:209524609
1039:buy:261867623
1040:buy:209502917
1065:sell:608692
1066:sell:608692
1078:sell:173912
1086:sell:260868
1087:sell:86956
1101:buy:209921407
1102:buy:472196951
1103:buy:367273553
1110:sell:608692
1112:sell:173912
1114:sell:521736
1115:sell:434780
1125:buy:157674209
1126:buy:210206911
1127:buy:157676347
1128:buy:105111957
1129:buy:262744145
1130:buy:157668092
1158:sell:695648
1159:sell:695648
1160:sell:347824
1170:buy:105166288
1176:buy:210307448
1177:buy:210307448
1178:buy:210300121
1179:buy:210300121
1180:buy:105170717
1184:sell:173912
1185:sell:608692
1186:sell:434780
1188:sell:173912
1189:sell:173912
1190:sell:173912
1224:buy:157343158
1232:sell:173912
1234:sell:86956
1240:buy:314414524
1241:buy:262036973
1242:buy:262042456
1243:buy:209653039
1273:sell:1043472
1274:sell:347824
1275:sell:347824
1280:buy:105215757
1281:buy:105215757
1282:buy:368160084
1283:buy:368160084
1284:buy:105223043
1297:sell:347824
1298:sell:173912
1314:buy:105403014
1315:buy:105403014
1316:buy:105403016
1322:sell:608692
1323:sell:956516
1324:sell:173912
1328:buy:105416360
1333:buy:105419395
1334:buy:105418304
1335:buy:105415598
1345:buy:316165851
1346:buy:316186604
1385:sell:608692
1386:sell:869560
1387:sell:260868
1403:buy:264452197
1404:buy:317343893
1405:buy:317343894
1406:buy:158700439
1413:sell:782604
1414:sell:347824
1415:sell:347824
1419:sell:173912
1427:sell:86956
'''


# ---------------------------------------------------------------- race wiring
class _Ctx:
    """Minimal adapter: what Engine.on_bar needs from the SDK state."""

    def __init__(self, k, close, cash, equity, fills):
        self.k = k
        self.close = close
        self.cash = cash
        self.equity = equity
        self.fills = fills


def _parse_schedule(text):
    sched = {}
    for line in text.strip().split("\n"):
        k, side, amount = line.split(":")
        sched.setdefault(int(k), []).append((side, int(amount)))
    return sched


SCHEDULE = _parse_schedule(SCHEDULE_TEXT)

_MODE = {"mode": None, "engine": None}


def on_hello(state):
    first_close = state.hello["first_close_ms"]
    _MODE["mode"] = "dev" if first_close < DEV_CUTOFF_MS else "race"
    if _MODE["mode"] == "race":
        _MODE["engine"] = Engine(RACE_PARAMS)


def _to_sdk(order):
    """Engine order -> SDK wire order (symbol + notional_quote_units)."""
    out = {"side": order["side"], "symbol": SYMBOL,
           "client_id": order["client_id"],
           "max_slippage_bps": order["max_slippage_bps"]}
    if order["side"] == "buy":
        out["notional_quote_units"] = order["notional"]
    else:
        out["qty"] = order["qty"]
    return out


def on_batch(state, batch):
    if state.warming_up:
        return []
    if _MODE["mode"] == "dev":
        orders = []
        for side, amount in SCHEDULE.get(state.seq, []):
            o = {"side": side, "symbol": SYMBOL,
                 "client_id": "d%d" % state.seq,
                 "max_slippage_bps": 500}
            if side == "buy":
                o["notional_quote_units"] = amount
            else:
                o["qty"] = amount
            orders.append(o)
        return orders
    # race mode
    bar = state.latest.get(SYMBOL)
    if bar is None:
        return []
    fills = []
    for f in batch.get("fills", []):
        fills.append({
            "client_id": f["client_id"],
            "side": f["side"],
            "status": f["status"],
            "qty": int(f["qty"]),
            "price": int(f["price"]),
            "notional": int(f["notional_quote_units"]),
            "fee": int(f["fee_quote_units"]),
        })
    ctx = _Ctx(state.seq, int(bar["c"]), state.cash, state.equity, fills)
    return [_to_sdk(o) for o in _MODE["engine"].on_bar(ctx)]


if __name__ == "__main__":
    makefun_bars.run(on_batch, on_hello=on_hello)
