//! Causal research primitives. No model fits use future label rows.

pub type Cell = Option<f64>;

fn normalized(samples: &[Cell], floor: f64) -> Option<Vec<f64>> {
    let origin = samples.first().copied().flatten()?;
    let x = samples.iter().map(|v| v.map(|a| a - origin)).collect::<Option<Vec<_>>>()?;
    let rms = (x.iter().map(|v| v * v).sum::<f64>() / x.len() as f64).sqrt().max(floor);
    if !rms.is_finite() { return None; }
    Some(x.into_iter().map(|v| v / rms).collect())
}

/// Closed-end Sakoe–Chiba distance. Channels share the very same warping path.
pub fn dtw(inputs: &[&[Cell]], window: usize, radius: usize, floor: f64) -> Vec<Cell> {
    let n = inputs[0].len();
    let channels = inputs.len() / 2;
    (0..n).map(|i| {
        let start = (i + 1).checked_sub(window)?;
        let x = inputs.iter().map(|a| normalized(&a[start..=i], floor)).collect::<Option<Vec<_>>>()?;
        let mut previous = vec![f64::INFINITY; window + 1];
        let mut current = previous.clone();
        let radius = radius.min(window - 1);
        previous[0] = 0.;
        for r in 1..=window {
            current.fill(f64::INFINITY);
            for c in r.saturating_sub(radius).max(1)..=(r + radius).min(window) {
                let cost = (0..channels).map(|k| (x[k][r-1] - x[channels+k][c-1]).powi(2)).sum::<f64>() / channels as f64;
                current[c] = cost + previous[c-1].min(previous[c]).min(current[c-1]);
            }
            std::mem::swap(&mut previous, &mut current);
        }
        let d = (previous[window] / window as f64).sqrt();
        d.is_finite().then_some(d)
    }).collect()
}

/// End-of-bar signed request, not a fill simulator. Forwards no missing prices.
/// At exit no same-bar reentry. A stop distance and size are locked at entry.
pub fn campaign(inputs: &[&[Cell]], deadline: usize, multiple: f64, output: &str) -> Vec<Cell> {
    let (mut side, mut best, mut entered, mut width, mut size) = (0f64,0f64,0,0f64,0f64);
    (0..inputs[0].len()).map(|i| {
        let logp = inputs[0][i].filter(|p| *p > 0.).map(f64::ln);
        let mut reason = 0.;
        if side != 0. {
            if let Some(p) = logp {
                best = best.max(side * p);
                if inputs[2][i].is_none_or(|v| v == 0.) { reason = 1.; }
                else if best - side*p >= width { reason = 2.; }
                else if i-entered >= deadline { reason = 3.; }
            } else { reason = 4.; }
            if reason > 0. { side = 0.; size = 0.; }
        } else if let Some(p) = logp {
            if let (Some(s),Some(sigma),Some(request),Some(keep)) = (inputs[1][i],inputs[3][i],inputs[4][i],inputs[2][i]) {
                if s != 0. && sigma > 0. && request.abs() > 0. && keep != 0. {
                    side=s.signum(); best=side*p; entered=i; width=multiple*sigma; size=request.abs();
                }
            }
        }
        Some(if output == "reason" { reason } else { side * size })
    }).collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test] fn identical_rescaled_shapes_and_gaps() {
        let a=[Some(0.),Some(1.),Some(3.),None,Some(4.)];
        let b=[Some(2.),Some(4.),Some(8.),Some(9.),Some(10.)];
        assert_eq!(dtw(&[&a,&b],3,1,1e-6),vec![None,None,Some(0.),None,None]);
        let c=[Some(0.),Some(1.),Some(1.),Some(3.)];
        let d=[Some(0.),Some(1.),Some(3.),Some(3.)];
        assert!(dtw(&[&c,&d],4,1,1e-6)[3].unwrap() < dtw(&[&c,&d],4,0,1e-6)[3].unwrap());
    }
    #[test] fn short_stop_and_lock_size() {
        let price=[Some(100.),Some(90.),Some(80.),Some(90.),Some(70.)];
        let entry=[Some(0.),Some(-1.),Some(-1.),Some(-1.),Some(-1.)];
        let keep=[Some(1.);5];
        let scale=[Some(0.06);5];
        let size=[Some(1.),Some(1.75),Some(3.),Some(1.),Some(1.)];
        let inputs:[&[Cell];5]=[&price,&entry,&keep,&scale,&size];
        assert_eq!(campaign(&inputs,10,1.,"request"),vec![Some(0.),Some(-1.75),Some(-1.75),Some(0.),Some(-1.)]);
        assert_eq!(campaign(&inputs,10,1.,"reason")[3],Some(2.));
    }
}


/// Pandas-style adjusted exponentially weighted mean, ignoring no elapsed time.
pub fn adjusted_rma(data: &[Cell], window: usize) -> Vec<Cell> {
    let decay = 1. - 1. / window as f64;
    let (mut value, mut weight, mut seen) = (0., 0., 0);
    data.iter().map(|&x| {
        weight *= decay;
        let x = x?;
        value = (weight * value + x) / (weight + 1.);
        weight += 1.;
        seen += 1;
        (seen >= window).then_some(value)
    }).collect()
}

pub fn exponential_accumulator(data: &[Cell], kappa: f64) -> Vec<Cell> {
    let decay = (-kappa).exp();
    let mut state = None;
    data.iter().map(|&x| {
        state = x.map(|x| state.unwrap_or(0.) * decay + x)
            .filter(|x| x.is_finite());
        state.map(|x| x * kappa).filter(|x| x.is_finite())
    }).collect()
}

pub fn rolling_quantile(data: &[Cell], window: usize, q: f64) -> Vec<Cell> {
    let mut sorted = Vec::<f64>::with_capacity(window);
    data.iter().enumerate().map(|(i, &x)| {
        if i >= window {
            if let Some(old) = data[i - window] {
                sorted.remove(sorted.binary_search_by(|v| v.total_cmp(&old)).unwrap());
            }
        }
        if let Some(x) = x {
            sorted.insert(sorted.partition_point(|v| v.total_cmp(&x).is_lt()), x);
        }
        if sorted.len() < window { return None; }
        let index = q * (window - 1) as f64;
        let lo = index.floor() as usize;
        let hi = index.ceil() as usize;
        let weight = index - lo as f64;
        Some((1. - weight) * sorted[lo] + weight * sorted[hi]).filter(|x| x.is_finite())
    }).collect()
}

pub fn sample_on_event(value: &[Cell], event: &[Cell]) -> Vec<Cell> {
    let mut state = None;
    value.iter().zip(event).map(|(&x, &event)| {
        if event.is_some_and(|x| x != 0.) { state = x; }
        state
    }).collect()
}

pub fn latch_until_reset(update: &[Cell], reset: &[Cell]) -> Vec<Cell> {
    let mut state = 0.;
    update.iter().zip(reset).map(|(&x, &reset)| {
        if reset.is_some_and(|x| x != 0.) { state = 0.; }
        else if let Some(x) = x { state = x; }
        Some(state)
    }).collect()
}

#[cfg(test)]
mod volatility_tests {
    use super::*;

    #[test]
    fn causal_volatility_primitives_cover_warmup_gaps_and_priority() {
        let series = [Some(1.), Some(3.), None, Some(5.), Some(3.)];
        assert_eq!(rolling_quantile(&series, 2, 0.25), vec![None, Some(1.5), None, None, Some(3.5)]);
        assert_eq!(rolling_quantile(&[Some(2.), Some(2.), Some(5.)], 2, 0.), vec![None, Some(2.), Some(2.)]);
        let rma = adjusted_rma(&series, 2);
        assert!(rma[0].is_none() && rma[2].is_none());
        assert!((rma[1].unwrap() - 7. / 3.).abs() < 1e-14);
        assert!((rma[3].unwrap() - 47. / 11.).abs() < 1e-14);
        let decay = exponential_accumulator(&series, 0.1);
        assert!((decay[1].unwrap() - 0.1 * (3. + (-0.1f64).exp())).abs() < 1e-14);
        assert_eq!(decay[2..4], [None, Some(0.5)]);
        let events = [None, Some(1.), Some(1.), Some(0.), Some(1.)];
        assert_eq!(sample_on_event(&series, &events), vec![None, Some(3.), None, None, Some(3.)]);
        assert_eq!(latch_until_reset(&series, &events), vec![Some(1.), Some(0.), Some(0.), Some(5.), Some(0.)]);
    }
}
