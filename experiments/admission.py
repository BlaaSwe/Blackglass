"""Publish a keyed web launch and its immutable receipt as one directory."""

from contextlib import ExitStack, contextmanager
import hashlib
import os
from pathlib import Path
import re
import tempfile
import time

from jobs import Busy, checked_read, checked_write, status, write, writer
from spec import canonical, read


class AdmissionError(ValueError):
    def __init__(self, status_code, code, message, job_id=None):
        super().__init__(message)
        self.status_code, self.code, self.job_id = status_code, code, job_id


@contextmanager
def admission_lock(home):
    # Protect only lookup and publication. The existing home writer covers execution.
    directory = home / "admission"
    directory.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        deadline = time.monotonic() + 10
        while True:
            try:
                stack.enter_context(writer(directory))
                break
            except Busy:
                if time.monotonic() >= deadline:
                    raise AdmissionError(
                        429,
                        "study_admission_busy",
                        "Admission is busy. Retry the same request key and configuration.",
                    )
                time.sleep(0.025)
        yield directory


def request_identity(key, config):
    if not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", key):
        raise ValueError(
            "request_key must be 1–64 ASCII letters, digits, dots, underscores or hyphens, starting with a letter or digit"
        )
    # JSON object order and int/float spellings of continuous axes have no scientific meaning.
    # List order, workers, name, chosen folds and every setting are part of the launch.
    grid = config["grid"]
    normalized = {
        **config,
        "grid": {
            **grid,
            "leverage": [float(x) for x in grid["leverage"]],
            "costs": [{k: float(v) or 0.0 for k, v in c.items()} for c in grid["costs"]],
        },
    }
    digest = hashlib.sha256(canonical(normalized)).hexdigest()
    job_id = hashlib.sha256(b"quant-lab:web-request:v1\0" + key.encode("ascii")).hexdigest()[:32]
    return job_id, {
        "schema_version": 1,
        "job_id": job_id,
        "request_key": key,
        "request_sha256": digest,
    }


def publish(staging, job, config, receipt, create):
    # Keep partial inputs outside the public job index. A terminated process can leave
    # an unlisted staging directory, but no visible job without its receipt and inputs.
    with tempfile.TemporaryDirectory(dir=staging, prefix="preparing-") as work:
        prepared = create(Path(work), config)
        state = read(prepared / "job.json")
        write(prepared / "job.json", {**state, "job_id": job.name})
        checked_write(prepared / "launch-request.json", {**receipt, "spec_id": state["spec_id"]})
        job.parent.mkdir(parents=True, exist_ok=True)
        prepared.rename(job)
        if os.name != "nt":
            directory = os.open(job.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)


def recorded(job, receipt):
    try:
        saved = checked_read(job / "launch-request.json")
        if (
            saved["request_key"] != receipt["request_key"]
            or saved["job_id"] != job.name
            or saved["schema_version"] != 1
        ):
            raise ValueError("Receipt identity mismatch")
        state = status(job)
        if state["job_id"] != job.name or saved.pop("spec_id") != state["spec_id"]:
            raise ValueError("Job identity mismatch")
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise AdmissionError(
            409,
            "study_admission_damaged",
            "The saved job or launch receipt failed verification. Restore the original job directory.",
            job.name,
        ) from exc
    if saved != receipt:
        raise AdmissionError(
            409,
            "study_request_key_conflict",
            "This request key already belongs to a different configuration. Retry the original configuration or choose a new key for an intentional run.",
            job.name,
        )
    return state


def launch(home, key, config, create, execute, notify):
    job_id, receipt = request_identity(key, config)
    job = home / "jobs" / job_id
    admission = {
        "request_key": key,
        "request_sha256": receipt["request_sha256"],
        "disposition": "reused",
    }
    with ExitStack() as running:
        with admission_lock(home) as staging:
            state = recorded(job, receipt) if job.exists() else None
            if state is not None and (state["state"] != "queued" or state["attempt"] != 0):
                return {**state, "admission": admission}
            try:
                running.enter_context(writer(home))
            except Busy:
                if state is not None:
                    return {
                        **state,
                        "admission": admission,
                        "message": "The accepted job is queued. Poll study_status. If it stays queued, retry this same key after the current writer stops.",
                    }
                raise AdmissionError(
                    429,
                    "study_admission_busy",
                    "A study is running. Retry the same request key and configuration after it stops.",
                )
            if state is None:
                publish(staging, job, config, receipt, create)
                admission["disposition"] = "created"
            else:
                # The previous worker might have finished after our first status read.
                state = recorded(job, receipt)
                if state["state"] != "queued" or state["attempt"] != 0:
                    return {**state, "admission": admission}
                admission["disposition"] = "recovered"

        def acknowledge(state):
            notify({**state, "admission": admission})

        result = execute(home, job, workers=config["workers"], notify=acknowledge)
        return {**result, "admission": admission}
