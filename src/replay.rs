//! Isolated linear perpetual or unlevered cash spot. Completed-bar decisions fill at the next open.
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct Bar {
    pub open_ms: i64,
    pub trade: [f64; 4],
    pub mark: [f64; 4],
    pub volume: f64,
}
#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct Funding {
    pub time_ms: i64,
    pub rate: f64,
    pub interval_hours: f64,
    pub settlement_mark: Option<f64>,
}
#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct Tape {
    pub instrument: String,
    pub step_ms: i64,
    pub start_ms: i64,
    pub end_ms: i64,
    pub bars: Vec<Bar>,
    pub funding: Vec<Funding>,
}

impl Tape {
    pub(super) fn is_cash_spot(&self) -> bool {
        self.instrument == "BINANCE:SPOT:BTCUSDT"
            || self.instrument.strip_prefix("LOCAL:SPOT:").is_some_and(|id| {
                (1..=48).contains(&id.len())
                    && id.bytes().enumerate().all(|(i, b)| {
                        b.is_ascii_lowercase() || b.is_ascii_digit() || (i > 0 && matches!(b, b'-' | b'_'))
                    })
                    && !matches!(id, "btc-spot-1h" | "btc-5m-noise-v1" | "btc-5m-clock-v1" | "btc-1h-hawkes-github-v1")
            })
    }
}
#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(default, deny_unknown_fields)]
pub struct Profile {
    pub initial_equity: f64,
    pub margin_fraction: f64,
    pub leverage: f64,
    pub fee_bps: f64,
    pub slippage_bps: f64,
    pub maintenance_margin_rate: f64,
    pub maintenance_amount: f64,
    pub liquidation_fee_bps: f64,
    pub take_profit_pct: Option<f64>,
    pub stop_loss_pct: Option<f64>,
    pub funding_mark_policy: String,
    pub end_policy: String,
}
impl Default for Profile {
    fn default() -> Self {
        Self {
            initial_equity: 10000.,
            margin_fraction: 1.,
            leverage: 1.,
            fee_bps: 0.,
            slippage_bps: 0.,
            maintenance_margin_rate: 0.005,
            maintenance_amount: 0.,
            liquidation_fee_bps: 0.,
            take_profit_pct: None,
            stop_loss_pct: None,
            funding_mark_policy: "exact".into(),
            end_policy: "mark_to_market".into(),
        }
    }
}
#[derive(Debug, Clone, Copy, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Decision {
    pub bar_open_ms: i64,
    pub side: i8,
}

fn positive(x: f64) -> bool {
    x.is_finite() && x > 0.
}
fn valid_ohlc(p: [f64; 4]) -> bool {
    p.into_iter().all(positive) && p[2] <= p[0].min(p[3]) && p[1] >= p[0].max(p[3])
}
pub(super) fn validate(t: &Tape, p: &Profile, d: &[Decision]) -> Result<(), String> {
    let spot = t.is_cash_spot();
    if spot && (!t.funding.is_empty() || d.iter().any(|x| x.side < 0)
        || p.leverage != 1. || p.maintenance_margin_rate != 0. || p.maintenance_amount != 0.
        || p.liquidation_fee_bps != 0.)
    {
        return Err("Cash spot requires long/flat decisions, 1× leverage, zero maintenance and liquidation fees, and no funding.".into());
    }
    if !positive(p.initial_equity)
        || !positive(p.leverage)
        || !positive(p.margin_fraction)
        || p.margin_fraction > 1.
        || ![p.fee_bps, p.slippage_bps, p.liquidation_fee_bps]
            .iter()
            .all(|v| (0.0..10000.).contains(v))
        || !(0.0..1.).contains(&p.maintenance_margin_rate)
        || !p.maintenance_amount.is_finite()
        || p.maintenance_amount < 0.
        || [p.take_profit_pct, p.stop_loss_pct]
            .into_iter()
            .flatten()
            .any(|v| !positive(v) || v >= 100.)
    {
        return Err(
            "Invalid equity, sizing, cost, maintenance, or protective barrier setting.".into(),
        );
    }
    if !matches!(
        p.funding_mark_policy.as_str(),
        "exact" | "hourly_mark_open_proxy"
    ) || !matches!(p.end_policy.as_str(), "mark_to_market" | "close_at_end")
    {
        return Err("Unsupported funding_mark_policy or end_policy.".into());
    }
    if !(t.step_ms == 3_600_000 || spot && t.step_ms == 300_000)
        || (!spot && t.instrument != "BINANCE:USD-M:BTCUSDT")
        || t.start_ms.rem_euclid(t.step_ms) != 0
        || t.bars.is_empty()
        || t.start_ms < 0
        || t.step_ms
            .checked_mul(t.bars.len() as i64)
            .and_then(|v| t.start_ms.checked_add(v))
            != Some(t.end_ms)
    {
        return Err(
            "Invalid tape bounds, instrument, or grid for the selected mark policy.".into(),
        );
    }
    for (i, b) in t.bars.iter().enumerate() {
        if b.open_ms != t.start_ms + i as i64 * t.step_ms
            || !valid_ohlc(b.trade)
            || !valid_ohlc(b.mark)
            || (spot && b.mark != b.trade)
            || !b.volume.is_finite()
            || b.volume < 0.
        {
            return Err(format!(
                "Missing, off-grid, or invalid trade/mark bar at index {i}."
            ));
        }
    }
    for (i, f) in t.funding.iter().enumerate() {
        if !(t.start_ms..t.end_ms).contains(&f.time_ms)
            || !f.rate.is_finite()
            || !positive(f.interval_hours)
            || f.settlement_mark.is_some_and(|v| !positive(v))
            || (i > 0 && f.time_ms <= t.funding[i - 1].time_ms)
        {
            return Err(format!(
                "Invalid or unordered funding observation at index {i}."
            ));
        }
    }
    for (i, s) in d.iter().enumerate() {
        if !(t.start_ms..t.end_ms).contains(&s.bar_open_ms)
            || (s.bar_open_ms - t.start_ms) % t.step_ms != 0
            || !(-1..=1).contains(&s.side)
            || (i > 0 && s.bar_open_ms <= d[i - 1].bar_open_ms)
        {
            return Err(format!(
                "Invalid, duplicate, or unordered decision at index {i}."
            ));
        }
    }
    Ok(())
}

#[derive(Debug, Clone)]
struct Position {
    cash_spot: bool,
    side: i8,
    qty: f64,
    margin: f64,
    funding: f64,
    entry: f64,
    reference: f64,
    time: i64,
    decision: i64,
    entry_fee: f64,
    entry_slip: f64,
}
impl Position {
    fn pnl(&self, price: f64) -> f64 {
        self.side as f64 * self.qty * (price - self.entry)
    }
    fn collateral(&self, mark: f64) -> f64 {
        self.margin + self.funding + self.pnl(mark)
    }
    fn liquidatable(&self, mark: f64, p: &Profile) -> bool {
        !self.cash_spot && self.collateral(mark)
            <= (self.qty * mark * p.maintenance_margin_rate - p.maintenance_amount).max(0.)
    }
    fn liquidation_price(&self, p: &Profile) -> Option<f64> {
        if self.cash_spot {
            return None;
        }
        let side = self.side as f64;
        let margin_per_unit = (self.margin + self.funding) / self.qty;
        let bankruptcy = self.entry - side * margin_per_unit;
        let maintenance = (side * self.entry - margin_per_unit - p.maintenance_amount / self.qty)
            / (side - p.maintenance_margin_rate);
        let level = if self.side > 0 {
            bankruptcy.max(maintenance)
        } else {
            bankruptcy.min(maintenance)
        };
        positive(level).then_some(level)
    }
    fn barrier(&self, pct: f64, profit: bool) -> f64 {
        self.entry * (1. + if profit { 1. } else { -1. } * self.side as f64 * pct / 100.)
    }
}

#[derive(Default, Serialize, Clone)]
struct Stats {
    entries: u64,
    exits: u64,
    exposure_bars: u64,
    gross_realized: f64,
    gross_unrealized: f64,
    fees: f64,
    slippage: f64,
    funding: f64,
    liquidation_fees: f64,
    insurance_credit: f64,
}
impl Stats {
    fn net(&self) -> f64 {
        self.gross_realized + self.gross_unrealized - self.fees - self.slippage + self.funding
            - self.liquidation_fees
            + self.insurance_credit
    }
    fn as_json(&self) -> Value {
        let mut v = json!(self);
        v["net_pnl"] = json!(self.net());
        v
    }
}

struct Book<'a> {
    p: &'a Profile,
    cash_spot: bool,
    wallet: f64,
    position: Option<Position>,
    sides: [Stats; 2],
    flat_bars: u64,
    fills: Vec<Value>,
    trades: Vec<Value>,
    funding_events: Vec<Value>,
    equity_curve: Vec<Value>,
    rejections: Vec<Value>,
    ambiguities: Vec<Value>,
    peak: f64,
    drawdown: f64,
}
fn index(side: i8) -> usize {
    usize::from(side < 0)
}
impl<'a> Book<'a> {
    fn new(p: &'a Profile, cash_spot: bool) -> Self {
        Self {
            p,
            cash_spot,
            wallet: p.initial_equity,
            position: None,
            sides: Default::default(),
            flat_bars: 0,
            fills: vec![],
            trades: vec![],
            funding_events: vec![],
            equity_curve: vec![],
            rejections: vec![],
            ambiguities: vec![],
            peak: p.initial_equity,
            drawdown: 0.,
        }
    }
    fn side(&self) -> i8 {
        self.position.as_ref().map_or(0, |x| x.side)
    }
    fn enter(&mut self, bar: &Bar, s: Decision) -> Result<(), String> {
        let ref_price = bar.trade[0];
        let fill = ref_price * (1. + s.side as f64 * self.p.slippage_bps / 10000.);
        let fee_rate = self.p.fee_bps / 10000.;
        let budget = self.wallet * self.p.margin_fraction;
        let margin = budget / (1. + self.p.leverage * fee_rate);
        let qty = margin * self.p.leverage / fill;
        let fee = qty * fill * fee_rate;
        let slip = qty * (fill - ref_price).abs();
        let position = Position {
            cash_spot: self.cash_spot,
            side: s.side,
            qty,
            margin,
            funding: 0.,
            entry: fill,
            reference: ref_price,
            time: bar.open_ms,
            decision: s.bar_open_ms,
            entry_fee: fee,
            entry_slip: slip,
        };
        if ![
            qty,
            fill,
            fee,
            slip,
            margin,
            position.collateral(bar.mark[0]),
        ]
        .iter()
        .all(|x| x.is_finite())
        {
            return Err("Nonfinite entry arithmetic.".into());
        }
        if qty <= 0. || position.liquidatable(bar.mark[0], self.p) {
            self.rejections.push(json!({"bar_open_ms":bar.open_ms,"decision_bar_open_ms":s.bar_open_ms,"side":s.side,"reason":"insufficient_collateral","free_cash":self.wallet,"requested_margin":margin,"mark_price":bar.mark[0]}));
            return Ok(());
        }
        self.wallet -= budget;
        let st = &mut self.sides[index(s.side)];
        st.entries += 1;
        st.fees += fee;
        st.slippage += slip;
        self.fills.push(json!({"time_ms":bar.open_ms,"time_exact":true,"bar_open_ms":bar.open_ms,"phase":"open","action":"entry","side":s.side,"reason":"decision","decision_bar_open_ms":s.bar_open_ms,
            "reference_price":ref_price,"fill_price":fill,"mark_price":bar.mark[0],"quantity":qty,"fee":fee,"slippage":slip,"liquidation_fee":0.,"free_cash_after":self.wallet,"initial_margin":margin,"liquidation_mark":position.liquidation_price(self.p)}));
        self.position = Some(position);
        Ok(())
    }
    fn exit(&mut self, bar: &Bar, at: Exit, decision: Option<i64>) -> Result<(), String> {
        let pos = self
            .position
            .take()
            .expect("only call exit on an open position");
        let fill = at.reference * (1. - pos.side as f64 * self.p.slippage_bps / 10000.);
        let fee = fill * pos.qty * self.p.fee_bps / 10000.;
        let liq_fee = if at.reason == "liquidation" {
            fill * pos.qty * self.p.liquidation_fee_bps / 10000.
        } else {
            0.
        };
        let slip = pos.qty * (fill - at.reference).abs();
        let gross = pos.side as f64 * pos.qty * (at.reference - pos.reference);
        let pnl = pos.pnl(fill);
        let balance = pos.margin + pos.funding + pnl - fee - liq_fee;
        if ![fill, fee, liq_fee, slip, gross, pnl, balance]
            .iter()
            .all(|x| x.is_finite())
        {
            return Err("Nonfinite exit arithmetic.".into());
        }
        let credit = (-balance).max(0.);
        self.wallet += balance.max(0.);
        let st = &mut self.sides[index(pos.side)];
        st.exits += 1;
        st.gross_realized += gross;
        st.fees += fee;
        st.slippage += slip;
        st.liquidation_fees += liq_fee;
        st.insurance_credit += credit;
        let net = pnl + pos.funding - fee - pos.entry_fee - liq_fee + credit;
        let price_source = match (at.phase, at.reason) {
            ("intrabar" | "intrabar_funding", "liquidation") => "adverse_trade_extreme",
            ("intrabar", _) => "protective_trigger_level",
            ("close", _) => "trade_close",
            _ => "trade_open",
        };
        self.fills.push(json!({"time_ms":at.time,"latest_ms":at.latest.unwrap_or(at.time),"time_exact":at.exact,"bar_open_ms":bar.open_ms,"phase":at.phase,"action":"exit","side":pos.side,"reason":at.reason,"decision_bar_open_ms":decision,"liquidation_mark":pos.liquidation_price(self.p),
            "trigger_time_ms":if at.phase=="intrabar_funding" || at.exact{Some(at.time)}else{None},"reference_price_source":price_source,"collateral_released":balance.max(0.),
            "reference_price":at.reference,"fill_price":fill,"mark_price":at.mark,"quantity":pos.qty,"fee":fee,"slippage":slip,"liquidation_fee":liq_fee,"insurance_credit":credit,"free_cash_after":self.wallet}));
        self.trades.push(json!({"side":pos.side,"quantity":pos.qty,"entry_time_ms":pos.time,"entry_decision_bar_open_ms":pos.decision,"exit_time_ms":at.time,"exit_latest_ms":at.latest.unwrap_or(at.time),"exit_bar_open_ms":bar.open_ms,"exit_time_exact":at.exact,
            "entry_price":pos.entry,"entry_reference":pos.reference,"exit_price":fill,"exit_reference":at.reference,"initial_margin":pos.margin,"entry_fee":pos.entry_fee,"exit_fee":fee,"fees":pos.entry_fee+fee,
            "slippage":pos.entry_slip+slip,"funding":pos.funding,"liquidation_fee":liq_fee,"insurance_credit":credit,"collateral_released":balance.max(0.),"gross_realized":gross,"pnl_at_fills":pnl,"net_pnl":net,"exit_reason":at.reason}));
        Ok(())
    }
    fn fund(&mut self, f: &Funding, b: &Bar) -> Result<Option<f64>, String> {
        let side = self.side();
        let (mark, source) = match f.settlement_mark {
            Some(m) => (Some(m), "settlement_mark"),
            None if self.p.funding_mark_policy == "hourly_mark_open_proxy" => {
                (Some(b.mark[0]), "hourly_mark_open_proxy")
            }
            None if side == 0 => (None, "unused_flat"),
            None => {
                return Err(format!(
                    "Missing exact settlement mark for active funding at {}.",
                    f.time_ms
                ))
            }
        };
        let mut amount = 0.;
        let mut qty = 0.;
        let mut margin = None;
        if let Some(pos) = &mut self.position {
            qty = pos.qty;
            amount = -(side as f64) * qty * mark.unwrap() * f.rate;
            pos.funding += amount;
            margin = Some(pos.margin + pos.funding);
            if !amount.is_finite() || !pos.funding.is_finite() {
                return Err("Nonfinite funding arithmetic.".into());
            }
            self.sides[index(side)].funding += amount;
        }
        self.funding_events.push(json!({"time_ms":f.time_ms,"bar_open_ms":b.open_ms,"side":side,"quantity":qty,"rate":f.rate,"interval_hours":f.interval_hours,"settlement_mark":mark,"mark_source":source,"amount":amount,"collateral_after_funding":margin}));
        Ok(mark)
    }
    fn snapshot(&mut self, b: &Bar, close_ms: i64) -> Result<(), String> {
        let mark = b.mark[3];
        let p = self.position.as_ref();
        let margin = p.map_or(0., |p| p.margin + p.funding);
        let unrealized = p.map_or(0., |p| p.pnl(mark));
        let equity = self.wallet + margin + unrealized;
        if !equity.is_finite() {
            return Err("Nonfinite account equity.".into());
        }
        self.peak = self.peak.max(equity);
        self.drawdown = self.drawdown.max((self.peak - equity) / self.peak);
        self.equity_curve.push(json!({"bar_open_ms":b.open_ms,"close_ms":close_ms,"trade_close":b.trade[3],"mark_close":mark,
            "side":self.side(),"quantity":p.map_or(0.,|p|p.qty),"free_cash":self.wallet,"isolated_collateral":margin,"unrealized_at_fills":unrealized,"equity":equity,"liquidation_mark":p.and_then(|p|p.liquidation_price(self.p))}));
        Ok(())
    }
}

#[derive(Clone, Copy)]
struct Exit {
    reason: &'static str,
    phase: &'static str,
    time: i64,
    latest: Option<i64>,
    exact: bool,
    reference: f64,
    mark: Option<f64>,
}

// For an intrabar liquidation the actual trade price at the mark trigger is unavailable.
// The adverse trade extreme supplies a reproducible conservative execution assumption.
fn candidates(pos: &Position, b: &Bar, p: &Profile, open_only: bool) -> Vec<Exit> {
    let buy = pos.side > 0;
    let adverse = if open_only {
        0
    } else if buy {
        2
    } else {
        1
    };
    let favorable = if open_only {
        0
    } else if buy {
        1
    } else {
        2
    };
    let mut exits = vec![];
    let at = |reason, reference, mark| Exit {
        reason,
        reference,
        mark,
        time: b.open_ms,
        latest: None,
        exact: open_only,
        phase: if open_only { "open" } else { "intrabar" },
    };
    if pos.liquidatable(b.mark[adverse], p) {
        exits.push(at("liquidation", b.trade[adverse], Some(b.mark[adverse])));
    }
    for (reason, pct, profit) in [
        ("stop_loss", p.stop_loss_pct, false),
        ("take_profit", p.take_profit_pct, true),
    ] {
        if let Some(pct) = pct {
            let level = pos.barrier(pct, profit);
            let observed = b.trade[if profit { favorable } else { adverse }];
            let touched = if buy == profit {
                observed >= level
            } else {
                observed <= level
            };
            if touched {
                exits.push(at(
                    reason,
                    if open_only { observed } else { level },
                    if open_only { Some(b.mark[0]) } else { None },
                ));
            }
        }
    }
    exits
}
fn protect(
    book: &mut Book<'_>,
    b: &Bar,
    open_only: bool,
    bounds: Option<(i64, i64)>,
) -> Result<bool, String> {
    let Some(pos) = &book.position else {
        return Ok(false);
    };
    let exits = candidates(pos, b, book.p, open_only);
    if let Some(mut exit) = exits.first().copied() {
        if let Some((first, last)) = bounds {
            exit.time = first;
            exit.latest = Some(last);
        }
        if exits.len() > 1 {
            book.ambiguities.push(json!({"bar_open_ms":b.open_ms,"kind":"multiple_risk_triggers","candidates":exits.iter().map(|x|x.reason).collect::<Vec<_>>(),"selected":exit.reason,"time_bounds_ms":bounds}));
        }
        book.exit(b, exit, None)?;
        return Ok(true);
    }
    Ok(false)
}

pub fn simulate(tape: &Tape, profile: &Profile, decisions: &[Decision]) -> Result<Value, String> {
    validate(tape, profile, decisions)?;
    let cash_spot = tape.is_cash_spot();
    let mut book = Book::new(profile, cash_spot);
    let mut di = 0;
    let mut fi = 0;
    let mut previous: Option<Decision> = None;
    for (i, b) in tape.bars.iter().enumerate() {
        let end = b.open_ms + tape.step_ms;
        let at_open = book.side();
        // A position held over the boundary settles before the new open instruction.
        if fi < tape.funding.len() && tape.funding[fi].time_ms == b.open_ms {
            let mark = book.fund(&tape.funding[fi], b)?;
            fi += 1;
            if let Some(m) = mark {
                if book
                    .position
                    .as_ref()
                    .is_some_and(|p| p.liquidatable(m, profile))
                {
                    book.exit(
                        b,
                        Exit {
                            reason: "liquidation",
                            phase: "open_funding",
                            time: b.open_ms,
                            latest: None,
                            exact: true,
                            reference: b.trade[0],
                            mark: Some(m),
                        },
                        None,
                    )?;
                }
            }
        }
        protect(&mut book, b, true, None)?;
        let forced_at_open = at_open != 0 && book.side() == 0;
        if let Some(s) = previous {
            if s.side != book.side() {
                if book.position.is_some() {
                    book.exit(
                        b,
                        Exit {
                            reason: if s.side == 0 {
                                "decision_flat"
                            } else {
                                "decision_flip"
                            },
                            phase: "open",
                            time: b.open_ms,
                            latest: None,
                            exact: true,
                            reference: b.trade[0],
                            mark: Some(b.mark[0]),
                        },
                        Some(s.bar_open_ms),
                    )?;
                }
                if s.side != 0 && !(forced_at_open && s.side == at_open) {
                    book.enter(b, s)?;
                }
            }
        }
        let exposed = book.side();
        if exposed == 0 {
            book.flat_bars += 1;
        } else {
            book.sides[index(exposed)].exposure_bars += 1;
        }
        protect(&mut book, b, true, None)?;
        let mut earliest = b.open_ms;
        while fi < tape.funding.len() && tape.funding[fi].time_ms < end {
            let f = &tape.funding[fi];
            fi += 1;
            if let Some(pos) = &book.position {
                if f.settlement_mark.is_none() && profile.funding_mark_policy == "exact" {
                    return Err(format!(
                        "Missing exact settlement mark for active funding at {}.",
                        f.time_ms
                    ));
                }
                let risks = candidates(pos, b, profile, false);
                if !risks.is_empty() {
                    let credit = -(pos.side as f64) * f.rate > 0.;
                    book.ambiguities.push(json!({"bar_open_ms":b.open_ms,"time_ms":f.time_ms,"side":pos.side,"kind":"funding_risk_order","assumed":if credit{"exit_before_credit"}else{"settle_before_exit"}}));
                    if credit {
                        protect(&mut book, b, false, Some((earliest, f.time_ms)))?;
                    }
                }
            }
            let mark = book.fund(f, b)?;
            if let (Some(m), Some(pos)) = (mark, book.position.as_ref()) {
                if pos.liquidatable(m, profile) {
                    let reference = b.trade[if pos.side > 0 { 2 } else { 1 }];
                    book.exit(
                        b,
                        Exit {
                            reason: "liquidation",
                            phase: "intrabar_funding",
                            time: f.time_ms,
                            latest: Some(end),
                            exact: false,
                            reference,
                            mark: Some(m),
                        },
                        None,
                    )?;
                } else if !candidates(pos, b, profile, false).is_empty() {
                    // A debit can make the earlier recorded mark extreme sufficient for liquidation.
                    // OHLC cannot establish whether the extreme occurred before or after settlement.
                    if f.rate != 0. {
                        book.ambiguities.push(json!({"bar_open_ms":b.open_ms,"time_ms":f.time_ms,"kind":"intrabar_extremes_after_funding","assumed":"use_bar_range_after_settlement"}));
                    }
                }
            }
            earliest = f.time_ms;
        }
        protect(&mut book, b, false, Some((earliest, end)))?;
        if i + 1 == tape.bars.len()
            && profile.end_policy == "close_at_end"
            && book.position.is_some()
        {
            book.exit(
                b,
                Exit {
                    reason: "end_of_tape",
                    phase: "close",
                    time: end,
                    latest: None,
                    exact: true,
                    reference: b.trade[3],
                    mark: Some(b.mark[3]),
                },
                None,
            )?;
        }
        book.snapshot(b, end)?;
        previous = decisions
            .get(di)
            .copied()
            .filter(|s| s.bar_open_ms == b.open_ms);
        if previous.is_some() {
            di += 1;
        }
    }
    let last = tape.bars.last().unwrap();
    let open=book.position.as_ref().map(|p|{
        book.sides[index(p.side)].gross_unrealized=p.side as f64*p.qty*(last.mark[3]-p.reference);
        json!({"side":p.side,"quantity":p.qty,"entry_time_ms":p.time,"entry_price":p.entry,"entry_reference":p.reference,"initial_margin":p.margin,"funding":p.funding,"mark_price":last.mark[3],"unrealized_at_fills":p.pnl(last.mark[3]),"isolated_equity":p.collateral(last.mark[3])})
    });
    let equity = book.wallet
        + book
            .position
            .as_ref()
            .map_or(0., |p| p.collateral(last.mark[3]));
    let a = &book.sides[0];
    let b = &book.sides[1];
    let net = equity - profile.initial_equity;
    let error = net - a.net() - b.net();
    let scale = profile
        .initial_equity
        .max(equity.abs())
        .max(a.net().abs())
        .max(b.net().abs());
    let tolerance = (scale * 1e-11).max(1e-8);
    if !error.is_finite() || error.abs() > tolerance {
        return Err(format!(
            "P&L reconciliation failed: difference {error}, tolerance {tolerance}."
        ));
    }
    let mut report = json!({"instrument":tape.instrument,"profile":profile,"summary":{"initial_equity":profile.initial_equity,"final_equity":equity,"free_cash":book.wallet,"net_pnl":net,
            "gross_realized":a.gross_realized+b.gross_realized,"gross_unrealized":a.gross_unrealized+b.gross_unrealized,"fees":a.fees+b.fees,"slippage":a.slippage+b.slippage,
            "funding":a.funding+b.funding,"liquidation_fees":a.liquidation_fees+b.liquidation_fees,"insurance_credit":a.insurance_credit+b.insurance_credit,
            "funding_missing_marks":tape.funding.iter().filter(|x|x.settlement_mark.is_none()).count(),
            "reconciliation_error":error,"reconciliation_tolerance":tolerance,"max_drawdown":book.drawdown,"closed_trades":book.trades.len(),"bars":tape.bars.len()},
        "by_side":{"long":a.as_json(),"short":b.as_json(),"flat":{"exposure_bars":book.flat_bars,"net_pnl":0.}},
        "fills":book.fills,"trades":book.trades,"funding_events":book.funding_events,"equity_curve":book.equity_curve,"ambiguities":book.ambiguities,"rejections":book.rejections,"open_position":open,
        "unfilled_decisions":previous.iter().collect::<Vec<_>>(),"assumptions":{"book":"single isolated linear position","quantity":"continuous; no lot, tick or participation model",
        "funding_at_open":"existing position settles before open risk checks and decision fills; post-open events use their actual timestamps",
        "intrabar":"when time_exact=false, time_ms and latest_ms bound the modeled exit; liquidation precedes stop precedes take. An exact settlement can establish a liquidation trigger; its fill uses the adverse trade extreme, and accrual stops at the trigger.",
        "isolated_deficit":"isolated balance floored at zero on close and insurance_credit records the shortfall",
        "exposure_bars":"side after open orders, before intrabar exits","drawdown":"observed bar-close equity, positive fraction of peak"}});
    if cash_spot {
        let assumptions = report["assumptions"].as_object_mut().unwrap();
        assumptions.insert("book".into(), json!("cash spot, single long position, priced on traded OHLC"));
        assumptions.insert("intrabar".into(), json!("When time_exact=false the modeled protective exit is bounded by time_ms and latest_ms."));
        assumptions.remove("funding_at_open");
        assumptions.remove("isolated_deficit");
    }
    Ok(report)
}

#[cfg(test)]
mod tests {
    use super::*;
    const H: i64 = 3_600_000;
    fn tape(prices: &[f64]) -> Tape {
        let bars = prices
            .iter()
            .enumerate()
            .map(|(i, &v)| Bar {
                open_ms: i as i64 * H,
                trade: [v; 4],
                mark: [v; 4],
                volume: 1.,
            })
            .collect();
        Tape {
            instrument: "BINANCE:USD-M:BTCUSDT".into(),
            step_ms: H,
            start_ms: 0,
            end_ms: H * prices.len() as i64,
            bars,
            funding: vec![],
        }
    }
    fn decision(bar: i64, side: i8) -> Decision {
        Decision {
            bar_open_ms: bar * H,
            side,
        }
    }
    fn funding(time_ms: i64, rate: f64) -> Funding {
        Funding {
            time_ms,
            rate,
            interval_hours: 8.,
            settlement_mark: Some(100.),
        }
    }
    fn profile() -> Profile {
        Profile {
            initial_equity: 1000.,
            ..Default::default()
        }
    }
    fn near(value: &Value, want: f64) {
        let observed = value.as_f64().unwrap();
        assert!(
            (observed - want).abs() < 1e-8_f64.max(want.abs() * 1e-11),
            "observed {observed}, expected {want}"
        );
    }
    #[test]
    fn cash_spot_has_no_short_funding_margin_or_separate_mark() {
        let mut t = tape(&[100., 100., 120.]);
        t.instrument = "BINANCE:SPOT:BTCUSDT".into();
        let p = Profile { maintenance_margin_rate: 0., fee_bps: 4., slippage_bps: 2.,
            end_policy: "close_at_end".into(), ..profile() };
        let decisions = [decision(0, 1), decision(1, 0)];
        let r = simulate(&t, &p, &decisions).unwrap();
        let qty = 1000. / (100. * 1.0002 * 1.0004);
        near(&r["summary"]["final_equity"], qty * 120. * 0.9998 * 0.9996);
        assert!(r["fills"][0]["liquidation_mark"].is_null());
        assert!(simulate(&t, &p, &[decision(0, -1)]).is_err());
        assert!(simulate(&t, &Profile { leverage: 2., ..p.clone() }, &decisions).is_err());
        t.funding = vec![funding(H, 0.001)];
        assert!(simulate(&t, &p, &decisions).is_err());
        t.funding.clear();
        t.bars[1].mark = [105.; 4];
        assert!(simulate(&t, &p, &decisions).is_err());
    }
    #[test]
    fn registered_hourly_spot_uses_the_same_unlevered_book() {
        let mut t = tape(&[100., 100., 120.]);
        let p = Profile { maintenance_margin_rate: 0., ..profile() };
        let decisions = [decision(0, 1), decision(1, 0)];
        t.instrument = "BINANCE:SPOT:BTCUSDT".into();
        let reference = simulate(&t, &p, &decisions).unwrap();
        t.instrument = "LOCAL:SPOT:eth-eur".into();
        let registered = simulate(&t, &p, &decisions).unwrap();
        assert_eq!(registered["instrument"], "LOCAL:SPOT:eth-eur");
        assert_eq!(registered["summary"], reference["summary"]);
        assert_eq!(registered["fills"], reference["fills"]);
        assert!(simulate(&t, &p, &[decision(0, -1)]).is_err());
        for id in ["BTCUSDT", "", "../eth-eur", "btc-5m-noise-v1"] {
            t.instrument = format!("LOCAL:SPOT:{id}");
            assert!(simulate(&t, &p, &decisions).is_err());
        }
    }
    #[test]
    fn one_x_matches_spot_units_and_fully_invested_cash_after_round_trip_fees() {
        let t = tape(&[80., 100., 125.]);
        let mut p = Profile {
            fee_bps: 4.,
            slippage_bps: 2.,
            end_policy: "close_at_end".into(),
            ..profile()
        };
        let signals = [decision(0, 1), decision(1, 1), decision(2, -1)];
        let r = simulate(&t, &p, &signals).unwrap();
        let qty = 1000. / (100. * 1.0002 * 1.0004);
        near(&r["fills"][0]["quantity"], qty);
        assert_eq!(r["fills"][0]["time_ms"], H);
        near(&r["summary"]["final_equity"], qty * 125. * 0.9998 * 0.9996);
        near(
            &r["summary"]["fees"],
            qty * (100. * 1.0002 + 125. * 0.9998) * 0.0004,
        );
        near(&r["summary"]["slippage"], qty * (100. + 125.) * 0.0002);
        near(&r["trades"][0]["gross_realized"], qty * 25.);
        near(&r["summary"]["reconciliation_error"], 0.);
        assert_eq!(r["fills"].as_array().unwrap().len(), 2);
        assert_eq!(r["unfilled_decisions"][0]["bar_open_ms"], 2 * H);
        p.end_policy = "mark_to_market".into();
        let r = simulate(&t, &p, &signals).unwrap();
        near(&r["summary"]["final_equity"], qty * 125.);
        near(&r["summary"]["gross_unrealized"], qty * 25.);
        assert_eq!(r["open_position"]["side"], 1);
        assert_eq!(r["trades"].as_array().unwrap().len(), 0);
    }
    #[test]
    fn millisecond_funding_distinguishes_boundary_owner_new_side_and_flat() {
        let mut t = tape(&[100.; 5]);
        t.funding = vec![
            funding(H, 0.01),
            funding(H + 1, 0.01),
            funding(2 * H, 0.02),
            funding(2 * H + 4, 0.01),
            funding(3 * H + 1, 0.01),
        ];
        let r = simulate(
            &t,
            &profile(),
            &[decision(0, 1), decision(1, -1), decision(2, 0)],
        )
        .unwrap();
        for (f, (side, amount)) in r["funding_events"].as_array().unwrap().iter().zip([
            (0, 0.),
            (1, -10.),
            (1, -20.),
            (-1, 9.7),
            (0, 0.),
        ]) {
            assert_eq!(f["side"], side);
            near(&f["amount"], amount);
        }
        near(&r["summary"]["final_equity"], 979.7);
        near(&r["by_side"]["long"]["funding"], -30.);
        near(&r["by_side"]["short"]["funding"], 9.7);
        assert_eq!(r["fills"][1]["time_ms"], r["fills"][2]["time_ms"]);
        assert_eq!(r["fills"][1]["reason"], "decision_flip");
        near(&r["fills"][1]["collateral_released"], 970.);
        t.funding = vec![funding(H + 2, -0.01)];
        let r = simulate(&t, &profile(), &[decision(0, 1)]).unwrap();
        near(&r["summary"]["funding"], 10.);
    }
    #[test]
    fn isolated_risk_ties_use_mark_and_never_draw_on_unallocated_collateral() {
        let mut t = tape(&[100.; 3]);
        t.bars[1].trade = [100., 116., 80., 100.];
        t.bars[1].mark = [100., 109., 90., 100.];
        let p = Profile {
            margin_fraction: 0.5,
            leverage: 10.,
            maintenance_margin_rate: 0.02,
            maintenance_amount: 10.,
            liquidation_fee_bps: 20.,
            take_profit_pct: Some(3.),
            stop_loss_pct: Some(3.),
            ..profile()
        };
        for (side, trigger, reference) in [
            (1, (5000. - 500. - 10.) / 49., 80.),
            (-1, (5000. + 500. + 10.) / 51., 116.),
        ] {
            let r = simulate(&t, &p, &[decision(0, side)]).unwrap();
            let f = &r["fills"][1];
            assert_eq!(f["reason"], "liquidation");
            near(&f["liquidation_mark"], trigger);
            near(&f["reference_price"], reference);
            near(&f["liquidation_fee"], 50. * reference * 0.002);
            assert_eq!(
                r["ambiguities"][0]["candidates"],
                json!(["liquidation", "stop_loss", "take_profit"])
            );
            near(&r["summary"]["final_equity"], 500.);
            assert!(r["trades"][0]["insurance_credit"].as_f64().unwrap() > 0.);
            assert_eq!(f["time_exact"], false);
        }
        // Trade moved through the long mark threshold, but the mark did not.
        t.bars[1].mark = [100.; 4];
        let mut p = Profile {
            margin_fraction: 0.5,
            leverage: 10.,
            ..profile()
        };
        let r = simulate(&t, &p, &[decision(0, 1)]).unwrap();
        assert!(r["trades"].as_array().unwrap().is_empty());
        p.maintenance_margin_rate = 0.15;
        let r = simulate(&t, &p, &[decision(0, 1)]).unwrap();
        assert!(r["fills"].as_array().unwrap().is_empty());
        assert_eq!(r["rejections"][0]["reason"], "insufficient_collateral");
        near(&r["summary"]["final_equity"], 1000.);
    }
    #[test]
    fn ambiguous_settlement_order_has_bounded_fill_times_and_a_cash_audit() {
        let mut t = tape(&[100.; 3]);
        t.bars[1].trade = [100., 105., 95., 100.];
        t.funding = vec![funding(H + 3, 0.01)];
        let p = Profile {
            take_profit_pct: Some(3.),
            stop_loss_pct: Some(3.),
            ..profile()
        };
        let long = simulate(&t, &p, &[decision(0, 1)]).unwrap();
        near(&long["summary"]["funding"], -10.);
        near(&long["summary"]["final_equity"], 960.);
        assert_eq!(long["fills"][1]["time_ms"], H + 3);
        assert_eq!(long["fills"][1]["latest_ms"], 2 * H);
        let short = simulate(&t, &p, &[decision(0, -1)]).unwrap();
        near(&short["summary"]["funding"], 0.);
        near(&short["summary"]["final_equity"], 970.);
        assert_eq!(short["fills"][1]["latest_ms"], H + 3);
        assert_eq!(short["ambiguities"][0]["assumed"], "exit_before_credit");
        t.funding[0].rate = 0.20;
        let p = Profile {
            leverage: 10.,
            ..profile()
        };
        let r = simulate(&t, &p, &[decision(0, 1)]).unwrap();
        assert_eq!(r["fills"][1]["phase"], "intrabar_funding");
        assert_eq!(r["fills"][1]["trigger_time_ms"], H + 3);
        assert_eq!(r["fills"][1]["time_exact"], false);
        near(&r["summary"]["final_equity"], 0.);
    }
    #[test]
    fn refuses_bad_grid_bad_instrument_future_or_duplicate_decisions_and_active_unpriced_funding() {
        let mut t = tape(&[100.; 3]);
        let p = profile();
        t.funding = vec![Funding {
            settlement_mark: None,
            ..funding(H + 1, 0.01)
        }];
        assert!(simulate(&t, &p, &[decision(0, 1)]).is_err());
        let empty = simulate(&t, &p, &[]).unwrap();
        assert_eq!(empty["summary"]["funding_missing_marks"], 1);
        assert_eq!(empty["funding_events"][0]["mark_source"], "unused_flat");
        let proxy = Profile {
            funding_mark_policy: "hourly_mark_open_proxy".into(),
            ..profile()
        };
        let r = simulate(&t, &proxy, &[decision(0, 1)]).unwrap();
        near(&r["summary"]["funding"], -10.);
        assert_eq!(
            r["funding_events"][0]["mark_source"],
            "hourly_mark_open_proxy"
        );
        assert!(simulate(&t, &p, &[decision(0, 0), decision(0, 0)]).is_err());
        assert!(simulate(&t, &p, &[decision(3, 0)]).is_err());
        t.bars[1].open_ms += H;
        assert!(simulate(&t, &p, &[]).is_err());
        t.bars[1].open_ms = H;
        t.instrument = "BINANCE:SPOT:BTCUSDT".into();
        assert!(simulate(&t, &p, &[]).is_err());
        assert!(serde_json::from_value::<Profile>(json!({"hedge_mode":true})).is_err());
    }
}
