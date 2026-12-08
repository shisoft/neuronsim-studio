"""Fingerprint run inputs and identify the runtime on the worker."""
import hashlib
from importlib.metadata import version
import platform


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def runtime_versions():
    return {"python": platform.python_version(), "neuron": version("neuron"),
            "numpy": version("numpy"), "architecture": platform.machine(),
            "system": platform.system()}
