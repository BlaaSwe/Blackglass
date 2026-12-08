from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import hashlib, json, os, time
from urllib.request import urlopen
ROOT=Path(__file__).resolve().parents[1]
CACHE=ROOT/'data'/'intraday-clock'
KINDS={'trade':'futures/um/monthly/klines','mark':'futures/um/monthly/markPriceKlines','funding':'futures/um/monthly/fundingRate','spot':'spot/monthly/klines'}
MONTHS=[f'{y}-{m:02}' for y,k in [(2024,12),(2025,12),(2026,10)] for m in range(1,k+1)]
def fetch(item):
    kind,month=item
    suffix='fundingRate' if kind=='funding' else '5m'
    name=f'BTCUSDT-{suffix}-{month}.zip'
    path=CACHE/kind/name
    old=ROOT/'data'/'intraday-noise'/kind/name
    url=f'https://data.binance.vision/data/{KINDS[kind]}/BTCUSDT/{"" if kind=="funding" else "5m/"}{name}'
    if old.exists(): path=old
    sha=path.with_suffix('.sha256')
    if not (path.exists() and sha.exists()):
        path.parent.mkdir(parents=True,exist_ok=True)
        for retry in range(3):
            try:
                with urlopen(url+'.CHECKSUM',timeout=14) as f: expected=f.read().decode().split()[0].lower()
                with urlopen(url,timeout=18) as f: raw=f.read()
                if hashlib.sha256(raw).hexdigest()!=expected: raise ValueError(f'Bad digest: {url}')
                path.with_suffix('.part').write_bytes(raw)
                os.replace(path.with_suffix('.part'),path)
                sha.write_text(expected,encoding='ascii')
                break
            except OSError:
                if retry==2: raise
                time.sleep(1+retry)
    digest=hashlib.sha256(path.read_bytes()).hexdigest()
    if digest!=sha.read_text(encoding='ascii').strip(): raise ValueError(f'Bad cached digest: {path}')
    return {'kind':kind,'month':month,'url':url,'sha256':digest,'file':path.relative_to(ROOT).as_posix()}
if __name__=='__main__':
    with ThreadPoolExecutor(max_workers=10) as p:
        manifest=list(p.map(fetch,[(k,m) for k in KINDS for m in MONTHS]))
    (CACHE/'sources.json').write_text(json.dumps(manifest,indent=2),encoding='utf-8')
    print(f'{len(manifest)} verified monthly archives')
