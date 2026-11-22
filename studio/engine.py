"""Run a resolved Studio experiment using the installed NeuronSim engine."""
import argparse
from dataclasses import replace
import hashlib
import csv
import importlib.util
import json
import os
from pathlib import Path
import sys


def subset_csv(source, target, include):
    with source.open(newline="") as stream, target.open("w", newline="") as out:
        reader = csv.DictReader(stream)
        writer = csv.DictWriter(out, fieldnames=reader.fieldnames)
        writer.writeheader()
        writer.writerows(row for row in reader if include(row))


def run(manifest, output, threads):
    output.mkdir(parents=True, exist_ok=True)
    os.environ.update(NEURON_MODULE_OPTIONS="-nogui", OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1")
    engine = Path(manifest["engine"])
    sys.path[:0] = [str(engine), str(engine / "tools")]
    from neuronsim import config, network, simulation

    spec = manifest["experiment"]
    roots = set(spec["simulate"])
    source = Path(manifest["data"])
    for folder, hashes in ((source, manifest["input_sha256"]), (Path("/"), manifest.get("model_sha256", {}))):
        for name, expected in hashes.items():
            if hashlib.sha256((folder / name).read_bytes()).hexdigest() != expected:
                raise RuntimeError(f"Experiment input changed after submission ({name})")
    preset = config.PARAMETERS
    custom = None
    if manifest.get("model_runtime", spec["model"]) != "published":
        custom_dir = Path(manifest["custom_launcher"]).parent
        sys.path.insert(0, str(custom_dir))
        original = custom_dir / "original_mods"
        if original.is_dir():
            os.environ["NEURONSIM_ORIGINAL_MODS"] = str(original)
        loader = importlib.util.spec_from_file_location("studio_custom_model", manifest["custom_launcher"])
        custom = importlib.util.module_from_spec(loader)
        loader.loader.exec_module(custom)
        network.load_published_model = simulation.load_published_model = custom.load_custom_model
        simulation.PROFILE = Path(manifest["custom_launcher"]).with_name("cell_no_field.py")

    if manifest.get("dataset_kind", spec["dataset"]) == "l23":
        import run_l23

        run_l23.ROOT = engine
        inputs = output / "_inputs"
        morphology = inputs / "SWC_L23"
        morphology.mkdir(parents=True)
        (inputs / "L23_all.csv").symlink_to(source / "L23_all.csv")
        for root in roots:
            (morphology / f"{root}.swc").symlink_to(source / "SWC_L23" / f"{root}.swc")

        def choose(valid, _contacts, _limit):
            if valid != roots:
                raise RuntimeError("Resolved L2/3 selection contains unusable cells")
            target, = spec["stimulate"]
            return [target, *sorted(valid - {target})]

        run_l23.choose_cells = choose
        sys.argv = [str(engine / "tools/run_l23.py"), "--original-family", "--data", str(inputs),
                    "--output", str(output / "long_protocol"), "--threads", str(threads),
                    "--duration", str(spec["duration"]), "--amplitude", str(spec["amplitude"]),
                    "--synaptic-weight", str(spec["weight"]), "--max-cells", "0"]
        run_l23.main()
    else:
        from neuronsim.cli import parse_args

        inputs = output / "_inputs"
        inputs.mkdir()
        data = source / "column"
        subset_csv(data / "nodes.csv", inputs / "nodes.csv", lambda r: r["root_id"] in roots)
        subset_csv(data / "edges.csv", inputs / "edges.csv",
                   lambda r: r["pre_pt_root_id"] in roots and r["post_pt_root_id"] in roots)
        (inputs / "summary.json").symlink_to(data / "summary.json")
        stimulus = inputs / "stimulus.json"
        stimulus.write_text(json.dumps({"stimulus": {"cells": spec["stimulate"]}}))
        branch = inputs / "branch_roots.json"
        branch.write_text(json.dumps(spec["branches"]))
        settings = replace(preset, contact_conductance_us=spec["weight"])
        network.PARAMETERS = simulation.PARAMETERS = settings
        simulation.make_protocols = lambda _args, cells: [
            config.Protocol("long_protocol", cells, spec["amplitude"], spec["onset"],
                            spec["pulse"], spec["duration"])
        ]
        args = parse_args(["--data", str(inputs), "--morphologies", str(source / "reconstructions"),
                           "--output", str(output), "--duration-ms", str(spec["duration"]),
                           "--threads", str(threads), "--stimulus-reference", str(stimulus),
                           "--branch-roots", str(branch), "--inhibition"])
        simulation.run(args)
    if custom:
        custom.annotate(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--threads", type=int, required=True)
    options = parser.parse_args()
    run(json.loads(options.manifest.read_text()), options.output.resolve(), options.threads)
