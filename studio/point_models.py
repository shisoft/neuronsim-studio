"""Single-compartment baseline models for the Studio experiment runner."""
from types import SimpleNamespace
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
        "solver": "NEURON fixed-step LIF",
        "parameters": LIF_DEFAULTS,
    },
}
RISE_MS = 0.5
DECAY_MS = 3.0
DELAY_MS = 1.0
REVERSALS = (0.0, -80.0)


def receptor(h, sections, receptors, post, polarity):
    key = (post, polarity)
    if key not in receptors:
        synapse = h.Exp2Syn(sections[post](0.5))
        synapse.tau1, synapse.tau2, synapse.e = RISE_MS, DECAY_MS, REVERSALS[polarity]
        receptors[key] = synapse
    return receptors[key]


def run_hh(ids, pairs, inhibitory, spec, parameters, threads, recorder, dt, stride):
    from neuron import h
    from neuronsim.network import partition_cells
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
        synapse = receptor(h, sections, receptors, post, int(inhibitory[pre]))
        connection = pc.gid_connect(pre, synapse)
        connection.delay, connection.weight[0] = DELAY_MS, count * spec["weight"]
        connections.append(connection)

    partition = partition_cells(h, pc, SimpleNamespace(by_root=cells), threads)
    configure_solver(h, pc)
    h.dt, h.steps_per_ms, h.celsius = dt, 1 / dt, parameters["temperature_c"]
    stimuli = [h.IClamp(cells[root].soma[0](0.5)) for root in spec["stimulate"]]
    for clamp in stimuli:
        clamp.delay, clamp.dur, clamp.amp = spec["onset"], spec["pulse"], spec["amplitude"]
    recording = recorder(h, pc, cells)
    print("Studio stage: integrating", flush=True)
    h.finitialize(parameters["initial_voltage_mv"])
    partition.verify(h, sections)
    stop = 0
    started = time.perf_counter()
    while stop < spec["duration"]:
        stop = min(stop + 10, spec["duration"])
        pc.psolve(stop)
        print(f"long_protocol: {stop:g}/{spec['duration']:g} ms; solve {time.perf_counter() - started:.2f} s", flush=True)
    return recording.read(dt, stride)


def run_lif(ids, pairs, inhibitory, spec, parameters, dt, stride):
    from neuron import h

    h.load_file("stdrun.hoc")
    pc = h.ParallelContext()
    pc.nthread(1)
    h.CVode().active(0)
    h.secondorder = 0
    h.dt, h.steps_per_ms = dt, 1 / dt
    size = len(ids)
    sections = [h.Section(name=f"lif_{index}") for index in range(size)]
    stimuli = []
    targets = set(spec["stimulate"])
    for root, section in zip(ids, sections, strict=True):
        section.L = section.diam = 20
        segment = section(0.5)
        area = segment.area()
        section.insert("pas")
        # Convert total nF and µS into NEURON's membrane densities.
        section.cm = parameters["capacitance_nf"] / (area * 1e-5)
        segment.pas.g = parameters["leak_us"] / (area * 0.01)
        segment.pas.e = parameters["rest_mv"]
        if root in targets:
            clamp = h.IClamp(segment)
            clamp.delay, clamp.dur, clamp.amp = spec["onset"], spec["pulse"], spec["amplitude"]
            stimuli.append(clamp)

    receptors = {}
    outgoing = [[] for _ in ids]
    for (pre, post), count in pairs.items():
        synapse = receptor(h, sections, receptors, post, int(inhibitory[pre]))
        connection = h.NetCon(None, synapse)
        connection.weight[0] = count * spec["weight"]
        outgoing[pre].append(connection)

    h.finitialize(parameters["rest_mv"])
    pointers, buffer = h.PtrVector(size), h.Vector(size)
    for index, section in enumerate(sections):
        pointers.pset(index, section(0.5)._ref_v)
    voltage = buffer.as_numpy()
    pointers.gather(buffer)
    steps = round(spec["duration"] / dt)
    samples = steps // stride + 1
    times = np.arange(samples) * dt * stride
    recordings = np.empty((size, samples))
    recordings[:, 0] = voltage
    spike_times, spike_roots = [], []
    refractory_until = np.zeros(size, dtype=int)
    refractory_steps = round(parameters["refractory_ms"] / dt)
    print("Studio stage: integrating", flush=True)
    started = time.perf_counter()
    for step in range(1, steps + 1):
        h.fadvance()
        pointers.gather(buffer)
        held = step <= refractory_until
        fired = ~held & (voltage >= parameters["threshold_mv"])
        for index in np.flatnonzero(fired):
            spike_roots.append(ids[index])
            spike_times.append(step * dt)
            for connection in outgoing[index]:
                connection.event(h.t + DELAY_MS)
        refractory_until[fired] = step + refractory_steps
        # Apply the LIF reset at the fixed-step boundary. Synaptic states
        # continue evolving in NEURON throughout the refractory period.
        reset = held | fired
        if reset.any():
            voltage[reset] = parameters["reset_mv"]
            pointers.scatter(buffer)
        if step % stride == 0:
            recordings[:, step // stride] = voltage
        if step % round(10 / dt) == 0 or step == steps:
            print(f"long_protocol: {step * dt:g}/{spec['duration']:g} ms; solve {time.perf_counter() - started:.2f} s", flush=True)
    return times, recordings, np.asarray(spike_times), np.asarray(spike_roots, dtype=str)


def simulate(run):
    import neuron

    spec, runtime = run.experiment, run.runtime
    threads, overrides, worker_io = run.threads, run.overrides, run.io
    dt = run.manifest.get("dt_ms", 0.025)
    stride = round(run.manifest.get("record_interval_ms", 0.1) / dt)
    ids = sorted(spec["simulate"])
    pairs, inhibitory = worker_io.native.load_wiring(run.prepared_dataset / "wiring.json")
    model = POINT_MODELS[runtime]
    parameters = {**model["parameters"], **overrides}
    if runtime == "hh":
        if spec.get("simulation_temperature_c") is not None:
            parameters["temperature_c"] = spec["simulation_temperature_c"]
        parameters["gl_s_cm2"] *= parameters.pop("passive_leak_scale", 1)
    print("Studio stage: building", flush=True)
    print(f"Building {len(ids)} cells · {model['solver']}", flush=True)
    if runtime == "hh":
        threads = min(threads, len(ids))
        result = run_hh(ids, pairs, inhibitory, spec, parameters, threads, worker_io.recording_types()[0], dt, stride)
    else:
        threads = 1
        result = run_lif(ids, pairs, inhibitory, spec, parameters, dt, stride)
    print("Studio stage: saving", flush=True)
    times, voltage, spike_times, spike_roots = result
    if len(times) != round(spec["duration"] / (dt * stride)) + 1:
        raise RuntimeError("Invalid point model recording")
    run.save_population(ids, times, voltage, spike_times, spike_roots)
    summary = {
        "neurons": len(ids), "segments": len(ids), "threads": threads,
        "duration_ms": spec["duration"], "dt_ms": dt, "record_interval_ms": dt * stride,
        "solver": model["solver"], "solver_version": neuron.__version__, "point_model_parameters": parameters,
        "anatomical_contact_count": sum(pairs.values()), "directed_pairs": len(pairs),
        "conductance_us": spec["weight"], "recorded_neuronal_spikes": len(spike_times),
        "synapse_parameters": {"rise_ms": RISE_MS, "decay_ms": DECAY_MS, "delay_ms": DELAY_MS,
                               "excitatory_reversal_mv": REVERSALS[0], "inhibitory_reversal_mv": REVERSALS[1]},
        "stimulus": {"cells": spec["stimulate"], "amplitude_na": spec["amplitude"],
                     "onset_ms": spec["onset"], "duration_ms": spec["pulse"]},
    }
    run.save_summary(**summary)
