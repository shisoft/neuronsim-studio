"""Single-compartment baseline models for the Studio experiment runner."""
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
import csv
import json
import time

import numpy as np

if __package__:
    from .model_parameters import LIF_DEFAULTS
else:
    from model_parameters import LIF_DEFAULTS


POINT_MODELS = {
    "hh": {
        "name": "Hodgkin–Huxley (H–H)",
        "solver": "NEURON built-in hh",
        "parameters": {
            "diameter_um": 20.0, "length_um": 20.0, "cm_uf_cm2": 1.0,
            "temperature_c": 6.3, "initial_voltage_mv": -65.0,
            "sodium_reversal_mv": 50.0, "potassium_reversal_mv": -77.0,
            "gna_s_cm2": 0.12, "gk_s_cm2": 0.036, "gl_s_cm2": 0.0003,
            "leak_reversal_mv": -54.3, "spike_detection_mv": 0.0,
        },
    },
    "lif": {
        "name": "Leaky integrate-and-fire (LIF)",
        "solver": "NumPy fixed-step",
        "parameters": LIF_DEFAULTS,
    },
}
DT = 0.025
STRIDE = 4
RISE_MS = 0.5
DECAY_MS = 3.0
DELAY_MS = 1.0
REVERSALS = (0.0, -80.0)


def wiring(source, kind, roots):
    with (source / ("column/edges.csv" if kind == "minnie" else "L23_all.csv")).open() as stream:
        pairs = Counter()
        for row in csv.DictReader(stream):
            pre, post = (row[f"{side}_pt_root_id"] for side in ("pre", "post"))
            if pre in roots and post in roots:
                pairs[roots[pre], roots[post]] += int(row.get("n_syn", 1))
    inhibitory = np.zeros(len(roots), dtype=bool)
    if kind == "minnie":
        with (source / "column/nodes.csv").open() as stream:
            for row in csv.DictReader(stream):
                if row["root_id"] in roots:
                    inhibitory[roots[row["root_id"]]] = row["ei_class"] == "I"
    return pairs, inhibitory


def run_hh(ids, pairs, inhibitory, spec, parameters, threads):
    from neuron import h
    from neuronsim.network import partition_cells
    from neuronsim.recording import PopulationRecording
    from neuronsim.simulation import configure_solver

    h.load_file("stdrun.hoc")
    pc = h.ParallelContext()
    pc.nthread(1)
    cells = {}
    for gid, root in enumerate(ids):
        soma = h.Section(name=f"hh_{gid}")
        soma.L, soma.diam = parameters["length_um"], parameters["diameter_um"]
        soma.cm = parameters["cm_uf_cm2"]
        soma.insert("hh")
        soma.ena, soma.ek = parameters["sodium_reversal_mv"], parameters["potassium_reversal_mv"]
        hh = soma(0.5).hh
        hh.gnabar, hh.gkbar, hh.gl, hh.el = (
            parameters["gna_s_cm2"], parameters["gk_s_cm2"],
            parameters["gl_s_cm2"], parameters["leak_reversal_mv"],
        )
        detector = h.NetCon(soma(0.5)._ref_v, None, sec=soma)
        detector.threshold = parameters["spike_detection_mv"]
        pc.set_gid2node(gid, int(pc.id()))
        pc.cell(gid, detector)
        cells[root] = SimpleNamespace(
            cell_id=root, gid=gid, soma=[soma], sections=[soma],
            segments=[soma(0.5)], detector=detector,
        )

    sections = [cells[root].soma[0] for root in ids]
    receptors = {}
    connections = []
    for (pre, post), count in pairs.items():
        polarity = int(inhibitory[pre])
        key = (post, polarity)
        if key not in receptors:
            synapse = h.Exp2Syn(sections[post](0.5))
            synapse.tau1, synapse.tau2, synapse.e = RISE_MS, DECAY_MS, REVERSALS[polarity]
            receptors[key] = synapse
        connection = pc.gid_connect(pre, receptors[key])
        connection.delay, connection.weight[0] = DELAY_MS, count * spec["weight"]
        connections.append(connection)

    partition = partition_cells(h, pc, SimpleNamespace(by_root=cells), threads)
    configure_solver(h, pc)
    h.dt, h.steps_per_ms, h.celsius = DT, 1 / DT, parameters["temperature_c"]
    stimuli = [h.IClamp(cells[root].soma[0](0.5)) for root in spec["stimulate"]]
    for clamp in stimuli:
        clamp.delay, clamp.dur, clamp.amp = spec["onset"], spec["pulse"], spec["amplitude"]
    recording = PopulationRecording(h, pc, cells)
    h.finitialize(parameters["initial_voltage_mv"])
    partition.verify(h, sections)
    stop = 0
    started = time.perf_counter()
    while stop < spec["duration"]:
        stop = min(stop + 10, spec["duration"])
        pc.psolve(stop)
        print(f"long_protocol: {stop:g}/{spec['duration']:g} ms; solve {time.perf_counter() - started:.2f} s", flush=True)
    return recording.read(DT, STRIDE)


def run_lif(ids, pairs, inhibitory, spec, parameters):
    size = len(ids)
    targets = np.isin(ids, spec["stimulate"]) * spec["amplitude"]
    voltage = np.full(size, parameters["rest_mv"], dtype=float)
    refractory_until = np.zeros(size, dtype=int)
    steps = round(spec["duration"] / DT)
    delay = round(DELAY_MS / DT)
    refractory_steps = round(parameters["refractory_ms"] / DT)
    conductance = np.zeros((2, size))
    rising = np.zeros_like(conductance)
    pending = np.zeros((delay + 1, 2, size))
    decay_factor = np.exp(-DT / DECAY_MS)
    rise_factor = np.exp(-DT / RISE_MS)
    peak = RISE_MS * DECAY_MS / (DECAY_MS - RISE_MS) * np.log(DECAY_MS / RISE_MS)
    scale = 1 / (np.exp(-peak / DECAY_MS) - np.exp(-peak / RISE_MS))
    outgoing = [[] for root in ids]
    for (pre, post), count in pairs.items():
        outgoing[pre].append((post, count * spec["weight"] * scale))

    samples = steps // STRIDE + 1
    times = np.arange(samples) * DT * STRIDE
    recordings = np.empty((size, samples))
    recordings[:, 0] = voltage
    spike_times, spike_roots = [], []
    leak = parameters["leak_us"]
    onset, end = spec["onset"], spec["onset"] + spec["pulse"]
    started = time.perf_counter()
    for step in range(steps):
        t = step * DT
        due = pending[step % len(pending)]
        conductance += due
        rising += due
        due.fill(0)
        excitation, inhibition = np.maximum(conductance - rising, 0)
        total = leak + excitation + inhibition
        current = targets * (max(0, min(t + DT, end) - max(t, onset)) / DT)
        equilibrium = (leak * parameters["rest_mv"] + excitation * REVERSALS[0]
                       + inhibition * REVERSALS[1] + current) / total
        move = (equilibrium - voltage) * -np.expm1(-total * DT / parameters["capacitance_nf"])
        voltage += move * (step >= refractory_until)
        fired = np.flatnonzero(voltage >= parameters["threshold_mv"])
        for index in fired:
            spike_roots.append(ids[index])
            spike_times.append((step + 1) * DT)
            for post, weight in outgoing[index]:
                pending[(step + 1 + delay) % len(pending), int(inhibitory[index]), post] += weight
        refractory_until[fired] = step + 1 + refractory_steps
        voltage[fired] = parameters["reset_mv"]
        conductance *= decay_factor
        rising *= rise_factor
        if (step + 1) % STRIDE == 0:
            recordings[:, (step + 1) // STRIDE] = voltage
        if (step + 1) % round(10 / DT) == 0 or step + 1 == steps:
            print(f"long_protocol: {(step + 1) * DT:g}/{spec['duration']:g} ms; solve {time.perf_counter() - started:.2f} s", flush=True)
    return times, recordings, np.asarray(spike_times), np.asarray(spike_roots, dtype=str)


def run(runtime, manifest, output, threads, overrides):
    spec = manifest["experiment"]
    ids = sorted(spec["simulate"])
    kind = manifest.get("dataset_kind", spec["dataset"])
    pairs, inhibitory = wiring(Path(manifest["data"]), kind, {root: i for i, root in enumerate(ids)})
    model = POINT_MODELS[runtime]
    parameters = {**model["parameters"], **overrides}
    if runtime == "hh":
        parameters["gl_s_cm2"] *= parameters.pop("passive_leak_scale", 1)
    print(f"Starting fixed-step simulation for {len(ids)} cells · {model['solver']}", flush=True)
    if runtime == "hh":
        import neuron

        threads = min(threads, len(ids))
        result = run_hh(ids, pairs, inhibitory, spec, parameters, threads)
        solver_version = neuron.__version__
    else:
        threads = 1
        result = run_lif(ids, pairs, inhibitory, spec, parameters)
        solver_version = np.__version__
    times, voltage, spike_times, spike_roots = result
    if not np.isfinite(voltage).all() or len(times) != round(spec["duration"] / (DT * STRIDE)) + 1:
        raise RuntimeError("Invalid point model recording")
    destination = output / "long_protocol"
    destination.mkdir()
    np.savez_compressed(destination / "recordings.npz", time_ms=times, soma_mv=voltage,
                        root_ids=np.asarray(ids), spike_times_ms=spike_times, spike_root_ids=spike_roots)
    summary = {
        "neurons": len(ids), "segments": len(ids), "threads": threads,
        "duration_ms": spec["duration"], "dt_ms": DT, "record_interval_ms": DT * STRIDE,
        "solver": model["solver"], "solver_version": solver_version, "point_model_parameters": parameters,
        "anatomical_contact_count": pairs.total(), "directed_pairs": len(pairs),
        "conductance_us": spec["weight"], "recorded_neuronal_spikes": len(spike_times),
        "synapse_parameters": {"rise_ms": RISE_MS, "decay_ms": DECAY_MS, "delay_ms": DELAY_MS,
                               "excitatory_reversal_mv": REVERSALS[0], "inhibitory_reversal_mv": REVERSALS[1]},
        "stimulus": {"cells": spec["stimulate"], "amplitude_na": spec["amplitude"],
                     "onset_ms": spec["onset"], "duration_ms": spec["pulse"]},
    }
    (destination / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
