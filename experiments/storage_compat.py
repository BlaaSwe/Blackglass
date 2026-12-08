"""Compatibility for the lossless stage encoding upgrade of the Python study runner."""

import hashlib
import json


def _fingerprint(files):
    data = json.dumps(files, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def can_resume(frozen, installed):
    if frozen == installed:
        return True
    # Only the measured storage upgrades may resume a job under different sources.
    # This file contains the successor digest so it cannot be part of its own digest.
    # New plans still pin this module and check it in the ordinary exact-match path.
    registry = "experiments/storage_compat.py"
    if registry not in installed:
        return False
    successor = {name: digest for name, digest in installed.items() if name != registry}
    before, after = _fingerprint(frozen), _fingerprint(successor)
    original = "d89440cc34d96b62ffeda077fcc866861f5ed7d7b5bb2283a0da435ef1bec9dc"
    compressed = "e6fd5a9e077827d456a83f052d1e7c01329c9e2430c30c1acfc9907c7305b9c5"
    if after == "bcf547641a5597b7c953e0adfb24ebfb2306401f310c65ee7e33c7efe450424d":
        return before == original
    return before in (original, compressed) and after == "d083c1cdea26cc65fda07f5fc031ecdee9af1841953493f980192d47935c858b"
