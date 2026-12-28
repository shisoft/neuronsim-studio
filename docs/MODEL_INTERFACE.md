# Studio model interface

The [HTML model interface guide](MODEL_INTERFACE.html) documents the implemented Python worker contract and adapter registration.

## Experiment controls

Built-in multicompartment runtimes expose **Compartment grid** and **Simulation temperature (°C)**. New experiments with temperature support start at 37 °C. Clear the field to use the model preset. For API submissions, omitting `simulation_temperature_c` uses 37 °C and sending `null` selects the model preset. **Full d_lambda (100 Hz)** uses the cable properties of each section and the unreduced `d_lambda = 0.01` grid. It replaces, rather than combines with, **Target compartments per cell**. The solver records the effective temperature and, for a full grid, the realized counts per section. This is a global NEURON temperature; it does not override temperatures that a mechanism defines independently.

The single-compartment Hodgkin–Huxley runtime exposes temperature only. LIF and imported model packages do not get generic settings their runtimes do not implement.

## Import a model from ZIP or Git

On an import-enabled host, open **Catalog → Models → Import model**. Supply a ZIP (up to 8 MiB) or a public HTTPS GitHub repository and optional branch or tag. The package root must contain `studio-runtime.json`:

```json
{"name":"My model","entrypoint":"adapter.py"}
```

Implement `simulate(run)` in the named file and save population recordings and a summary through the [model interface](MODEL_INTERFACE.html). Place optional MOD files directly under `mechanisms/`, with all their local include files beneath the same directory. ZIP entry names are relative to the package root. Imports create a selectable model immediately. Import a revised ZIP as a new model. The catalog source browser displays the snapshot taken at import; the job manifest identifies the exact source used by each run.

New Git jobs fetch the configured ref before Slurm submission. A failed fetch fails submission. One sweep shares one snapshot; retrying a failed sweep attempt retains that snapshot. Studio records the Git commit or ZIP checksum and per-file SHA-256 hashes. Only files under `mechanisms/` contribute to the mechanism content hash. File names participate in hashing, including relative include paths. Changes to Python files outside that directory reuse the existing compatible library.

Workers run packaged models using **rootless Podman**. Configure `runtime_image` with a registry image reference pinned by SHA-256 digest after preloading it into the job user's Podman store on every worker (including autoscaled nodes). Import controls are hidden until an image is configured. The [Containerfile](../tools/runtime/Containerfile) supplies a starting worker environment. Build the Studio worker extension for a compatible architecture, glibc and Python ABI. Provide rootless user namespaces, subordinate IDs, working cgroup delegation and writable job storage. Verify these on a test worker before enabling the feature. The service uses public HTTPS GitHub repositories, Git and Python 3 on the head and shared source and build caches under the Studio state directory.

The worker runs the compiler and simulator offline with read-only package mounts, no added capabilities and private writable output. The simulation can read the selected dataset directory. A shared filesystem supporting inter-node file locks and atomic rename is required. The cache key includes the mechanism inputs, image digest, host architecture and build recipe version. Each successful build publishes one library; concurrent jobs using the same key wait. Compiler output goes to the job log and failed builds are retried on next use.

Before activating the server setting, run `STUDIO_TEST_RUNTIME_IMAGE='registry/name@sha256:…' /path/to/engine/.venv/bin/python tests/package_contract.py` from the shared Studio checkout on a representative worker as the Slurm job user. The isolated replay test compiles a sample mechanism, loads it in the simulator container and verifies the saved voltages. Stage the native Rust worker library at `target/release/libneuronsim_worker.so` first. Use local container storage on the worker and shared storage for Studio's source and mechanism caches.

On the AWS production deployment, open **Catalog → Models → Import model** through the authenticated HTTPS frontend. Slurm loads the digest-pinned OCI image from shared read-only storage. A trusted node bootstrap can install [the worker preparation service](../tools/runtime/install-worker-service.sh) with the OCI directory as its argument. The package worker starts the service on first use. The service prepares rootless Podman for the Ubuntu job user, keeps its image store on the node’s local disk, and checks the image digest. Native Studio models skip this service.
