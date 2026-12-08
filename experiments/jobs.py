"""Local job index, atomic JSON documents and process-owned writer locks."""

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import tempfile
import time

from spec import canonical, file_hash, read, require


class Busy(RuntimeError):
    pass


def atomic(path, body):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=".new-", delete=False
    ) as f:
        tmp = Path(f.name)
        try:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        require(
            file_hash(tmp) == hashlib.sha256(body).hexdigest(),
            f"Staged file verification failed for {path.name}",
        )
        # Windows readers briefly hold non-delete-sharing handles during progress polling.
        for i in range(10):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if i == 9:
                    raise
                time.sleep(0.01 * (i + 1))
    finally:
        tmp.unlink(missing_ok=True)


def write(path, obj):
    atomic(path, canonical(obj) + b"\n")


def checked_write(path, obj):
    write(path, {"sha256": hashlib.sha256(canonical(obj)).hexdigest(), "data": obj})


def checked_read(path):
    obj = read(path)
    require(
        obj["sha256"] == hashlib.sha256(canonical(obj["data"])).hexdigest(),
        f"Checksum mismatch: {path.name}",
    )
    return obj["data"]


@contextmanager
def writer(job):
    with (job / "writer.lock").open("a+b") as f:
        if os.name == "nt":
            import msvcrt

            if not f.seek(0, os.SEEK_END):
                f.write(b"0")
                f.flush()
            f.seek(0)
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise Busy("Another process owns this job") from exc
        else:
            import fcntl

            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise Busy("Another process owns this job") from exc
        yield  # Closing the descriptor releases the lock, including after process death.


def get_job(home, job_id):
    require(
        isinstance(job_id, str) and re.fullmatch(r"[a-f0-9]{32}", job_id),
        "Invalid job ID",
    )
    job = home / "jobs" / job_id
    if not (job / "job.json").is_file():
        raise FileNotFoundError(f"Unknown job {job_id}")
    return job


def checkpoint_file(job, attempt):
    return job / "attempts" / f"{attempt:04d}.checkpoint.json"


def stopped_writer(job, state):
    state = {
        **state,
        "counts": dict(state["counts"]),
        "state": "interrupted",
        "message": "The writer exited. Resume from verified checkpoints.",
    }
    tally = state["counts"]
    try:
        rows = checked_read(checkpoint_file(job, state["attempt"]))
        for key in tally:
            tally[key] = (
                len(rows) if key == "total" else sum(r["state"] == key for r in rows)
            )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        state["checkpoint_error"] = str(exc)
    tally["interrupted"] = tally.get("running", 0)
    tally["running"] = 0
    return state


def status(job):
    state = read(job / "job.json")
    if state["state"] == "running":
        try:
            with writer(job):
                state = read(job / "job.json")
                if state["state"] == "running":
                    return stopped_writer(job, state)
        except Busy:
            pass
    return state


def attempts(job, number=None):
    current = status(job)

    def previous(n):
        return checked_read(job / "attempts" / f"{n:04d}.status.json")

    if number is None:
        records = [previous(n) for n in range(1, current["attempt"])]
        if current["attempt"]:
            records.append(current)
        return {"schema_version": 1, "job_id": job.name, "attempts": records}
    require(1 <= number <= current["attempt"], "Unknown attempt number")
    record = current if number == current["attempt"] else previous(number)
    rows = checked_read(checkpoint_file(job, number))
    if record["state"] == "interrupted":
        for row in rows:
            if row["state"] == "running":
                row.update(
                    state="interrupted",
                    reason="Writer stopped before this run was confirmed",
                )
    return {"schema_version": 1, "job_id": job.name, "attempt": record, "runs": rows}
