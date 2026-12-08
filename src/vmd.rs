//! Causal VMD endpoint projections, benchmarked against pinned vmdpy 0.2.
use std::f64::consts::TAU;

use crate::strategy::Cell;

#[derive(Clone, Copy, Default)]
struct C { r:f64, i:f64 }
impl C {
    fn polar(angle:f64)->Self { let(i,r)=angle.sin_cos(); Self{r,i} }
    fn plus(self,b:Self)->Self {Self{r:self.r+b.r,i:self.i+b.i}}
    fn minus(self,b:Self)->Self {Self{r:self.r-b.r,i:self.i-b.i}}
    fn scale(self,x:f64)->Self {Self{r:self.r*x,i:self.i*x}}
    fn norm(self)->f64 {self.r*self.r+self.i*self.i}
}

#[derive(Clone, Copy)]
pub struct Params {
    pub width:usize, pub stride:usize, pub cadence:usize, pub phase:usize,
    pub alpha:f64, pub at:usize, pub delta:usize,
}

struct Fit {
    freq:[f64;3],
    prev:[Vec<C>;3],
    offset:f64, scale:f64, iterations:usize,
}

fn solve(x:&[f64], alpha:f64, rotations:&[C])->Option<Fit> {
    let w=x.len();
    let t=w*2;
    let offset=x.iter().sum::<f64>()/w as f64;
    let scale=(x.iter().map(|v|(v-offset).powi(2)).sum::<f64>()/w as f64).sqrt();
    if !scale.is_finite() || scale<1e-12 {return None;}
    let centered=x.iter().map(|v|(v-offset)/scale).collect::<Vec<_>>();
    let extended=centered[..w/2].iter().rev().chain(centered.iter()).chain(centered[w/2..].iter().rev()).copied().collect::<Vec<_>>();
    let spec=(0..w).map(|k| extended.iter().enumerate().fold(C::default(),|s,(j,&a)|s.plus(rotations[(k*j)%t].scale(a)))).collect::<Vec<_>>();
    let mut modes:[Vec<C>;3]=std::array::from_fn(|_|vec![C::default();w]);
    let mut prev=modes.clone();
    let mut freq=[0.,1./6.,1./3.];
    let mut prev_freq=freq;
    let mut sum=vec![C::default();w];
    let mut iterations=0;
    for it in 1..=499 {
        prev_freq=freq;
        let mut diff=0.;
        for m in 0..3 {
            let(mut num,mut den)=(0.,0.);
            for k in 0..w {
                let f=k as f64/t as f64;
                let old=modes[m][k];
                prev[m][k]=old;
                let next=spec[k].minus(sum[k].minus(old)).scale((1.+alpha*(f-freq[m]).powi(2)).recip());
                let norm=next.norm();
                num+=f*norm; den+=norm;
                diff+=next.minus(old).norm();
                sum[k]=sum[k].minus(old).plus(next);
                modes[m][k]=next;
            }
            if m!=0 {
                if den<=0.||!den.is_finite(){return None;}
                freq[m]=num/den;
            }
        }
        iterations=it;
        if diff/(t as f64)+f64::EPSILON <= 1e-7 {break;}
    }
    Some(Fit{freq:prev_freq,prev,offset,scale,iterations})
}

impl Fit {
    // vmdpy 0.2 returns the penultimate iterate and copies the highest positive bin
    // into the Nyquist location. Match the original research rather than silently
    // substituting a later reconstruction.
    fn project(&self, x:&[f64], at:usize)->[f64;4] {
        let w=x.len();
        let t=w*2;
        let j=w/2+at;
        let mut bands=[self.offset,0.,0.,0.];
        for m in 0..3 {
            let end=self.prev[m][w-1].r * if j%2==0 {1.} else {-1.};
            let mut raw=self.prev[m][0].r + end;
            for k in 1..w {
                let e=C::polar(TAU*((k*j)%t) as f64/t as f64);
                raw+=2.*(self.prev[m][k].r*e.r-self.prev[m][k].i*e.i);
            }
            let band=usize::from(self.freq[m]>=1./24.)+usize::from(self.freq[m]>=1./6.);
            bands[band]+= self.scale*raw/t as f64;
        }
        bands[3]=x[at]-bands[0]-bands[1]-bands[2];
        bands
    }
}

pub fn required(p:Params)->usize {(p.width-1)*p.stride+p.cadence-1}

pub fn evaluate(src:&[Cell], first:usize, p:Params, measure:&str)->Vec<Cell> {
    let t=p.width*2;
    let rotations=(0..t).map(|j|C::polar(-TAU*j as f64/t as f64)).collect::<Vec<_>>();
    let index=match measure {"slow"=>0,"middle"=>1,"fast"=>2,"residual"=>3,_=>0};
    let mut latest=None;
    (0..src.len()).map(|i|{
        if (first+i)%p.cadence==p.phase {
            latest=(|| {
                let origin=i.checked_sub((p.width-1)*p.stride)?;
                if src[origin..=i].iter().any(Option::is_none) {return None;}
                let x=(origin..=i).step_by(p.stride).map(|j|src[j].unwrap()).collect::<Vec<_>>();
                let fit=solve(&x,p.alpha,&rotations)?;
                if measure=="iterations" {return Some(fit.iterations as f64);}
                if fit.iterations>=499 {return None;}
                let k=p.width-1-p.at;
                let end=fit.project(&x,k);
                let read=|b:[f64;4]| if measure=="slow_middle" {b[0]+b[1]} else if measure=="oscillation" {b[1]+b[2]+b[3]} else {b[index]};
                let v=if p.delta>0 {read(end)-read(fit.project(&x,k-p.delta))} else {read(end)};
                v.is_finite().then_some(v)
            })();
        }
        if src[i].is_none() {latest=None;}
        latest
    }).collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test] fn decomposition_reconstructs_and_future_does_not_change_prefix(){
        let p=Params{width:48,stride:1,cadence:4,phase:3,alpha:2000.,at:0,delta:0};
        let src=(0..100).map(|j|Some(10.+0.01*j as f64+0.12*(j as f64/4.).sin()+0.02*(j as f64).sin())).collect::<Vec<_>>();
        let a=evaluate(&src,0,p,"slow");
        assert!(a[63].is_some());
        assert_eq!(&a[..80],&evaluate(&src[..80],0,p,"slow"));
        let rest=["middle","fast","residual"].map(|s|evaluate(&src,0,p,s));
        for i in (0..src.len()).filter(|i|i%4==3) {
            if let Some(v)=a[i] { assert!((v+rest[0][i].unwrap()+rest[1][i].unwrap()+rest[2][i].unwrap()-src[i].unwrap()).abs()<1e-12); }
        }
        let mut broken=src.clone();broken[54]=None;
        assert_eq!(evaluate(&broken,0,p,"slow")[59],None);
    }
}
