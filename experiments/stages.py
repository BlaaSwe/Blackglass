"""Verified local stage objects and the point-in-time fit stage shared by replay proposals."""

from contextlib import contextmanager
import errno
import hashlib
import inspect
import json
import os
from pathlib import Path
import platform
import re
import sys
import tempfile
import threading
import time
import stage_codec

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"walkforward"))
import study as wf
from ledger import _clip
import targets as label_module


def canonical(obj):
    return json.dumps(obj,sort_keys=True,ensure_ascii=False,separators=(",",":"),allow_nan=False).encode("utf-8")


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def ident(kind, obj):
    """Namespaced SHA-256 over deterministic UTF-8 JSON, independent of dictionary order."""
    if not isinstance(kind,str) or not kind:
        raise ValueError("An identity requires a namespace")
    return sha(canonical([kind,obj]))


class StageStore:
    """One atomically published file per key. A corrupt file is a cache miss and can be rebuilt."""
    def __init__(self,root):
        self.root=Path(root)
        self.root.mkdir(parents=True,exist_ok=True)
        self._counter_lock=threading.Lock()
        self.metrics={key:0 for key in ("hits","misses","corrupt_reads","writes","existing",
                                          "bytes_read","bytes_written","read_seconds","write_seconds",
                                          "serialization_seconds","verify_seconds")}

    def _add(self,**changes):
        with self._counter_lock:
            for name,value in changes.items():
                self.metrics[name]+=value

    def path(self,kind,id):
        if not isinstance(kind,str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}",kind):
            raise ValueError("Stage kind must be a short filesystem-safe name")
        if not isinstance(id,str) or not re.fullmatch(r"[0-9a-f]{64}",id):
            raise ValueError("Stage ID must be a lowercase SHA-256 digest")
        base=self.root/kind/id[:2]/(id+".obj")
        parquet=base.with_suffix(".parquet")
        return parquet if parquet.is_file() else base

    @contextmanager
    def _locked(self,id,exclusive):
        # Locks are bounded in number, survive safe publication, and are released by the OS on process death.
        folder=self.root/".locks"
        folder.mkdir(exist_ok=True)
        with (folder/(id[:2]+".lock")).open("a+b") as lock:
            if os.name=="nt":
                import msvcrt
                mode=msvcrt.LK_NBLCK if exclusive else msvcrt.LK_NBRLCK
                while True:
                    lock.seek(0)
                    try:
                        msvcrt.locking(lock.fileno(),mode,1)
                        break
                    except OSError as e:
                        if e.errno not in (errno.EACCES,errno.EAGAIN,errno.EDEADLK):
                            raise
                        time.sleep(.005)
                try:
                    yield
                finally:
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(),msvcrt.LK_UNLCK,1)
            else:
                import fcntl
                fcntl.flock(lock,fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
                try:
                    yield
                finally:
                    fcntl.flock(lock,fcntl.LOCK_UN)

    def _read(self,path,kind,id,decode=True,byte_limit=None):
        """Return (payload digest, decoded object), or None for absent or invalid bytes."""
        try:
            with path.open("rb") as f:
                if path.suffix==".parquet":
                    start=time.perf_counter()
                    digest,obj=stage_codec.parquet().read(f,kind,id,byte_limit)
                    self._add(bytes_read=os.fstat(f.fileno()).st_size,verify_seconds=time.perf_counter()-start)
                    return digest,obj if decode else None
                header=f.readline(2049)
                if len(header)>2048 or not header.endswith(b"\n"):
                    raise ValueError("Invalid stage header")
                meta=json.loads(header)
                if not isinstance(meta,dict):
                    raise ValueError("Invalid stage manifest")
                seal=meta.pop("manifest_sha256",None)
                if (type(meta.get("schema")) is not int or meta["schema"] not in (1,2)
                        or meta.get("kind")!=kind or meta.get("id")!=id
                        or seal!=ident("stage-manifest",meta)):
                    raise ValueError("Invalid stage identity or manifest checksum")
                started=time.perf_counter()
                data,stored=stage_codec.read_payload(f,meta,byte_limit)
            checksum=sha(data)
            if len(data)!=meta.get("bytes") or checksum!=meta.get("payload_sha256"):
                raise ValueError("Invalid stage payload checksum")
            value=json.loads(data) if decode else None
            if decode and not isinstance(value,dict):
                raise ValueError("Stage payload must be an object")
            self._add(bytes_read=len(header)+stored,verify_seconds=time.perf_counter()-started)
            return checksum,value
        except FileNotFoundError:
            return None
        except (ValueError,UnicodeError,TypeError,KeyError,IndexError):
            self._add(corrupt_reads=1)
            return None

    def get(self,kind,id):
        then=time.perf_counter()
        path=self.path(kind,id)
        result=None
        if path.is_file():
            with self._locked(id,False):
                result=self._read(self.path(kind,id),kind,id)
        self._add(read_seconds=time.perf_counter()-then,**{"hits" if result else "misses":1})
        return result[1] if result else None

    def put(self,kind,id,value):
        then=time.perf_counter()
        path=self.path(kind,id)
        if not isinstance(value,dict):
            raise ValueError("Stage payload must be a JSON object")
        data=canonical(value)
        checksum=sha(data)
        self._add(serialization_seconds=time.perf_counter()-then)
        with self._locked(id,True):
            path=self.path(kind,id)
            existing=self._read(path,kind,id,False)
            if existing is not None:
                if checksum!=existing[0]:
                    raise ValueError(f"Different content for immutable {kind} object {id}")
                self._add(existing=1,write_seconds=time.perf_counter()-then)
                return
            if path.suffix==".parquet":
                legacy=self._read(path.with_suffix(".obj"),kind,id,False)
                if legacy is not None and legacy[0]!=checksum:
                    raise ValueError(f"Different content for immutable {kind} object {id}")
            self._publish(path,kind,id,value,data,checksum)
        self._add(write_seconds=time.perf_counter()-then)

    def _publish(self,path,kind,id,value,data,checksum):
        start=time.perf_counter()
        tabular=stage_codec.is_table(kind,value)
        path=path.with_suffix(".parquet" if tabular else ".obj")
        path.parent.mkdir(parents=True,exist_ok=True)
        tmp=None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent,prefix=".pending-",suffix=path.suffix,delete=False) as f:
                tmp=Path(f.name)
                if tabular:
                    stage_codec.parquet().write(f,kind,id,value,data,checksum)
                else:
                    stored,encoding=stage_codec.encode(kind,data)
                    meta={**encoding,"id":id,"kind":kind,"bytes":len(data),"payload_sha256":checksum}
                    f.write(canonical({**meta,"manifest_sha256":ident("stage-manifest",meta)})+b"\n")
                    f.write(stored)
                f.flush()
                os.fsync(f.fileno())
            self._add(serialization_seconds=time.perf_counter()-start)
            if self._read(tmp,kind,id,False)!=(checksum,None):
                raise OSError("Staged object failed verification before publication")
            size=tmp.stat().st_size
            os.replace(tmp,path)
            if os.name!="nt":
                folder=os.open(path.parent,os.O_RDONLY)
                try:
                    os.fsync(folder)
                finally:
                    os.close(folder)
        finally:
            if tmp:
                tmp.unlink(missing_ok=True)
        self._add(writes=1,bytes_written=size)

    def migrate(self,kind,id):
        path=self.path(kind,id).with_suffix(".obj")
        with self._locked(id,True):
            original=self._read(path,kind,id)
            if original is None:
                raise ValueError(f"Missing or damaged source {kind} object {id}")
            digest,obj=original
            if not stage_codec.is_table(kind,obj):
                return "receipt"
            target=path.with_suffix(".parquet")
            if target.exists():
                if self._read(target,kind,id,False)!=(digest,None):
                    raise ValueError(f"Parquet copy differs from original {kind} object {id}")
                return "verified"
            self._publish(target,kind,id,obj,canonical(obj),digest)
            return "converted"


class FitStage:
    """One frozen input session. Cached and uncached calls return identical scientific payloads."""
    def __init__(self,binary,tape_path,graph_path,study_path,store,use_cache=True):
        self.binary,self.tape_path,self.graph_path,self.study_path=(
            Path(p).resolve() for p in (binary,tape_path,graph_path,study_path))
        self.store,self.use_cache=store,use_cache
        self.metrics={k:0 for k in ("tape_reads","feature_exports","feature_hits","fit_groups_computed",
                               "fit_hits","fit_misses","fold_hits","fold_builds","hash_seconds","tape_read_seconds",
                               "feature_seconds","fit_seconds","fold_seconds","cache_read_seconds","cache_write_seconds")}
        started=time.perf_counter()
        self.study=json.loads(self.study_path.read_bytes())
        self.binary_sha256=wf.digest(self.binary)
        if self.tape_path.suffix == ".parquet":
            from perp_files import read_tape
            self._source_wire, market = read_tape(self.tape_path)
            self.tape_sha256 = sha(self._source_wire)
            if market["instrument"] != self.study["instrument"] or market["start_ms"] != wf.utc(self.study["train_start"]):
                raise ValueError("Frozen tape and study differ in instrument or training origin")
        else:
            self._source_wire, market = None, None
            self.tape_sha256=wf.digest(self.tape_path)
        self.graph_sha256=wf.digest(self.graph_path)
        if self.tape_sha256!=self.study["tape_sha256"]:
            raise ValueError("Frozen tape digest disagrees with the study specification")
        self.slicer_sha256=sha(inspect.getsource(_clip).encode())
        blas=getattr(wf.np.__config__,"CONFIG",{}).get("Build Dependencies",{}).get("blas",{})
        self.science={"schema":"pass4-fit-v1","stage_source":sha(inspect.getsource(FitStage.fits).encode()),
                      "study_source":wf.digest(Path(wf.__file__)),"labels_source":wf.digest(Path(label_module.__file__)),
                      "python":platform.python_version(),"numpy":wf.np.__version__,"architecture":platform.machine(),
                      "blas":{k:blas.get(k) for k in ("name","version","openblas configuration")}}
        self.feature_id=ident("features",{"schema":"native-hourly-v1","binary":self.binary_sha256,
                              "market":self.tape_sha256,"graph":self.graph_sha256})
        self.metrics["hash_seconds"]=time.perf_counter()-started
        self._rows=None
        self._market=market
        self._folds={}

    def _get(self,kind,id):
        if not self.use_cache:
            return None
        start=time.perf_counter()
        obj=self.store.get(kind,id)
        self.metrics["cache_read_seconds"]+=time.perf_counter()-start
        return obj

    def _put(self,kind,id,obj):
        if self.use_cache:
            start=time.perf_counter()
            self.store.put(kind,id,obj)
            self.metrics["cache_write_seconds"]+=time.perf_counter()-start

    def _tape(self):
        if self._market is None:
            start=time.perf_counter()
            raw=self.tape_path.read_bytes()
            if sha(raw)!=self.tape_sha256:
                raise ValueError("Frozen tape bytes changed after opening the stage")
            market=json.loads(raw)
            if market["instrument"]!=self.study["instrument"] or market["start_ms"]!=wf.utc(self.study["train_start"]):
                raise ValueError("Frozen tape and study differ in instrument or training origin")
            self._market=market
            self.metrics["tape_reads"]+=1
            self.metrics["tape_read_seconds"]+=time.perf_counter()-start
        return self._market

    def _features(self):
        if self._rows is not None:
            return self._rows
        found=self._get("features",self.feature_id)
        if found is not None:
            if found["feature_id"]!=self.feature_id or not isinstance(found["rows"],list):
                raise ValueError("Invalid verified feature artifact")
            self._rows=found["rows"]
            self.metrics["feature_hits"]+=1
        else:
            start=time.perf_counter()
            # A private temporary directory disables the older two-file native export cache.
            with tempfile.TemporaryDirectory() as work:
                native_input = self.tape_path
                if self._source_wire is not None:
                    native_input = Path(work) / "market.json"
                    native_input.write_bytes(self._source_wire)
                rows,info=wf.feature_export(self.binary,native_input,self.graph_path,Path(work))
            if info["key"]!=sha(wf.encode(["numeric-features-v1",self.binary_sha256,self.tape_sha256,self.graph_sha256])):
                raise ValueError("Frozen feature-export inputs changed during this job")
            self.metrics["feature_exports"]+=1
            self.metrics["feature_seconds"]+=time.perf_counter()-start
            self._put("features",self.feature_id,{"feature_id":self.feature_id,"native_export_sha256":info["content_sha256"],"rows":rows})
            self._rows=rows
        return self._rows

    def fold(self,dates):
        fit,start,end=(wf.utc(dates[k]) for k in ("fit","start","end"))
        start_train=wf.utc(self.study["train_start"])
        if not start_train<fit<start<end or start-fit!=self.study["gap_hours"]*wf.HOUR:
            raise ValueError("Invalid expanding fold window or elapsed gap")
        fold_id=ident("fold",{"schema":"prior-hour-v1","market":self.tape_sha256,"slicer":self.slicer_sha256,
                             "train_start_ms":start_train,"fit_ms":fit,"start_ms":start,"end_ms":end,"dates":dates})
        if fold_id in self._folds:
            return self._folds[fold_id]
        found=self._get("fold",fold_id)
        if found is None:
            clock=time.perf_counter()
            sliced=_clip(self._tape(),start,end)
            found={"fold_id":fold_id,"tape":sliced,"train_start_ms":start_train,"fit_ms":fit,
                   "start_ms":start,"end_ms":end,"dates":dict(dates)}
            self.metrics["fold_builds"]+=1
            self.metrics["fold_seconds"]+=time.perf_counter()-clock
            self._put("fold",fold_id,found)
        else:
            if found["fold_id"]!=fold_id or found["tape"]["start_ms"]!=start-wf.HOUR or found["tape"]["end_ms"]!=end:
                raise ValueError("Cached fold reference disagrees with its window")
            self.metrics["fold_hits"]+=1
        self._folds[fold_id]=found
        return found

    def fits(self,dates,horizon,targets):
        requested=list(targets)
        if (type(horizon) is not int or horizon<=0 or not requested or
                len(requested)!=len(set(requested)) or set(requested)-set(wf.TARGETS)):
            raise ValueError("Use a positive integer horizon and distinct supported target names")
        fold=self.fold(dates)
        rows=self._features()
        cfg={**self.study,"targets":{**self.study["targets"],"horizon_bars":horizon}}
        policy={k:cfg[k] for k in ("train_start","gap_hours","features","no_fit_node","targets","model",
                                    "minimum_acceptable_availability") if k in cfg}
        derivation=ident("fit-group",{"science":self.science,"feature_id":self.feature_id,"fold_id":fold["fold_id"],
                                     "dates":dates,"policy":policy})
        index=self._get("fit-index",derivation)
        if index is not None:
            if index.get("derivation_id")!=derivation or set(index.get("members",{}))!=set(wf.TARGETS):
                raise ValueError("Invalid fit index or member set")
            resolved={}
            for name in requested:
                ref=index["members"][name]
                expected=ident("fit",{"derivation_id":derivation,"target":name,"training_ids_sha256":ref["training_ids_sha256"]})
                if ref["fit_id"]!=expected:
                    raise ValueError("Fit index references an inconsistent training cohort")
                leaf=self._get("fit",expected)
                if leaf is not None:
                    ids=leaf["training_decision_ids"]
                    if (leaf["fit_id"]!=expected or leaf["training_ids_sha256"]!=ref["training_ids_sha256"] or
                            sha(canonical(ids))!=ref["training_ids_sha256"] or len(ids)!=leaf["n_train"] or
                            leaf["feature_id"]!=self.feature_id or leaf["fold_id"]!=fold["fold_id"] or
                            leaf["target"]!=name or leaf["derivation_id"]!=derivation):
                        raise ValueError("Fit reference disagrees with its scientific inputs")
                    resolved[name]=leaf
            if len(resolved)==len(requested):
                self.metrics["fit_hits"]+=len(resolved)
                return resolved
        self.metrics["fit_misses"]+=len(requested)
        started=time.perf_counter()
        grouped=wf.make_fold(self._tape(),rows,cfg,dates)
        predictive=wf.predictive_scores(wf.scored_rows(grouped))
        if len(grouped["forecasts"])!=(fold["end_ms"]-fold["start_ms"])//wf.HOUR:
            raise ValueError("Incomplete evaluation decision grid")
        members,artifacts={},{}
        for name in wf.TARGETS:
            ids=grouped["training_ids"][name]
            cohort=sha(canonical(ids))
            fit_id=ident("fit",{"derivation_id":derivation,"target":name,"training_ids_sha256":cohort})
            maximum=max(row["targets"][name]["available_ms"] for row in grouped["training_log"] if row["targets"][name]["used_in_fit"])
            if maximum>fold["fit_ms"]:
                raise ValueError("Training cohort includes an unavailable outcome")
            members[name]={"fit_id":fit_id,"training_ids_sha256":cohort}
            artifacts[name]={"fit_id":fit_id,"fold_id":fold["fold_id"],"target":name,"horizon":horizon,
                             "feature_id":self.feature_id,"derivation_id":derivation,"training_ids_sha256":cohort,
                             "training_decision_ids":ids,"n_train":len(ids),"max_fit_label_available_ms":maximum,"model":grouped["models"][name],
                             "orders":grouped["strategies"][name],"predictive":predictive[name]}
        self.metrics["fit_groups_computed"]+=1
        self.metrics["fit_seconds"]+=time.perf_counter()-started
        for name,artifact in artifacts.items():
            self._put("fit",artifact["fit_id"],artifact)
        self._put("fit-index",derivation,{"derivation_id":derivation,"members":members})
        return {name:artifacts[name] for name in requested}
