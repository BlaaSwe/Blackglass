//! Matched-quantity execution comparison. The native next-open ledger owns the order
//! clock, legs and sizes. Repricing those legs is separate from changing the account path.
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::HashMap;

const MAX_WAIT_US: i64 = 5_000_000;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Request {
    instrument: String,
    fee_bps: f64,
    order_clock: Vec<Clock>,
    fills: Vec<Fill>,
    quote_windows: Vec<Window>,
}

// These fields are read directly from the existing orders ledger. Its full rows also
// contain unaffected economic/timing fields, which are intentionally allowed.
#[derive(Deserialize)]
struct Clock {
    source_open_ms: i64,
    decision_ms: i64,
    feature_max_available_ms: i64,
    eligible_from_ms: i64,
    fill_open_ms: Option<i64>,
    side: i8,
}

#[derive(Deserialize)]
struct Fill {
    order_decision_ms: Option<i64>,
    order_source_open_ms: Option<i64>,
    time_ms: i64,
    action: String,
    reason: String,
    side: i8,
    quantity: f64,
    fill_price: f64,
    reference_price: f64,
    fee: f64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Window {
    start_us: i64,
    end_us: i64,
    quotes: Vec<Quote>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Quote {
    time_us: i64,
    update_id: Option<u64>,
    bid: f64,
    bid_size: f64,
    ask: f64,
    ask_size: f64,
}

fn positive(v: f64) -> bool {
    v.is_finite() && v > 0.
}

fn validate_windows(windows: &[Window]) -> Result<(), String> {
    for (i, w) in windows.iter().enumerate() {
        if w.start_us < 0 || w.end_us <= w.start_us || (i > 0 && w.start_us < windows[i - 1].end_us)
        {
            return Err(format!(
                "Invalid or overlapping quote coverage at window {i}."
            ));
        }
        for (j, q) in w.quotes.iter().enumerate() {
            if !(w.start_us..w.end_us).contains(&q.time_us)
                || !positive(q.bid)
                || !positive(q.ask)
                || q.bid > q.ask
                || ![q.bid_size, q.ask_size]
                    .iter()
                    .all(|v| v.is_finite() && *v >= 0.)
            {
                return Err(format!("Invalid quote in window {i} at index {j}."));
            }
            if let Some(prev) = j.checked_sub(1).map(|p| &w.quotes[p]) {
                if prev.time_us > q.time_us
                    || (prev.time_us == q.time_us
                        && prev.update_id.zip(q.update_id).is_some_and(|(a, b)| a >= b))
                {
                    return Err(format!(
                        "Unordered or duplicate quote in window {i} at index {j}."
                    ));
                }
            }
        }
    }
    Ok(())
}

struct QuoteBook<'a> {
    windows: &'a [Window],
    // Both legs of a reversal can consume the same side of one published quote.
    consumed: HashMap<(usize, usize, bool), f64>,
}

impl QuoteBook<'_> {
    fn fill(
        &mut self,
        eligible_us: i64,
        buy: bool,
        qty: f64,
        fee_bps: f64,
    ) -> Result<Value, String> {
        let wi = self.windows.partition_point(|w| w.end_us <= eligible_us);
        let Some(w) = self.windows.get(wi).filter(|w| w.start_us <= eligible_us) else {
            return Ok(json!({"status":"outside_coverage"}));
        };
        // A decision and book publication at the same timestamp have no shared exchange
        // sequence. Require a later event even when the modeled order latency is zero.
        let qi = w.quotes.partition_point(|q| q.time_us <= eligible_us);
        let deadline = eligible_us + MAX_WAIT_US;
        let Some(q) = w.quotes.get(qi).filter(|q| q.time_us <= deadline) else {
            let reason = if w.end_us <= deadline {
                "coverage_ended"
            } else {
                "quote_timeout"
            };
            return Ok(json!({"status":reason}));
        };
        // A reliable exchange update ID orders multiple quote publications at one time.
        // Without it, their displayed prices and sizes cannot be assigned to a first book.
        let same_time = w.quotes[qi..].partition_point(|other| other.time_us == q.time_us);
        if same_time > 1
            && w.quotes[qi..qi + same_time]
                .iter()
                .any(|other| other.update_id.is_none())
        {
            return Ok(json!({"status":"ambiguous_quote_order","time_us":q.time_us}));
        }
        let (price, quoted_size) = if buy {
            (q.ask, q.ask_size)
        } else {
            (q.bid, q.bid_size)
        };
        let consumed = self.consumed.entry((wi, qi, buy)).or_default();
        let available = (quoted_size - *consumed).max(0.);
        let mut result = json!({"time_us":q.time_us,"update_id":q.update_id,"bid":q.bid,"ask":q.ask,
            "quoted_size":quoted_size,"available_size":available});
        if qty > available {
            result["status"] = json!("insufficient_size");
        } else {
            let fee = qty * price * fee_bps / 10_000.;
            if !fee.is_finite() {
                return Err("Nonfinite quote fee.".into());
            }
            *consumed += qty;
            result["status"] = json!("filled");
            result["price"] = json!(price);
            result["fee"] = json!(fee);
        }
        Ok(result)
    }
}

pub(super) fn compare(req: &Request) -> Result<Value, String> {
    if req.instrument != "BINANCE:USD-M:BTCUSDT" || !(0.0..10_000.).contains(&req.fee_bps) {
        return Err("Expected BINANCE:USD-M:BTCUSDT and a valid fee_bps.".into());
    }
    validate_windows(&req.quote_windows)?;
    let mut clock = HashMap::new();
    for (i, c) in req.order_clock.iter().enumerate() {
        if c.source_open_ms < 0
            || c.feature_max_available_ms < 0
            || c.source_open_ms
                .checked_add(3_600_000)
                .is_none_or(|close| c.decision_ms < close)
            || c.decision_ms < c.feature_max_available_ms
            || c.eligible_from_ms < c.decision_ms
            || c.eligible_from_ms > (i64::MAX - MAX_WAIT_US) / 1000
            || c.fill_open_ms.is_some_and(|open| open < c.eligible_from_ms)
            || !(-1..=1).contains(&c.side)
            || (i > 0
                && (req.order_clock[i - 1].decision_ms >= c.decision_ms
                    || req.order_clock[i - 1].source_open_ms >= c.source_open_ms))
        {
            return Err(format!("Invalid causal order clock at index {i}."));
        }
        clock.insert(c.decision_ms, c);
    }
    let mut book = QuoteBook {
        windows: &req.quote_windows,
        consumed: HashMap::new(),
    };
    let mut rows = Vec::new();
    let mut blocked_flip = None;
    for (leg_index, f) in req.fills.iter().enumerate() {
        if !matches!(
            f.reason.as_str(),
            "decision" | "decision_flat" | "decision_flip"
        ) {
            continue; // A protective exit, liquidation or end-of-fold close is not an issued signal.
        }
        let c = f
            .order_decision_ms
            .and_then(|ms| clock.get(&ms))
            .ok_or_else(|| {
                format!("Decision-driven fill {leg_index} is missing its original order clock.")
            })?;
        if !matches!(f.side, -1 | 1) {
            return Err(format!("Invalid native position side at leg {leg_index}."));
        }
        let entry = f.action == "entry" && f.reason == "decision" && f.side == c.side;
        let exit = f.action == "exit"
            && ((f.reason == "decision_flat" && c.side == 0)
                || (f.reason == "decision_flip" && c.side == -f.side));
        if !(entry || exit)
            || f.order_source_open_ms != Some(c.source_open_ms)
            || c.fill_open_ms != Some(f.time_ms)
            || !positive(f.quantity)
            || !positive(f.reference_price)
            || !positive(f.fill_price)
            || !f.fee.is_finite()
            || f.fee < 0.
        {
            return Err(format!(
                "Fill {leg_index} is inconsistent with its frozen order."
            ));
        }
        let buy = if entry { f.side == 1 } else { f.side == -1 };
        let eligible_us = c.eligible_from_ms * 1000;
        let quote = if entry && blocked_flip == Some(c.decision_ms) {
            json!({"status":"preceding_exit_unfilled"})
        } else {
            book.fill(eligible_us, buy, f.quantity, req.fee_bps)?
        };
        if f.reason == "decision_flip" && quote["status"] != "filled" {
            blocked_flip = Some(c.decision_ms);
        }
        rows.push(json!({"leg_index":leg_index,"decision_ms":c.decision_ms,"source_open_ms":c.source_open_ms,
            "eligible_from_ms":c.eligible_from_ms,"action":f.action,"reason":f.reason,
            "order_side":if buy {"buy"} else {"sell"},"position_side":if f.side == 1 {"long"} else {"short"},
            "quantity":f.quantity,
            "quantity_from_later_open":entry && quote["time_us"].as_i64().is_some_and(|t| t / 1000 < f.time_ms),
            "next_bar_open":{"time_ms":f.time_ms,"price":f.fill_price,"reference_price":f.reference_price,"fee":f.fee},
            "historical_bid_ask":quote}));
    }
    Ok(
        json!({"schema_version":1,"instrument":req.instrument,"fee_bps":req.fee_bps,"max_wait_us":MAX_WAIT_US,
        "scope":"frozen_decision_legs","rows":rows}),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    const H: i64 = 3_600_000;

    fn clock(source: i64, eligible: i64, open: i64, side: i8) -> Value {
        json!({"source_open_ms":source,"decision_ms":source+H,"feature_max_available_ms":source+H,
            "eligible_from_ms":eligible,"fill_open_ms":open,"side":side})
    }

    fn leg(source: i64, open: i64, action: &str, reason: &str, position: i8, size: f64) -> Value {
        json!({"order_decision_ms":source+H,"order_source_open_ms":source,"time_ms":open,
            "action":action,"reason":reason,"side":position,"quantity":size,"fee":0.04,
            "fill_price":101.2,"reference_price":101.0})
    }

    fn quote(time: i64, seq: Option<u64>, bid_size: f64, ask_size: f64) -> Value {
        json!({"time_us":time,"update_id":seq,"bid":99.0,"ask":101.0,"bid_size":bid_size,"ask_size":ask_size})
    }

    fn request(clocks: Value, fills: Value, windows: Value) -> Request {
        serde_json::from_value(json!({"instrument":"BINANCE:USD-M:BTCUSDT","fee_bps":4.0,
            "order_clock":clocks,"fills":fills,"quote_windows":windows}))
        .unwrap()
    }

    #[test]
    fn first_strictly_later_quote_uses_ask_for_buy_bid_for_sell_and_preserves_ledger_index() {
        let old = leg(0, H, "exit", "end_of_tape", 1, 1.);
        let fills = json!([
            old,
            leg(0, H, "entry", "decision", 1, 2.),
            leg(H, 2 * H, "exit", "decision_flat", 1, 2.)
        ]);
        let clocks = json!([clock(0, H, H, 1), clock(H, 2 * H, 2 * H, 0)]);
        let windows = json!([
            {"start_us":H*1000,"end_us":H*1000+100,"quotes":[quote(H*1000,Some(12),1.,0.),
                quote(H*1000+1,Some(13),3.,4.),quote(H*1000+1,Some(14),0.,0.)]},
            {"start_us":2*H*1000,"end_us":2*H*1000+100,"quotes":[quote(2*H*1000+9,None,3.,4.)]}
        ]);
        let r = compare(&request(clocks, fills, windows)).unwrap();
        let rows = r["rows"].as_array().unwrap();
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[0]["leg_index"], 1);
        assert_eq!(rows[0]["next_bar_open"]["price"], 101.2);
        assert_eq!(rows[0]["historical_bid_ask"]["price"], 101.);
        assert_eq!(rows[0]["historical_bid_ask"]["update_id"], 13);
        assert_eq!(
            rows[0]["historical_bid_ask"]["fee"],
            2. * 101. * 4. / 10000.
        );
        assert_eq!(rows[1]["order_side"], "sell");
        assert_eq!(rows[1]["historical_bid_ask"]["price"], 99.);
    }

    #[test]
    fn reversal_legs_share_top_of_book_and_cannot_open_after_failed_close() {
        let fills = json!([
            leg(0, H, "exit", "decision_flip", 1, 0.6),
            leg(0, H, "entry", "decision", -1, 0.6)
        ]);
        for (size, close, open) in [
            (0.8, "filled", "insufficient_size"),
            (0.1, "insufficient_size", "preceding_exit_unfilled"),
            (1.3, "filled", "filled"),
        ] {
            let windows = json!([{"start_us":H*1000,"end_us":H*1000+100,"quotes":[quote(H*1000+1,None,size,10.)]}]);
            let r = compare(&request(
                json!([clock(0, H, H, -1)]),
                fills.clone(),
                windows,
            ))
            .unwrap();
            assert_eq!(r["rows"][0]["historical_bid_ask"]["status"], close);
            assert_eq!(r["rows"][1]["historical_bid_ask"]["status"], open);
            assert_eq!(r["rows"][1]["order_side"], "sell");
        }
        let buy = request(
            json!([clock(0, H, H, 1)]),
            json!([
                leg(0, H, "exit", "decision_flip", -1, 0.5),
                leg(0, H, "entry", "decision", 1, 1.)
            ]),
            json!([{"start_us":H*1000,"end_us":H*1000+100,"quotes":[quote(H*1000+1,None,0.,1.5)]}]),
        );
        let r = compare(&buy).unwrap();
        for row in r["rows"].as_array().unwrap() {
            assert_eq!(row["order_side"], "buy");
            assert_eq!(row["historical_bid_ask"]["price"], 101.);
        }
    }

    #[test]
    fn respects_delay_and_reports_missing_quotes_timeouts_and_ties_without_looking_further() {
        let eligible_ms = H + 50;
        let t = eligible_ms * 1000;
        let run = |start, end, events: Value| {
            let w = json!([{"start_us":start,"end_us":end,"quotes":events}]);
            compare(&request(
                json!([clock(0, eligible_ms, 2 * H, 1)]),
                json!([leg(0, 2 * H, "entry", "decision", 1, 1.)]),
                w,
            ))
            .unwrap()["rows"][0]
                .clone()
        };
        assert_eq!(
            run(t + 1, t + 100, json!([quote(t + 2, None, 1., 1.)]))["historical_bid_ask"]
                ["status"],
            "outside_coverage"
        );
        assert_eq!(
            run(t - 100, t + 10, json!([quote(t, None, 1., 1.)]))["historical_bid_ask"]["status"],
            "coverage_ended"
        );
        assert_eq!(
            run(
                t,
                t + MAX_WAIT_US + 100,
                json!([quote(t + MAX_WAIT_US + 1, None, 1., 1.)])
            )["historical_bid_ask"]["status"],
            "quote_timeout"
        );
        assert_eq!(
            run(
                t,
                t + 100,
                json!([quote(t + 5, None, 1., 1.), quote(t + 5, None, 1., 1.)])
            )["historical_bid_ask"]["status"],
            "ambiguous_quote_order"
        );
        let limit = run(
            t,
            t + 100,
            json!([quote(t + 1, None, 3., 0.2), quote(t + 2, None, 3., 10.)]),
        );
        assert_eq!(limit["historical_bid_ask"]["status"], "insufficient_size");
        assert!(limit["historical_bid_ask"]["price"].is_null());
        let filled = run(
            t - 100,
            t + 100,
            json!([quote(t - 20, None, 1., 0.), quote(t + 5, None, 1., 2.)]),
        );
        assert_eq!(filled["historical_bid_ask"]["time_us"], t + 5);
        assert_eq!(filled["quantity_from_later_open"], true);
    }

    #[test]
    fn rejects_wrong_instrument_invalid_book_and_forward_feature_or_mismatched_leg() {
        let mut r = request(
            json!([clock(0, H, H, 1)]),
            json!([leg(0, H, "entry", "decision", 1, 1.)]),
            json!([{"start_us":H*1000,"end_us":H*1000+100,"quotes":[quote(H*1000+1,None,1.,1.)]}]),
        );
        r.instrument = "BINANCE:SPOT:BTCUSDT".into();
        assert!(compare(&r).is_err());
        r.instrument = "BINANCE:USD-M:BTCUSDT".into();
        r.quote_windows[0].quotes[0].bid = 102.;
        assert!(compare(&r).is_err());
        r.quote_windows.clear();
        r.order_clock[0].feature_max_available_ms = H + 1;
        assert!(compare(&r).is_err());
        r.order_clock[0].feature_max_available_ms = H;
        r.fills[0].order_source_open_ms = Some(1);
        assert!(compare(&r).is_err());
        r.fills[0].order_source_open_ms = Some(0);
        r.fills[0].side = -128;
        assert!(compare(&r).is_err());
    }
}
