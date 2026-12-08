"""Persistent dataset and model catalog for a trusted Studio host."""
import csv
import os
from pathlib import Path
import re
import sqlite3
from threading import RLock
from uuid import uuid4

from .catalog import CORTICAL_ARCHIVE, Dataset, read_json, write
from .hh_morphology import MODEL as HH_MORPHOLOGY, RUNTIME as HH_MORPHOLOGY_RUNTIME
from .model_parameters import PARAMETERS, runtime_parameters, validate_overrides
from .point_models import POINT_MODELS


DATA_KINDS = {
    "minnie": ("Minnie cortical column", "Wiring v943 · skeletons v661"),
    "l23": ("Layer 2/3 archive", "October 2026 archive"),
    CORTICAL_ARCHIVE: ("Mouse visual cortex archive", "November 2026 archive"),
}
BUILTIN_MODELS = {**POINT_MODELS, HH_MORPHOLOGY_RUNTIME: HH_MORPHOLOGY}
MODEL_NAMES = {
    "published": "ModelDB 241165 · cACint209",
    "downloaded": "Downloaded regional mechanisms",
    **{key: model["name"] for key, model in BUILTIN_MODELS.items()},
    "hh": "Hodgkin–Huxley (H–H) · single compartment",
}


def text(value, label, maximum, *, required=True):
    if not isinstance(value, str):
        raise ValueError(f"{label} must be text")
    value = value.strip()
    if len(value) > maximum or (required and not value):
        raise ValueError(f"{label} must contain {'1' if required else '0'}–{maximum} characters")
    return value


class Registry:
    def __init__(self, settings):
        self.lock = RLock()
        self.engine = Path(settings["engine"]).resolve()
        self.path = Path(settings["state"]) / "catalog.json"
        self.roots = [
            Path(root).resolve() for root in settings.get(
                "dataset_roots", [str(Path(path).resolve().parent) for path in settings["data"].values()]
            )
        ]
        self.runtimes = {"published": {"name": MODEL_NAMES["published"], "launcher": None}}
        if settings.get("custom_launcher"):
            self.runtimes["downloaded"] = {
                "name": MODEL_NAMES["downloaded"], "launcher": settings["custom_launcher"],
            }
        self.runtimes.update({key: {"name": MODEL_NAMES[key], "launcher": None}
                              for key in BUILTIN_MODELS})
        self.runtimes.update({
            key: runtime for key, runtime in settings.get("model_runtimes", {}).items()
            if key not in MODEL_NAMES and runtime.get("launcher")
        })
        disk = read_json(self.path) if self.path.is_file() else {}
        self.entries = {
            "datasets": {
                key: {"id": key, "kind": key, "path": str(Path(path).resolve()),
                      "name": DATA_KINDS[key][0], "revision": DATA_KINDS[key][1],
                      "notes": "", "archived": False}
                for key, path in settings["data"].items()
            },
            "models": {
                key: {"id": key, "runtime": key, "name": runtime["name"],
                      "revision": {"published": "241165", "hh": "Classic",
                                   "lif": "Classic · NEURON",
                                   HH_MORPHOLOGY_RUNTIME: "Classic · SWC"}.get(key, "Host installation"),
                      "notes": ("Single-compartment baseline · " + POINT_MODELS[key]["solver"]
                                if key in POINT_MODELS else
                                "Uniform classical H–H channels on reconstructed cables"
                                if key == HH_MORPHOLOGY_RUNTIME else ""), "archived": False}
                for key, runtime in self.runtimes.items() if key in MODEL_NAMES
            },
        }
        for category, entries in self.entries.items():
            entries.update(disk.get(category, {}))
        self.datasets = {key: self.make_dataset(entry) for key, entry in self.entries["datasets"].items()}

    @staticmethod
    def make_dataset(entry):
        return Dataset(entry["id"], entry["path"], kind=entry["kind"],
                       name=entry["name"], revision=entry["revision"])

    def runtime_files(self, key):
        if key in BUILTIN_MODELS:
            root = Path(__file__).resolve().parent
            files = [root / name for name in ("point_models.py", "model_parameters.py")]
            if key == HH_MORPHOLOGY_RUNTIME:
                files.append(root / "hh_morphology.py")
            return root, files, []
        runtime = self.runtimes[key]
        launcher = Path(runtime["launcher"]) if runtime["launcher"] else None
        root = launcher.parent if launcher else self.engine / "vendor/aberra2018"
        mechanisms = root / "mechanisms"
        text_files = ([launcher, root / "cell_no_field.py"] if launcher else [
            root / "cells/L4_LBC_cACint209_1/biophysics.hoc", root / "SOURCE_MANIFEST.json",
        ])
        text_files.extend(sorted(mechanisms.glob("*.mod")))
        libraries = sorted(mechanisms.glob("*/libnrnmech.so"))
        return root, text_files, libraries

    def available(self, key):
        if key not in self.runtimes:
            return False
        _, files, libraries = self.runtime_files(key)
        return (self.engine / ".venv/bin/python").is_file() and (key in BUILTIN_MODELS or bool(libraries)) and all(
            file.is_file() for file in files
        )

    def runtime_summary(self, key):
        runtime = self.runtimes[key]
        root, files, libraries = self.runtime_files(key)
        builtin = BUILTIN_MODELS.get(key)
        return {
            "id": key, "name": runtime["name"], "available": self.available(key),
            "folder": str(root), "python": str(self.engine / ".venv/bin/python"),
            "entrypoint": builtin["solver"] if builtin else Path(runtime["launcher"]).name if runtime["launcher"] else "ModelDB HOC profile",
            "built_in": builtin is not None,
            "point_model": key in POINT_MODELS,
            "parameters": sorted(runtime_parameters(key)),
            "defaults": builtin["parameters"] if builtin else {},
            "mechanism_count": sum(file.suffix == ".mod" for file in files),
            "libraries": [str(path.relative_to(root)) for path in libraries],
            "sources": [str(file.relative_to(root)) for file in files if file.is_file()],
        }

    def runtime_source(self, key, name):
        root, files, _ = self.runtime_files(key)
        for path in files:
            if str(path.relative_to(root)) == name and path.is_file() and path.stat().st_size <= 262144:
                if not path.resolve().is_relative_to(root.resolve()):
                    break
                return path.read_text(errors="replace")
        raise KeyError("Runtime source unavailable")

    def listing(self, *, include_sizes=False):
        with self.lock:
            result = {
                "datasets": list(self.entries["datasets"].values()),
                "models": [{**entry, "available": self.available(entry["runtime"]),
                            "point_model": entry["runtime"] in POINT_MODELS}
                           for entry in self.entries["models"].values()],
                "runtimes": [self.runtime_summary(key) for key in self.runtimes],
                "parameters": PARAMETERS,
                "dataset_roots": [str(root) for root in self.roots],
            }
            if include_sizes:
                datasets = self.datasets.copy()
        if include_sizes:
            result["datasets"] = [
                {**entry, "size": datasets[entry["id"]].storage_size}
                for entry in result["datasets"]
            ]
        return result

    def model(self, key):
        if not isinstance(key, str) or key not in self.entries["models"]:
            raise ValueError("Choose a model from the catalog")
        entry = self.entries["models"][key]
        if entry["archived"] or not self.available(entry["runtime"]):
            raise ValueError("Choose an active model with an installed runtime")
        return entry, self.runtimes[entry["runtime"]]

    def source(self, value, kind):
        if kind not in DATA_KINDS:
            raise ValueError("Choose a supported dataset format")
        local = Path(text(value, "Dataset folder", 4096)).expanduser()
        if not local.is_absolute():
            raise ValueError("Enter an absolute folder path on the compute host")
        root = local.resolve()
        if not root.is_dir() or not any(root.is_relative_to(allowed) for allowed in self.roots):
            raise ValueError("The folder must exist inside a configured dataset root")
        paths = {
            "minnie": ("column/nodes.csv", "column/edges.csv", "column/summary.json", "reconstructions/manifest.json"),
            "l23": ("L23_all.csv",),
            CORTICAL_ARCHIVE: ("contacts.csv", "cells.csv"),
        }[kind]
        for name in paths:
            file = root / name
            if not file.is_file() or not file.resolve().is_relative_to(root):
                raise ValueError(f"Dataset folder needs a local {name}")
        dataset = Dataset("validation", root, kind=kind)
        if not dataset.swc.is_dir() or not dataset.swc.resolve().is_relative_to(root):
            raise ValueError("Dataset folder needs SWC files within its own skeleton directory")
        with os.scandir(dataset.swc) as directory:
            files = set()
            for file in directory:
                if not file.name.endswith(".swc"):
                    continue
                if file.is_symlink() and not Path(file.path).resolve().is_relative_to(root):
                    raise ValueError("Dataset folder needs SWC files within its own skeleton directory")
                if file.is_file():
                    files.add(file.name[:-4])
        if not files:
            raise ValueError("Dataset folder needs SWC files within its own skeleton directory")
        if not dataset.minnie:
            with dataset.contacts.open(newline="") as stream:
                fields = set(csv.DictReader(stream).fieldnames or ())
            required = {"pre_pt_root_id", "post_pt_root_id"} | {
                f"{side}_pt_position_{axis}" for side in ("pre", "post") for axis in "xyz"
            }
            if not required.issubset(fields):
                raise ValueError("Archive contacts require neuron IDs and both endpoint coordinates")
        try:
            cells = dataset.cells
            if not cells or any(not re.fullmatch(r"[0-9]{1,20}", key) for key in cells):
                raise ValueError("Expected numeric neuron root IDs")
            if not any(cell["eligible"] for cell in cells.values()):
                raise ValueError("Dataset has no usable geometry")
            if kind == "minnie":
                records = {row["root_id"]: row for row in read_json(root / paths[-1])["records"]}
                if cells.keys() - records.keys() or cells.keys() - files:
                    raise ValueError("Each Minnie node needs a reconstruction manifest entry and SWC file")
            dataset.validate_connectivity()
        except (KeyError, IndexError, OSError, TypeError, ValueError, sqlite3.Error) as error:
            raise ValueError(f"Cannot read the prepared dataset ({error})") from error
        return str(root.resolve())

    def change(self, category, key, body):
        if not isinstance(body, dict) or category not in self.entries:
            raise ValueError("Expected a catalog object")
        # Validate the imported data outside the registry lock.
        source = self.source(body.get("path"), body.get("kind")) if key is None and category == "datasets" else None
        with self.lock:
            existing = self.entries[category].get(key) if key is not None else None
            if key is not None and existing is None:
                raise KeyError("Unknown catalog entry")
            if existing is None:
                key = ("dataset-" if category == "datasets" else "model-") + uuid4().hex[:14]
                existing = {"id": key, "revision": text(body.get("revision"), "Revision", 100), "archived": False}
                if category == "datasets":
                    if any(row["path"] == source and row["kind"] == body["kind"]
                           for row in self.entries["datasets"].values()):
                        raise ValueError("This dataset folder is already registered")
                    existing.update(path=source, kind=body["kind"])
                else:
                    runtime = body.get("runtime")
                    if not isinstance(runtime, str) or not self.available(runtime):
                        raise ValueError("Choose an installed model runtime")
                    existing["runtime"] = runtime
                    existing["overrides"] = validate_overrides(body.get("overrides", {}), runtime)
                    parent = body.get("parent")
                    if parent is not None:
                        if (not isinstance(parent, str) or parent not in self.entries["models"]
                                or self.entries["models"][parent]["runtime"] != runtime):
                            raise ValueError("Choose a parent model that uses the same runtime")
                        existing["parent"] = parent
            elif category == "models" and {"runtime", "revision", "overrides", "parent"} & body.keys():
                raise ValueError("Save electrical changes as a new model revision")
            archived = body.get("archived", existing["archived"])
            if not isinstance(archived, bool):
                raise ValueError("Archive status must be true or false")
            entry = {
                **existing, "archived": archived,
                "name": text(body.get("name", existing.get("name")), "Name", 100),
                "notes": text(body.get("notes", existing.get("notes", "")), "Notes", 2000, required=False),
            }
            if category == "datasets":
                hidden = body.get("hidden", existing.get("hidden", False))
                if not isinstance(hidden, bool) or (hidden and not archived):
                    raise ValueError("Only archived datasets can be hidden")
                entry["hidden"] = hidden
            catalog = {**self.entries, category: {**self.entries[category], key: entry}}
            # Persist before making the new state visible to API requests.
            write(self.path, catalog)
            self.entries = catalog
            if category == "datasets":
                dataset = self.datasets.get(key)
                if dataset:
                    dataset.name = entry["name"]
                else:
                    self.datasets[key] = self.make_dataset(entry)
            return entry
