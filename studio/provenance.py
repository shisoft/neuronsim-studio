"""Identify the runtime on the simulation worker."""
from importlib.metadata import version
import platform


def runtime_versions():
    return {"python": platform.python_version(), "neuron": version("neuron"),
            "numpy": version("numpy"), "architecture": platform.machine(),
            "system": platform.system()}
