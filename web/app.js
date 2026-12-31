"use strict";

const $ = (selector) => document.querySelector(selector);
const page = $("#page");
if (location.port === "8080") {
  $(".top-label").textContent = "Test workspace";
  $(".top-label").style.color = "var(--amber)";
}
const familiar = [
  "864691135395143157",
  "864691136444943747",
  "864691135561619681",
];
const deepLink = new URLSearchParams(location.search);
const initialReplayTime = Number(deepLink.get("t"));
const state = {
  catalog: null,
  datasets: {},
  dataset: null,
  selected: {},
  replayId: deepLink.get("run"),
  activeJob: deepLink.get("job"),
  catalogEdit: deepLink.get("model"),
  catalogRuntime: deepLink.get("runtime"),
  catalogTab: ["models", "runtimes"].includes(deepLink.get("catalog"))
    ? deepLink.get("catalog")
    : "datasets",
  drafts: {},
  sweepDrafts: {},
  runList: [],
  view: "",
  showSkeletons: false,
  showProbeSignals: true,
  showSynapses: { pre: true, post: true },
  search: "",
  kind: "",
  cellSort: null,
  limit: 80,
  yaw: -0.17,
  pitch: 0.12,
  panX: 0,
  panY: 0,
  zoom: 1,
  detail: null,
  neighbors: "incoming",
  time: location.hash === "#replay" && deepLink.has("run") && Number.isFinite(initialReplayTime)
    ? Math.max(0, initialReplayTime)
    : 0,
};
const numbers = new Intl.NumberFormat("en-US");
const esc = (value) =>
  String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
const fmt = (n) => numbers.format(n);
const route = (name) => {
  if (location.hash === "#" + name) render();
  else location.hash = name;
};
const options = (rows, current) =>
  rows
    .map(
      ([key, label]) =>
        `<option value="${esc(key)}"${key === current ? " selected" : ""}>${esc(label)}</option>`,
    )
    .join("");
const button = (label, attrs = "", cls = "") =>
  `<button class="btn ${cls}" ${attrs}>${label}</button>`;
const header = (title, caption, right = "") =>
  `<section class="page-head"><div><h1>${title}</h1><p>${esc(caption)}</p></div>${right}</section>`;
const panel = (title, body, right = "") =>
  `<section class="panel"><div class="panel-title"><h2>${title}</h2>${right}</div>${body}</section>`;
const colors = { 1: "#ffe6ae", 2: "#5789f5", 3: "#b9df63", 4: "#78cdff" };
const synapseColors = { pre: "#ff75c5", post: "#ffaf58" };
const somaColors = {
  E: "#66cfcf",
  I: "#b294ff",
  unknown: "#8297b6",
  unrecorded: "#40516a",
};
const data = () => state.datasets[state.dataset];
const selected = () => state.selected[state.dataset];
const currentCell = () => data()?.index[selected()];
const cellUrl = (root) => `/api/datasets/${state.dataset}/${root}`;
const resultUrl = (id, resource) => `/api/runs/${id}/${resource}`;
const activeStates = new Set([
  "CREATED",
  "SUBMITTING",
  "RUNNING",
  "QUEUED",
  "PENDING",
  "CONFIGURING",
  "COMPLETING",
  "SUSPENDED",
  "UNKNOWN",
]);
let epoch = 0,
  toastTimer,
  pollTimer,
  replayTimer,
  estimateTimer,
  frameTimer;
let viewCanvas,
  transform,
  renderedSomas = [];
let pendingSoma;
const somaDoubleClickMs = 500;

async function api(url, value) {
  const response = await fetch(
    url,
    value === undefined
      ? {}
      : {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(value),
        },
  );
  const json = await response.json();
  if (!response.ok)
    throw Error(json.error || `Request failed (${response.status})`);
  return json;
}
function toast(message) {
  const node = $("#toast");
  node.textContent = message;
  node.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    node.hidden = true;
  }, 5300);
}
const handle = (operation) => async (event) => {
  try {
    await operation(event);
  } catch (error) {
    toast(error.message);
  }
};
const runsFor = () => [
  ...state.runList
    .filter(
      (r) => r.experiment.dataset === state.dataset && r.state === "COMPLETED",
    )
    .map((r) => ({
      id: r.id,
      model: r.experiment.model,
      title: `${r.experiment.name || "Experiment"} · ${r.id.slice(0, 8)}`,
    })),
  ...state.catalog.references
    .filter((r) => r.dataset === state.dataset)
    .map((r) => ({
      ...r,
      title: r.title ?? (
        r.model === "published"
          ? "Reference · ModelDB 241165"
          : "Reference · Downloaded mechanisms"),
    })),
];
const usableModels = () =>
  state.catalog.models.filter((model) => model.available && !model.archived);
const modelLabel = (id) =>
  state.catalog.models.find((model) => model.id === id)?.name || id;
const archivedDataset = () =>
  state.catalog.datasets.find((dataset) => dataset.id === state.dataset)
    ?.archived;
function fillDatasetPicker() {
  const datasets = state.catalog.datasets.filter((dataset) => !dataset.hidden);
  const current = state.catalog.datasets.find((dataset) => dataset.id === state.dataset);
  $("#dataset").innerHTML = options(
    datasets.map((d) => [
      d.id,
      d.name + (d.archived ? " (archived)" : ""),
    ]),
    state.dataset,
  );
  if (current?.hidden) {
    const historical = new Option(current.name + " (archived)", current.id, true, true);
    historical.disabled = true;
    $("#dataset").prepend(historical);
  }
}
const nameFor = (id) => runsFor().find((r) => r.id === id)?.title || id;

async function loadDataset() {
  const key = state.dataset;
  if (!state.datasets[key]) {
    const payload = await api("/api/datasets/" + key);
    payload.index = Object.fromEntries(payload.cells.map((c) => [c.id, c]));
    state.datasets[key] = payload;
  }
  const dataset = state.datasets[key];
  if (!Object.hasOwn(dataset.index, state.selected[key])) {
    state.selected[key] =
      key === "minnie" && dataset.index[familiar[0]]
        ? familiar[0]
        : dataset.cells.find((cell) => cell.eligible)?.id;
  }
}
async function choose(root) {
  if (!data().index[root]) return;
  state.selected[state.dataset] = root;
  state.detail = null;
  if (["replay", "compare"].includes(state.view)) stopReplay();
  await render();
}
function exampleExperiment() {
  const example = state.catalog.example;
  if (!example?.experiment) return null;
  const { dataset, model } = example.experiment;
  const entry = state.catalog.datasets.find((d) => d.id === dataset && !d.archived && !d.hidden);
  if (!entry || !usableModels().some((m) => m.id === model)) return null;
  return { ...example, datasetName: entry.name };
}

function defaultDraft() {
  const defaults = state.catalog.experiment_defaults[data().kind];
  const example = exampleExperiment()?.experiment;
  if (example?.dataset === state.dataset) {
    const initial = structuredClone(example);
    initial.simulate = data().cells.filter(cell => cell.eligible).map(cell => cell.id);
    initial.simulation_temperature_c = defaults.simulation_temperature_c;
    const preferred = usableModels().find(m => m.id === defaults.model);
    if (["marks-model", "downloaded"].includes(preferred?.runtime) && initial.model !== preferred.id) {
      initial.model = preferred.id;
      initial.threads = defaults.threads;
      initial.name = "";
    }
    return initial;
  }
  const minnie = data().kind === "minnie";
  const roots = data()
    .cells.filter((cell) => cell.eligible)
    .map((cell) => cell.id);
  const first =
    [selected(), ...(minnie ? familiar : [])].find(
      (root) => data().index[root]?.eligible,
    ) ?? roots[0];
  const targets = first ? [first] : [];
  return {
    ...defaults,
    dataset: state.dataset,
    simulate: roots,
    stimulate: targets,
    branches: minnie ? [...targets] : [],
    name: "",
  };
}
function layoutLabel(plan) {
  const { ranks, threads_per_rank: threads, total_cpus: cpus } = plan;
  const processes = ranks === 1 ? "1 process" : `${ranks} MPI ranks`;
  return `${processes} × ${threads} thread${threads === 1 ? "" : "s"} · ${cpus} CPU${cpus === 1 ? "" : "s"}`;
}

function draft() {
  return (state.drafts[state.dataset] ||= defaultDraft());
}

function canvasSize(canvas) {
  const ratio = Math.min(devicePixelRatio || 1, 2);
  const width = canvas.clientWidth,
    height = canvas.clientHeight;
  if (!width || !height) return null;
  if (
    canvas.width !== Math.round(width * ratio) ||
    canvas.height !== Math.round(height * ratio)
  ) {
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
  }
  const ctx = canvas.getContext("2d");
  ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
  ctx.clearRect(0, 0, width, height);
  return { ctx, w: width, h: height };
}
const voltageColor = (v) => {
  if (!Number.isFinite(v)) return "#4b6176";
  const f = Math.min(1, Math.max(0, (v + 85) / 115));
  return `hsl(${236 - f * 204} 86% ${52 + f * 10}%)`;
};
function makeTransform(points) {
  const min = [Infinity, Infinity, Infinity],
    max = [-Infinity, -Infinity, -Infinity];
  for (const point of points)
    for (let i = 0; i < 3; i++) {
      min[i] = Math.min(min[i], point[i]);
      max[i] = Math.max(max[i], point[i]);
    }
  return {
    center: min.map((v, i) => (v + max[i]) / 2),
    span: Math.max(1, ...max.map((v, i) => v - min[i])),
  };
}

function centerMap() {
  state.focusedTransform = null;
  state.panX = 0;
  state.panY = 0;
  state.zoom = 1;
}

function projectSomas({ center, span }, w, h, camera) {
  const scale = ((Math.min(w, h) * 0.84) / span) * camera.zoom;
  const cy = Math.cos(camera.yaw),
    sy = Math.sin(camera.yaw);
  const cp = Math.cos(camera.pitch),
    sp = Math.sin(camera.pitch);
  return ([a, b, c]) => {
    const x = a - center[0],
      y = b - center[1],
      z = c - center[2];
    return [
      w * 0.5 + camera.panX + (cy * x - sy * z) * scale,
      h * 0.52 + camera.panY + (cp * y - sp * (sy * x + cy * z)) * scale,
    ];
  };
}

// The background uses reduced paths; the selected cell uses its full SWC.
let skeletonLayer;
function loadSkeletonLayer() {
  const dataset = data();
  if (skeletonLayer?.dataset !== dataset) {
    const count = Math.min(2048, dataset.cells.length);
    const ids = Array.from({length: count}, (_, i) =>
      dataset.cells[Math.floor(i * dataset.cells.length / count)].id);
    skeletonLayer = {dataset, ids, paths: [], canvas: document.createElement("canvas")};
  }
  const layer = skeletonLayer;
  const visible = () => state.showSkeletons && state.view === "explore" &&
    data() === dataset && skeletonLayer === layer;
  if (layer.loading || !visible()) return;
  async function load() {
    layer.loading = true;
    try {
      while (visible() && layer.paths.length < layer.ids.length) {
        const ids = layer.ids.slice(layer.paths.length, layer.paths.length + 32);
        const paths = await api(`/api/datasets/${dataset.id}/skeleton-outlines?ids=${encodeURIComponent(ids.join(","))}`);
        layer.paths.push(...paths);
        if (visible()) drawMorph();
      }
    } catch (error) {
      if (visible()) toast("Could not load background skeletons: " + error.message);
    } finally {
      layer.loading = false;
    }
  }
  load();
}
function drawSkeletonLayer(ctx, project, w, h) {
  const layer = skeletonLayer;
  if (layer?.dataset === data()) {
    const raster = layer.canvas;
    const key = [w, h, ...transform.center, transform.span, state.yaw, state.pitch, state.zoom, state.panX, state.panY].join(",");
    if (layer.key !== key) {
      raster.width = Math.ceil(w);
      raster.height = Math.ceil(h);
      layer.key = key;
      layer.drawn = 0;
    }
    const background = raster.getContext("2d");
    for (let i = layer.drawn; i < layer.paths.length; i++) {
      background.beginPath();
      for (const path of layer.paths[i]) {
        background.moveTo(...project(path[0]));
        for (let j = 1; j < path.length; j++) background.lineTo(...project(path[j]));
      }
      background.strokeStyle = "#7a96a6";
      background.lineWidth = .7;
      background.stroke();
    }
    layer.drawn = layer.paths.length;
    ctx.globalAlpha = .22;
    ctx.drawImage(raster, 0, 0);
    ctx.globalAlpha = 1;
    const status = $("#outline-count");
    if (status) status.textContent = `${fmt(layer.drawn)} / ${fmt(layer.ids.length)} outlines${layer.ids.length < data().cells.length ? " sampled" : ""}`;
  }

}

function pickSkeletonAt(x, y, canvas) {
  const layer = skeletonLayer;
  if (layer?.dataset !== data()) return null;
  const project = projectSomas(transform, canvas.clientWidth, canvas.clientHeight, state);
  let best = 4 ** 2, root = null;
  function check(id, a, b) {
    const dx = b[0] - a[0], dy = b[1] - a[1];
    const length = dx * dx + dy * dy;
    const t = length ? clamp(((x - a[0]) * dx + (y - a[1]) * dy) / length, 0, 1) : 0;
    const distance = (x - a[0] - t * dx) ** 2 + (y - a[1] - t * dy) ** 2;
    if (distance < best) {
      root = id;
      best = distance;
    }
  }
  const detail = state.detail;
  if (detail?.id === selected()) {
    const points = detail.points.map(project);
    detail.parents.forEach((parent, i) => {
      if (parent >= 0) check(detail.id, points[parent], points[i]);
    });
  }
  for (let i = 0; i < layer.drawn; i++) {
    for (const path of layer.paths[i]) {
      let previous = project(path[0]);
      for (let j = 1; j < path.length; j++) {
        const point = project(path[j]);
        check(layer.ids[i], previous, point);
        previous = point;
      }
    }
  }
  return root;
}

// One recorded polyline per voltage row, in the order stored by NEURON.
let replayProbes = null;
const branchStops = [
  [-80, 52, 78, 152, .48], [-72, 49, 74, 99, .38], [-69, 43, 60, 77, .32],
  [-65, 45, 65, 84, .35], [-55, 91, 176, 122, .80],
  [0, 204, 206, 97, 1], [52, 255, 225, 115, 1],
];
const branchPalette = Array.from({length: 133}, (_, index) => {
  const mv = index - 80;
  const hi = branchStops.findIndex(stop => stop[0] >= mv);
  const a = branchStops[Math.max(0, hi - 1)], b = branchStops[hi];
  const t = (mv - a[0]) / (b[0] - a[0] || 1);
  const values = a.slice(1).map((value, i) => value + t * (b[i + 1] - value));
  return `rgba(${values.join(",")})`;
});
function drawProbeSignals(ctx, project, w, h) {
  const layer = replayProbes;
  const voltages = state.frame?.branch;
  if (!layer || !state.showProbeSignals || voltages?.length !== layer.points.length) return;
  const key = [w,h,...transform.center,transform.span,state.yaw,state.pitch,state.zoom,state.panX,state.panY].join(",");
  if (layer.key !== key) {
    layer.paths = layer.points.map(points => {
      const path = new Path2D();
      if (points.length) path.moveTo(...project(points[0]));
      for (let j = 1; j < points.length; j++) path.lineTo(...project(points[j]));
      return path;
    });
    layer.key = key;
  }
  ctx.save();
  ctx.lineWidth = 1.5;
  ctx.lineCap = "round";
  for (let i = 0; i < voltages.length; i++) {
    ctx.strokeStyle = branchPalette[clamp(Math.round(voltages[i]) + 80, 0, 132)];
    ctx.stroke(layer.paths[i]);
  }
  ctx.restore();
}

function drawFieldVector(ctx, camera, field, x, y, radius, color) {
  const project = projectSomas(
    { center: [0, 0, 0], span: 0.84 }, radius, radius,
    { yaw: camera.yaw, pitch: camera.pitch, zoom: 1, panX: -radius / 2, panY: -radius * 0.52 },
  );
  ctx.save();
  ctx.translate(x, y);
  ctx.font = "bold 11px sans-serif";
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  ctx.lineWidth = 1;
  for (const [i, axis] of ["X", "Y", "Z"].entries()) {
    const unit = [0, 0, 0];
    unit[i] = 1;
    const [ax, ay] = project(unit);
    ctx.strokeStyle = "#53677f";
    ctx.beginPath();
    ctx.moveTo(-ax, -ay);
    ctx.lineTo(ax, ay);
    ctx.stroke();
    if (Math.hypot(ax, ay) > 15) {
      ctx.fillStyle = "#b9cce0";
      ctx.fillText("+" + axis, 1.22 * ax, 1.22 * ay);
    }
  }
  const strength = Math.hypot(...field);
  if (strength > 0 && Number.isFinite(strength)) {
    const direction = field.map(v => v / strength);
    const [dx, dy] = project(direction);
    const depth = Math.cos(camera.pitch) * (Math.sin(camera.yaw) * direction[0] + Math.cos(camera.yaw) * direction[2])
      + Math.sin(camera.pitch) * direction[1];
    ctx.strokeStyle = ctx.fillStyle = color;
    ctx.lineWidth = 2.5;
    ctx.lineCap = "round";
    ctx.beginPath();
    if (Math.abs(depth) > 0.995) {
      ctx.arc(0, 0, 9, 0, 2 * Math.PI);
      ctx.stroke();
      ctx.beginPath();
      if (depth > 0) {
        ctx.moveTo(-4, -4); ctx.lineTo(4, 4);
        ctx.moveTo(4, -4); ctx.lineTo(-4, 4);
        ctx.stroke();
      } else {
        ctx.arc(0, 0, 3, 0, 2 * Math.PI);
        ctx.fill();
      }
    } else {
      ctx.rotate(Math.atan2(dy, dx));
      const length = Math.hypot(dx, dy);
      ctx.moveTo(0, 0);
      ctx.lineTo(length, 0);
      ctx.stroke();
      ctx.beginPath();
      ctx.moveTo(length, 0);
      ctx.lineTo(length - 9, -5);
      ctx.lineTo(length - 9, 5);
      ctx.closePath();
      ctx.fill();
      ctx.beginPath();
      ctx.arc(0, 0, 3, 0, Math.PI * 2);
      ctx.fill();
    }
  }
  ctx.restore();
}

const zeroFieldLabel = "0 V/m (Control)";
function fieldLabel(vector) {
  return Math.hypot(...vector) === 0 ? zeroFieldLabel : vector.join(", ") + " V/m";
}

function connectFieldPreview(field) {
  const canvas = $("#field-direction");
  const output = $("#field-strength");
  const camera = { yaw: -0.55, pitch: 0.4, zoom: 1, panX: 0, panY: 0 };
  function draw() {
    const surface = canvasSize(canvas);
    if (!surface) return;
    const { ctx, w, h } = surface;
    drawFieldVector(ctx, camera, field, w / 2, h / 2, Math.min(w, h) * 0.38, "#ffcf63");
    const strength = Math.hypot(...field);
    output.textContent = !Number.isFinite(strength) ? "Enter all three components"
      : strength === 0 ? zeroFieldLabel : `|E| = ${Number(strength.toPrecision(4))} V/m`;
  }
  const resize = new ResizeObserver(() => {
    if (canvas.isConnected) draw();
    else resize.disconnect();
  });
  resize.observe(canvas);
  canvas.onpointerdown = (event) => canvas.setPointerCapture(event.pointerId);
  canvas.onpointermove = (event) => {
    if (!canvas.hasPointerCapture(event.pointerId)) return;
    camera.yaw += event.movementX * 0.012;
    camera.pitch += event.movementY * 0.012;
    draw();
  };
  canvas.onkeydown = (event) => {
    const delta = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[event.key];
    if (!delta) return;
    event.preventDefault();
    camera.yaw += delta[0] * 0.1;
    camera.pitch += delta[1] * 0.1;
    draw();
  };
  draw();
  return draw;
}

function drawField(ctx, field, window, time, top, width, height) {
  const control = Math.hypot(...field) === 0;
  const active = !control && time >= window.start && time < window.end;
  const color = active ? "#ffcf63" : "#92a4b8";
  const size = Math.min(146, width - 24, height - top - 12);
  if (size < 82) return;
  const radius = (size - 28) * 0.37;
  ctx.save();
  ctx.translate(12, top);
  ctx.fillStyle = "#101a28e6";
  ctx.beginPath();
  ctx.roundRect(0, 0, size, size, 9);
  ctx.fill();
  drawFieldVector(ctx, state, field, size / 2, (size - 24) / 2, radius, color);
  ctx.fillStyle = color;
  ctx.textAlign = "center";
  ctx.font = "bold 12px sans-serif";
  const strength = Number(Math.hypot(...field).toPrecision(3));
  ctx.fillText(control ? zeroFieldLabel : `E ${active ? "On" : "Off"} · ${strength} V/m`, size / 2, size - 10, size - 10);
  ctx.restore();
}

function drawMorph() {
  if (!viewCanvas?.isConnected || !transform) return;
  const size = canvasSize(viewCanvas);
  if (!size) return;
  const { ctx, w, h } = size;
  const spikeRing = (x, y, radius) => {
    ctx.strokeStyle = "#fff0b7";
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.arc(x, y, radius, 0, 7);
    ctx.stroke();
  };
  const scale = ((Math.min(w, h) * 0.84) / transform.span) * state.zoom;
  const project = projectSomas(transform, w, h, state);
  renderedSomas = [];
  const selectedRoot = pendingSoma?.root ?? selected();
  if (state.view === "explore" && state.showSkeletons) drawSkeletonLayer(ctx, project, w, h);
  if (state.view === "replay") drawProbeSignals(ctx, project, w, h);
  const activeSomas = [];
  for (const item of data().cells) {
    const [x, y] = project(item.position);
    renderedSomas.push([x, y, item.id]);
    const idx = state.voltageIndex?.[item.id];
    const voltage =
      state.view === "replay" ? state.frame?.soma[idx] : undefined;
    ctx.fillStyle =
      state.view === "replay"
        ? idx === undefined
          ? somaColors.unrecorded
          : voltageColor(voltage)
        : somaColors[item.ei] || somaColors.unknown;
    ctx.globalAlpha =
      item.id === selectedRoot ||
      (state.view === "replay" && idx !== undefined)
        ? 1
        : 0.76;
    ctx.beginPath();
    ctx.arc(
      x,
      y,
      item.id === selectedRoot ? 4 : voltage > -40 ? 3.5 : 2,
      0,
      7,
    );
    ctx.fill();
    if (state.view === "replay" && state.frame?.recentSpikes.has(item.id))
      activeSomas.push([x, y, voltage]);
    if (item.id === selectedRoot) {
      ctx.strokeStyle = "#fff";
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.arc(x, y, 7, 0, 7);
      ctx.stroke();
    }
  }
  ctx.globalAlpha = 1;
  for (const [x, y, voltage] of activeSomas) {
    spikeRing(x, y, 5.5);
    ctx.fillStyle = voltageColor(voltage);
    ctx.beginPath();
    ctx.arc(x, y, 3.5, 0, 7);
    ctx.fill();
  }
  if (state.view === "explore" && state.showSkeletons && state.detail?.id === selectedRoot) {
    const cell = state.detail;
    ctx.lineCap = "round";
    ctx.lineJoin = "round";
    const points = cell.points.map(project);
    for (const type of [2, 3, 4, 1]) {
      ctx.strokeStyle = colors[type];
      ctx.globalAlpha = .95;
      ctx.lineWidth = type === 2 ? 1.15 : 1.5;
      ctx.beginPath();
      cell.parents.forEach((parent, i) => {
        if (parent >= 0 && cell.types[i] === type) {
          ctx.moveTo(...points[parent]);
          ctx.lineTo(...points[i]);
        }
      });
      ctx.stroke();
    }
    ctx.globalAlpha = 1;
    for (const side of ["pre", "post"]) {
      if (!state.showSynapses[side]) continue;
      ctx.beginPath();
      for (const point of state.synapses?.[side] || []) {
        const [x, y] = project(point);
        if (side === "pre") {
          ctx.moveTo(x, y - 3.5);
          ctx.lineTo(x + 3.5, y);
          ctx.lineTo(x, y + 3.5);
          ctx.lineTo(x - 3.5, y);
          ctx.closePath();
        } else {
          ctx.moveTo(x + 3, y);
          ctx.arc(x, y, 3, 0, Math.PI * 2);
        }
      }
      ctx.fillStyle = synapseColors[side];
      ctx.strokeStyle = "#111b2a";
      ctx.lineWidth = 1;
      ctx.fill();
      ctx.stroke();
    }
    const soma = cell.types.indexOf(1);
    if (soma >= 0) {
      const [x, y] = project(cell.points[soma]);
      ctx.shadowBlur = 14;
      ctx.shadowColor = "#8efddd";
      ctx.fillStyle = colors[1];
      ctx.beginPath();
      ctx.arc(x, y, 4.5, 0, 7);
      ctx.fill();
      ctx.shadowBlur = 0;
    }
  }
  const suggested = 50 / scale,
    power = 10 ** Math.floor(Math.log10(suggested)),
    unit = power * Math.max(1, Math.floor(suggested / power));
  ctx.strokeStyle = "#a4b9cc";
  ctx.fillStyle = "#a4b9cc";
  ctx.lineWidth = 1;
  ctx.font = "11px monospace";
  const x = 18,
    y = 28 + $(".map-toolbar").offsetHeight;
  ctx.beginPath();
  ctx.moveTo(x, y - 5);
  ctx.lineTo(x, y);
  ctx.lineTo(x + unit * scale, y);
  ctx.lineTo(x + unit * scale, y - 5);
  ctx.stroke();
  ctx.fillText(`${Number(unit.toPrecision(2))} µm`, x, y - 9);
  const field = viewCanvas.field;
  if (field) drawField(ctx, field.vector, field.window, state.time, y + 8, w, h);
}
function clearSomaPick() {
  if (pendingSoma) clearTimeout(pendingSoma.timer);
  pendingSoma = null;
}

async function pickSoma(root, time) {
  if (state.view === "replay") return choose(root);
  const previous = pendingSoma;
  clearSomaPick();
  if (previous?.root === root && time - previous.time <= somaDoubleClickMs) {
    state.showSkeletons = true;
    centerMap();
    await choose(root);
    if (state.view === "explore" && state.detail?.id === root) {
      state.focusedTransform = transform = makeTransform(state.detail.points);
      drawMorph();
    }
    return;
  }
  // Keep the canvas in place during the double-click window. Rendering the
  // inspector immediately would replace it between the two pointer events.
  pendingSoma = {
    root,
    time,
    timer: setTimeout(
      handle(async () => {
        clearSomaPick();
        await choose(root);
      }),
      somaDoubleClickMs,
    ),
  };
  drawMorph();
}

function mapCameraControls() {
  return `<div class="row map-camera-controls" role="group" aria-label="Map camera">
    ${button("−", 'type="button" data-map-zoom="-1" aria-label="Zoom out"', "small")}
    ${button("+", 'type="button" data-map-zoom="1" aria-label="Zoom in"', "small")}
    ${button("Rotate", 'type="button" data-map-rotate aria-pressed="false" aria-label="Rotate when dragging"', "small")}
  </div>`;
}
function connectMapCamera(root, zoom) {
  const rotate = root.querySelector("[data-map-rotate]");
  rotate.onclick = () =>
    rotate.setAttribute(
      "aria-pressed",
      String(rotate.getAttribute("aria-pressed") !== "true"),
    );
  root.querySelectorAll("[data-map-zoom]").forEach((control) => {
    control.onclick = () => zoom(1.3 ** Number(control.dataset.mapZoom));
  });
  return () => rotate.getAttribute("aria-pressed") === "true";
}
function attachMorph() {
  viewCanvas = $("#morph");
  if (!viewCanvas) return;
  const capture = viewCanvas;
  const rotateDrag = connectMapCamera($(".map-toolbar"), (factor) => {
    state.zoom = clamp(state.zoom * factor, 0.35, 6);
    drawMorph();
  });
  const resize = new ResizeObserver(() => drawMorph());
  resize.observe(capture);
  capture.addEventListener("studio-dispose", () => resize.disconnect(), {
    once: true,
  });
  transform = (state.view === "explore" && state.focusedTransform) ||
    makeTransform(data().cells.map(c => c.position));
  let drag;
  capture.onpointerdown = (e) => {
    if (!e.isPrimary || e.button !== 0) return;
    drag = { id: e.pointerId, x: e.clientX, y: e.clientY, moved: false };
    capture.setPointerCapture(e.pointerId);
  };
  capture.onpointermove = (e) => {
    if (e.pointerId !== drag?.id) return;
    const dx = e.clientX - drag.x,
      dy = e.clientY - drag.y;
    if (!drag.moved && Math.hypot(dx, dy) < 4) return;
    if (!drag.moved) clearSomaPick();
    drag.x = e.clientX;
    drag.y = e.clientY;
    drag.moved = true;
    if (e.shiftKey || rotateDrag()) {
      state.yaw += dx * 0.011;
      state.pitch += dy * 0.011;
    } else {
      state.panX += dx;
      state.panY += dy;
    }
    drawMorph();
  };
  capture.onpointerup = handle(async (e) => {
    if (e.pointerId !== drag?.id) return;
    const wasClick = !drag.moved;
    drag = null;
    if (!wasClick) return;
    const box = capture.getBoundingClientRect();
    let best = 9,
      root;
    for (const [x, y, id] of renderedSomas) {
      const distance = Math.hypot(
        x - e.clientX + box.left,
        y - e.clientY + box.top,
      );
      if (distance < best) {
        best = distance;
        root = id;
      }
    }
    if (!root && state.view === "explore" && state.showSkeletons)
      root = pickSkeletonAt(e.clientX - box.left, e.clientY - box.top, capture);
    if (root) await pickSoma(root, e.timeStamp);
    else {
      clearSomaPick();
      drawMorph();
    }
  });
  capture.onlostpointercapture = (e) => {
    if (e.pointerId === drag?.id) drag = null;
  };
  capture.onwheel = (e) => {
    e.preventDefault();
    state.zoom = Math.min(
      6,
      Math.max(0.35, state.zoom * Math.exp(-e.deltaY * 0.001)),
    );
    drawMorph();
  };
  capture.onkeydown = (e) => {
    if (
      !["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "+", "-"].includes(
        e.key,
      )
    )
      return;
    e.preventDefault();
    state.yaw +=
      e.key === "ArrowLeft" ? -0.15 : e.key === "ArrowRight" ? 0.15 : 0;
    state.pitch +=
      e.key === "ArrowUp" ? -0.15 : e.key === "ArrowDown" ? 0.15 : 0;
    state.zoom = Math.min(
      6,
      Math.max(
        0.35,
        state.zoom * (e.key === "+" ? 1.2 : e.key === "-" ? 0.83 : 1),
      ),
    );
    drawMorph();
  };
  drawMorph();
}
function viewLegend(replay) {
  const dot = (label, color) => `<span style="--key:${color}">${label}</span>`;
  const range = (label) =>
    `<span class="voltage-range">${label} −85 <i aria-hidden="true"></i> +30 mV</span>`;
  const spike = '<span class="legend-spike">Spike in last 1 ms</span>';
  const selectedSoma = '<span class="legend-selected">Selected soma</span>';
  if (replay) {
    const hasUnrecorded = data().cells.some(
      (cell) => !Object.hasOwn(state.voltageIndex, cell.id),
    );
    return (
      range("Soma voltage") +
      (replayProbes && state.showProbeSignals ? '<span class="voltage-range branch-range">Skeleton voltage −80 <i aria-hidden="true"></i> +52 mV</span>' : "") +
      spike +
      (hasUnrecorded ? dot("Unrecorded", somaColors.unrecorded) : "") +
      selectedSoma
    );
  }
  const classes = new Set(data().cells.map((cell) => cell.ei || "unknown"));
  const somaLegend = (
    [
      ["E", "Excitatory"],
      ["I", "Inhibitory"],
      ["unknown", "E/I unknown"],
    ]
      .filter(([key]) => classes.has(key))
      .map(([key, name]) => dot(name, somaColors[key]))
      .join("")
  );
  if (!state.showSkeletons) return somaLegend + selectedSoma;
  return (
    somaLegend + '<span id="outline-count"></span>' + dot("Selected soma", colors[1]) +
    dot("Axon", colors[2]) +
    dot("Basal", colors[3]) +
    dot("Apical", colors[4]) +
    (state.synapses?.available
      ? [
          ["post", "Post · incoming"],
          ["pre", "Pre · outgoing"],
        ]
          .map(([side, label]) =>
            button(
              `${label} · ${fmt(state.synapses[side].length)}`,
              `data-synapse-side="${side}" aria-pressed="${state.showSynapses[side]}"
              style="--synapse-color:${synapseColors[side]}"`,
              "small synapse-toggle",
            ),
          )
          .join("")
      : dot(state.synapses ? "Synapse locations unavailable" : "Loading synapses…", "#8195ac"))
  );
}
function viz(replay = false, primary = "", inspector = "", playback = "", videoUrl = "") {
  const style = "Soma map";
  const primaryLabel = replay ? "Signals" : "Cells";
  const selectionHint = replay ? "Click to select · " : "Click to select · Double-click to focus · ";
  const presentation = videoUrl ? state.replayPresentation ?? "split" : "";
  return `<section class="map-stage panel" ${presentation ? `data-replay-view="${presentation}"` : ""} aria-labelledby="map-title">
    <div class="viz">
      <canvas id="morph" tabindex="0" aria-describedby="map-gestures" aria-label="${style}"></canvas>
      ${videoUrl ? `<div class="replay-media" ${presentation === "map" ? "hidden" : ""}>
        <video id="propagation-player" src="${esc(videoUrl)}" playsinline muted preload="metadata" aria-label="Propagation video"></video>
        <p id="replay-video-status" class="notice replay-video-status" role="status" hidden></p>
      </div>
      <div class="replay-divider" role="separator" tabindex="0" aria-label="Propagation video size"
        aria-controls="propagation-player" title="Drag to resize video. Double-click to reset." hidden></div>` : ""}
      <div class="map-toolbar">
        <h2 id="map-title" class="viz-badge" ${videoUrl ? "hidden" : ""}>${videoUrl ? "Replay view" : style}</h2>
        <div class="row">
          ${videoUrl ? `<div class="replay-view-switch" role="group" aria-label="Replay view">${[
            ["map", "Soma map"], ["split", "Map + video"], ["video", "Video only"],
          ].map(([mode, label]) => button(label, `type="button" data-replay-presentation="${mode}" aria-pressed="${presentation === mode}"`, "small")).join("")}</div>` : ""}
          ${button(primaryLabel, 'id="map-primary-toggle" aria-controls="map-primary" aria-expanded="false"', "small")}
          ${button("Inspector", 'id="map-inspector-toggle" aria-controls="map-inspector" aria-expanded="false"', "small")}
          ${!replay ? button(state.showSkeletons ? "✓ Cell skeletons" : "Cell skeletons", `type="button" id="map-skeletons" aria-pressed="${!!state.showSkeletons}"`, "small") : ""}
          ${replay && replayProbes ? button(`Recorded cell skeletons (${replayProbes.roots.length})`,
            `id="map-branch-probes" aria-pressed="${state.showProbeSignals}"`, "small") : ""}
          ${button("Reset view", 'id="reset"', "small")}
          ${document.fullscreenEnabled ? button("Full screen", 'id="map-fullscreen" aria-pressed="false"', "small") : ""}
        </div>
        ${mapCameraControls()}
      </div>
    </div>
    <div class="viz-footer map-footer">
      <span id="map-gestures"><span class="mouse-map-hint">${selectionHint}Drag to pan · Shift-drag to rotate · Scroll to zoom</span><span class="touch-map-hint">Tap to select · Drag to pan or rotate</span></span>
      <div class="key" role="group" aria-label="View legend">${viewLegend(replay)}</div>
    </div>
    <div id="map-primary" class="map-overlay map-primary" hidden>${primary}</div>
    <aside id="map-inspector" class="map-overlay map-inspector" aria-label="Selected cell details" hidden>${inspector}</aside>
    ${playback ? `<section class="panel map-overlay replay-controls" aria-label="Playback">${playback}</section>` : ""}
  </section>`;
}
function updateMapFullscreen() {
  const control = $("#map-fullscreen");
  if (!control) return;
  const expanded = Boolean(document.fullscreenElement);
  control.textContent = expanded ? "Exit full screen" : "Full screen";
  control.setAttribute("aria-pressed", String(expanded));
}
function hookViz() {
  attachMorph();
  $(".map-footer .key").onclick = (event) => {
    const control = event.target.closest("[data-synapse-side]");
    if (!control) return;
    const side = control.dataset.synapseSide;
    state.showSynapses[side] = !state.showSynapses[side];
    control.setAttribute("aria-pressed", String(state.showSynapses[side]));
    drawMorph();
  };
  const probeToggle = $("#map-branch-probes");
  if (probeToggle) probeToggle.onclick = () => {
    state.showProbeSignals = !state.showProbeSignals;
    probeToggle.setAttribute("aria-pressed", String(state.showProbeSignals));
    $(".map-footer .key").innerHTML = viewLegend(true);
    drawMorph();
  };
  const wide = matchMedia("(min-width: 1051px)");
  const preferences = (state.mapPanels ||= {});
  const open = (preferences[state.view] ||= {});
  const controls = ["primary", "inspector"];
  const syncPanels = () => {
    const compactChoice =
      !wide.matches && open.primary && open.inspector ? open.lastOpened : null;
    for (const key of controls) {
      const expanded = compactChoice
        ? key === compactChoice
        : (open[key] ?? wide.matches);
      $("#map-" + key).hidden = !expanded;
      $("#map-" + key + "-toggle").setAttribute(
        "aria-expanded",
        String(expanded),
      );
    }
  };
  for (const key of controls) {
    const toggle = $("#map-" + key + "-toggle");
    toggle.onclick = () => {
      open[key] = toggle.getAttribute("aria-expanded") !== "true";
      if (open[key]) open.lastOpened = key;
      if (open[key] && !wide.matches)
        open[key === "primary" ? "inspector" : "primary"] = false;
      syncPanels();
    };
  }
  wide.addEventListener("change", syncPanels);
  const stage = $(".map-stage");
  const toolbar = stage.querySelector(".map-toolbar");
  const footer = stage.querySelector(".map-footer");
  const playback = stage.querySelector(".replay-controls");
  const syncOverlaySpacing = () => {
    stage.style.setProperty(
      "--toolbar-space",
      `${toolbar.offsetTop + toolbar.offsetHeight}px`,
    );
    stage.style.setProperty("--footer-space", `${footer.offsetHeight}px`);
    stage.style.setProperty(
      "--playback-space",
      `${playback?.offsetHeight ?? 0}px`,
    );
  };
  const overlays = new ResizeObserver(syncOverlaySpacing);
  [toolbar, footer, playback]
    .filter(Boolean)
    .forEach((item) => overlays.observe(item));
  syncOverlaySpacing();
  $("#morph").addEventListener(
    "studio-dispose",
    () => {
      wide.removeEventListener("change", syncPanels);
      overlays.disconnect();
    },
    { once: true },
  );
  syncPanels();
  if ($("#map-fullscreen")) {
    updateMapFullscreen();
    $("#map-fullscreen").onclick = handle(() =>
      document.fullscreenElement
        ? document.exitFullscreen()
        : $(".workspace").requestFullscreen(),
    );
  }
  document.addEventListener("fullscreenchange", updateMapFullscreen);
  if ($("#map-skeletons")) {
    $("#map-skeletons").onclick = (event) => {
      state.showSkeletons = !state.showSkeletons;
      event.currentTarget.setAttribute("aria-pressed", String(state.showSkeletons));
      event.currentTarget.textContent = state.showSkeletons ? "✓ Cell skeletons" : "Cell skeletons";
      $(".map-footer .key").innerHTML = viewLegend(false);
      if (state.showSkeletons) loadExploreAnatomy();
      drawMorph();
    };
    if (state.showSkeletons) loadExploreAnatomy();
  }
  $("#reset").onclick = () => {
    state.yaw = -0.17;
    state.pitch = 0.12;
    centerMap();
    transform = makeTransform(data().cells.map(c => c.position));
    drawMorph();
  };
}
function cellPanel() {
  const c = currentCell(),
    d = state.detail;
  if (!c)
    return panel("Cell inspector", '<div class="empty">Select a cell.</div>');
  const partners = d?.[state.neighbors] || [];
  return panel(
    "Cell inspector",
    `<div class="panel-body">
    <div class="kicker">Root ID</div><div class="mono meta-id">${esc(c.id)}</div>
    <div class="pillrow"><span class="pill">${esc(c.type)}</span>${c.ei ? `<span class="pill">${c.ei === "E" ? "Excitatory" : "Inhibitory"}</span>` : ""}
    <span class="pill ${c.eligible ? "ok" : "warn"}">${c.eligible ? "Usable geometry" : "Zero-radius points"}</span></div>
    <div class="stats"><div><strong>${fmt(d?.points.length || 0)}</strong><span>SWC points</span></div>
      <div><strong>${fmt(c.incoming)}</strong><span>Incoming</span></div><div><strong>${fmt(c.outgoing)}</strong><span>Outgoing</span></div></div>
    <div class="actions"><a class="btn small" href="${cellUrl(c.id)}/swc" download>Download SWC</a>
    ${c.eligible ? button("Use in experiment", 'id="use-cell"', "small") : ""}</div>
    <div class="subhead">Connected partners</div><select id="direction" aria-label="Partner direction">${options(
      [
        ["incoming", "Upstream"],
        ["outgoing", "Downstream"],
      ],
      state.neighbors,
    )}</select>
    <div>${
      partners
        .slice(0, 6)
        .map(
          (p) =>
            `<button data-select="${p.id}" class="partner"><span class="mono">${p.id}</span><span class="count">${fmt(p.count)}</span></button>`,
        )
        .join("") || '<p class="notice">No contacts in this direction.</p>'
    }</div>
    <p class="notice">Counts within the selected dataset.</p>
  </div>`,
  );
}
function connectCellPanel() {
  $("#direction").onchange = (e) => {
    state.neighbors = e.target.value;
    render();
  };
  if ($("#use-cell"))
    $("#use-cell").onclick = () => {
      const spec = draft(),
        root = selected();
      if (!spec.simulate.includes(root)) {
        spec.simulate.push(root);
        cellPickers.delete(spec);
      }
      route("experiment");
      toast("Cell added to the simulation selection.");
    };
}
function hookSelects() {
  page.querySelectorAll("[data-select]").forEach((node) => {
    node.onclick = handle(() => choose(node.dataset.select));
  });
}
function browserTable() {
  const list = data().cells;
  const types = [...new Set(list.map((c) => c.type))].sort();
  const columns = [
    ["id", "Root ID"],
    ["type", "Cell type"],
    ["incoming", "Incoming"],
    ["outgoing", "Outgoing"],
    ["eligible", "Geometry"],
  ];
  return panel(
    "Cells",
    `<div class="table-wrap cell-table-scroll" tabindex="0" aria-label="Cell results"><table><thead><tr>
    ${columns.map(([key, label]) => `<th scope="col"><button type="button" class="cell-sort" data-cell-sort="${key}">${label}<span aria-hidden="true">↕</span></button></th>`).join("")}
    </tr></thead><tbody id="cell-rows"></tbody></table></div>
    <div class="viz-footer"><span id="cell-count"></span><div class="row">
    ${button("Reset sort", 'id="reset-cell-sort" hidden', "small")}${button("Show more", 'id="more"', "small")}</div></div>`,
    `<div class="filters"><input id="search" type="search" placeholder="Search root ID" aria-label="Search root ID" value="${esc(state.search)}">
    <select id="kind" aria-label="Cell type">${options([["", "All cell types"], ...types.map((t) => [t, t])], state.kind)}</select></div>`,
  );
}
function updateTable() {
  const list = data().cells.filter(
    (c) =>
      c.id.includes(state.search) && (!state.kind || c.type === state.kind),
  );
  const sort = state.cellSort;
  if (sort)
    list.sort((a, b) => {
      const left = a[sort.key],
        right = b[sort.key];
      const order =
        typeof left === "string"
          ? left.localeCompare(right)
          : Number(left) - Number(right);
      return sort.direction * order || a.id.localeCompare(b.id);
    });
  page.querySelectorAll("[data-cell-sort]").forEach((control) => {
    const heading = control.closest("th");
    const arrow = control.querySelector("span");
    if (sort?.key === control.dataset.cellSort) {
      heading.setAttribute(
        "aria-sort",
        sort.direction === 1 ? "ascending" : "descending",
      );
      arrow.textContent = sort.direction === 1 ? "↑" : "↓";
    } else {
      heading.removeAttribute("aria-sort");
      arrow.textContent = "↕";
    }
  });
  $("#reset-cell-sort").hidden = !sort;
  $("#cell-rows").innerHTML =
    list
      .slice(0, state.limit)
      .map(
        (
          c,
        ) => `<tr data-cell="${c.id}" class="${c.id === selected() ? "selected" : ""}">
    <td><button class="partner mono" data-select="${c.id}">${c.id}</button></td><td>${esc(c.type)}</td><td>${fmt(c.incoming)}</td><td>${fmt(c.outgoing)}</td>
    <td><span class="pill ${c.eligible ? "ok" : "warn"}">${c.eligible ? "Ready" : "Excluded"}</span></td></tr>`,
      )
      .join("") || '<tr><td colspan="5">No matching cells.</td></tr>';
  $("#cell-count").textContent =
    `Showing ${fmt(Math.min(list.length, state.limit))} of ${fmt(list.length)}`;
  $("#more").hidden = list.length <= state.limit;
  hookSelects();
  $("#cell-rows")
    .querySelectorAll("tr[data-cell]")
    .forEach(
      (row) =>
        (row.onclick = handle(async (e) => {
          if (!e.target.closest("button")) await choose(row.dataset.cell);
        })),
    );
}
async function loadExploreAnatomy() {
  loadSkeletonLayer();
  const detail = state.detail;
  const token = epoch;
  if (!detail) return;
  try {
    detail.synapseRequest ||= api(cellUrl(detail.id) + "/synapses");
    const sites = await detail.synapseRequest;
    if (token !== epoch || !state.showSkeletons) return;
    state.synapses = sites;
  } catch (error) {
    delete detail.synapseRequest;
    if (token !== epoch || !state.showSkeletons) return;
    state.synapses = {available: false};
    toast(error.message);
  }
  $(".map-footer .key").innerHTML = viewLegend(false);
  drawMorph();
}
async function explore(token) {
  const detail = state.detail?.id === selected() ? state.detail : await api(cellUrl(selected()));
  if (token !== epoch) return;
  state.detail = detail;
  state.synapses = null;
  page.innerHTML =
    header(
      "Explore",
      `${data().name} · ${data().revision} · ${fmt(data().cells.length)} cells`,
      button("New experiment", 'id="new-run"', "primary"),
    ) + viz(false, browserTable(), cellPanel());
  hookViz();
  connectCellPanel();
  updateTable();
  const table = $(".cell-table-scroll");
  table.scrollTop = state.cellTableTop || 0;
  table.onscroll = () => {
    state.cellTableTop = table.scrollTop;
  };
  $("#new-run").onclick = () => route("experiment");
  $("#search").oninput = (e) => {
    table.scrollTop = 0;
    state.search = e.target.value.trim();
    state.limit = 80;
    updateTable();
  };
  $("#kind").onchange = (e) => {
    table.scrollTop = 0;
    state.kind = e.target.value;
    state.limit = 80;
    updateTable();
  };
  page.querySelectorAll("[data-cell-sort]").forEach((control) => {
    control.onclick = () => {
      const key = control.dataset.cellSort;
      const current = state.cellSort;
      const direction =
        current?.key === key
          ? -current.direction
          : ["incoming", "outgoing"].includes(key)
            ? -1
            : 1;
      state.cellSort = { key, direction };
      table.scrollTop = 0;
      updateTable();
    };
  });
  $("#reset-cell-sort").onclick = () => {
    table.scrollTop = 0;
    state.cellSort = null;
    updateTable();
  };
  $("#more").onclick = () => {
    state.limit += 80;
    updateTable();
  };
}
const cellPickers = new WeakMap();

function setStimulusTarget(spec, root, checked, single) {
  if (checked && !spec.simulate.includes(root)) spec.simulate.push(root);
  if (checked && single) spec.stimulate = [root];
  else if (checked) spec.stimulate = [...new Set([...spec.stimulate, root])];
  else spec.stimulate = spec.stimulate.filter((id) => id !== root);
}

const stimulusCollator = new Intl.Collator(undefined, { numeric: true });
function stimulusPolarity(cell) {
  return { E: "Excitatory", I: "Inhibitory" }[cell.ei] || "Unknown";
}
function stimulusCounts(cell) {
  return `Incoming ${fmt(cell.incoming)} · Outgoing ${fmt(cell.outgoing)}`;
}
function connectStimulusMap(spec, matchingIds, onPick) {
  const dialog = $("#stimulus-map-dialog");
  const canvas = $("#stimulus-map");
  const initial = { yaw: -0.17, pitch: 0.12, zoom: 1, panX: 0, panY: 0 };
  let camera,
    geometry,
    points = [],
    drag,
    frame;
  const resize = new ResizeObserver(() => {
    if (!canvas.isConnected) resize.disconnect();
    else draw();
  });
  function draw() {
    if (!dialog.open) return;
    const surface = canvasSize(canvas);
    if (!surface) return;
    const { ctx, w, h } = surface;
    const project = projectSomas(geometry, w, h, camera);
    const targets = new Set(spec.stimulate);
    const marks = { E: new Path2D(), I: new Path2D(), unknown: new Path2D() };
    const radius = points.length > 10000 ? 1 : 2;
    for (const point of points) {
      [point.x, point.y] = project(point.cell.position);
      if (
        point.x < -radius ||
        point.x > w + radius ||
        point.y < -radius ||
        point.y > h + radius
      )
        continue;
      const mark = marks[point.cell.ei] ?? marks.unknown;
      mark.rect(point.x - radius, point.y - radius, radius * 2, radius * 2);
    }
    for (const [ei, path] of Object.entries(marks)) {
      ctx.fillStyle = somaColors[ei];
      ctx.fill(path);
    }
    ctx.strokeStyle = "#ffd38f";
    ctx.fillStyle = "#ffd38f";
    ctx.lineWidth = 2;
    for (const { cell, x, y } of points) {
      if (!targets.has(cell.id)) continue;
      ctx.beginPath();
      ctx.arc(x, y, 5.5, 0, Math.PI * 2);
      ctx.stroke();
      ctx.fillRect(x - 1, y - 1, 2, 2);
    }
    $("#stimulus-map-count").textContent =
      `${fmt(targets.size)} selected · ${fmt(points.length)} available`;
  }
  function nearest(event) {
    const box = canvas.getBoundingClientRect();
    const x = event.clientX - box.left,
      y = event.clientY - box.top;
    let best = 9 ** 2;
    let cell = null;
    for (const point of points) {
      const distance = (point.x - x) ** 2 + (point.y - y) ** 2;
      if (distance < best) {
        best = distance;
        cell = point.cell;
      }
    }
    return cell;
  }
  function redraw() {
    if (frame) return;
    frame = requestAnimationFrame(() => {
      frame = null;
      draw();
    });
  }
  const rotateDrag = connectMapCamera(dialog, (factor) => {
    camera.zoom = clamp(camera.zoom * factor, 0.35, 24);
    redraw();
  });
  function updatePoints() {
    points = matchingIds().map((root) => ({ cell: data().index[root] }));
    $("#stimulus-map-hover").textContent = "";
    if (dialog.open) draw();
  }
  $("#open-stimulus-map").onclick = () => {
    geometry = makeTransform(data().cells.filter(cell => cell.eligible).map(cell => cell.position));
    updatePoints();
    camera = { ...initial };
    $("#stimulus-map-hover").textContent = "";
    dialog.showModal();
    resize.observe(canvas);
    draw();
    canvas.focus();
  };
  $("#close-stimulus-map").onclick = () => dialog.close();
  $("#reset-stimulus-map").onclick = () => {
    camera = { ...initial };
    redraw();
  };
  dialog.onclose = () => {
    resize.disconnect();
    drag = null;
  };
  canvas.onpointerdown = (event) => {
    if (!event.isPrimary || event.button !== 0) return;
    drag = {
      id: event.pointerId,
      x: event.clientX,
      y: event.clientY,
      moved: false,
    };
    canvas.setPointerCapture(event.pointerId);
  };
  canvas.onpointermove = (event) => {
    if (!drag) {
      const cell = nearest(event);
      $("#stimulus-map-hover").textContent = cell
        ? [cell.id, cell.type, stimulusPolarity(cell), stimulusCounts(cell)].join(" · ")
        : "";
      return;
    }
    if (event.pointerId !== drag.id) return;
    const dx = event.clientX - drag.x,
      dy = event.clientY - drag.y;
    if (!drag.moved && Math.hypot(dx, dy) < 4) return;
    drag = {
      id: event.pointerId,
      x: event.clientX,
      y: event.clientY,
      moved: true,
    };
    if (event.shiftKey || rotateDrag()) {
      camera.yaw += dx * 0.011;
      camera.pitch += dy * 0.011;
    } else {
      camera.panX += dx;
      camera.panY += dy;
    }
    redraw();
  };
  canvas.onpointerup = (event) => {
    if (event.pointerId !== drag?.id) return;
    const cell = !drag.moved && nearest(event);
    drag = null;
    if (cell) {
      onPick(cell.id);
      draw();
    }
  };
  canvas.onlostpointercapture = (event) => {
    if (event.pointerId === drag?.id) drag = null;
  };
  canvas.addEventListener(
    "wheel",
    (event) => {
      event.preventDefault();
      const box = canvas.getBoundingClientRect();
      const zoom = clamp(
        camera.zoom * Math.exp(-event.deltaY * 0.002),
        0.35,
        24,
      );
      const shift = 1 - zoom / camera.zoom;
      camera.panX +=
        (event.clientX - box.left - canvas.clientWidth * 0.5 - camera.panX) *
        shift;
      camera.panY +=
        (event.clientY - box.top - canvas.clientHeight * 0.52 - camera.panY) *
        shift;
      camera.zoom = zoom;
      redraw();
    },
    { passive: false },
  );
  return updatePoints;
}

function replaceSimulationCells(spec, roots) {
  const members = new Set(roots);
  spec.simulate = [...members];
  spec.stimulate = spec.stimulate.filter((id) => members.has(id));
  spec.branches = spec.branches.filter((id) => members.has(id));
}

function experimentCellPicker(spec, l23, branchProbes, inject) {
  const eligible = data().cells.filter((cell) => cell.eligible);
  const ui = cellPickers.get(spec) || {
    mode: spec.simulate.length === eligible.length ? "all" : "individual",
    query: "",
    type: "",
    polarity: "",
    limit: 40,
    only: false,
    applied: false,
  };
  cellPickers.set(spec, ui);
  const modes = [
    ["all", "All usable cells", `${fmt(eligible.length)} eligible cells`],
    ["group", "Filtered group", "Select all cells matching a filter"],
    ["individual", "Pick individually", "Choose cells from the list"],
  ];
  const types = [...new Set(eligible.map((cell) => cell.type))].sort();
  const classes = new Set(eligible.map((cell) => cell.ei || "unknown"));
  const polarity = [
    ["E", "Excitatory"],
    ["I", "Inhibitory"],
    ["unknown", "E/I unknown"],
  ].filter(([value]) => classes.has(value));
  const matches = () =>
    eligible.filter(
      (cell) =>
        (!ui.query || cell.id.includes(ui.query)) &&
        (!ui.type || cell.type === ui.type) &&
        (!ui.polarity || (cell.ei || "unknown") === ui.polarity),
    );
  const needsApply = () => ui.mode === "group" && !ui.applied;
  const stimulusFilters = (prefix) => `<div class="cell-filters">
    <label>Search neurons<input id="${prefix}-search" type="search" placeholder="Root ID or polarity" value="${esc(ui.stimulusQuery || "")}"></label>
    <label>Cell type<select id="${prefix}-type">${options([["", "All types"], ...types.map(t => [t, t])], ui.stimulusType || "")}</select></label>
    <label>Polarity<select id="${prefix}-polarity">${options([["", "Any polarity"], ...polarity], ui.stimulusPolarity || "")}</select></label>
  </div>`;
  const stimulusMarkup = `<div class="panel-body stimulus-picker">
    <p class="notice">Choose ${l23 ? "one stimulus neuron" : "stimulus neurons"} from this dataset. Picking a neuron also includes it in the simulation.</p>
    ${stimulusFilters("stimulus")}
    <div class="table-wrap cell-table-scroll" tabindex="0" aria-label="Stimulus candidates">
      <table aria-label="Matching stimulus neurons"><thead id="stimulus-head"><tr>
        ${[["id", "Root ID"], ["type", "Cell type"], ["ei", "Polarity"], ["incoming", "Incoming"], ["outgoing", "Outgoing"]]
          .map(([key, label]) => `<th scope="col"><button type="button" class="cell-sort" data-stimulus-sort="${key}">${label}<span aria-hidden="true">↕</span></button></th>`).join("")}
        <th scope="col">Select</th>
      </tr></thead><tbody id="stimulus-results"></tbody></table></div>
    <span id="stimulus-match-count" class="muted" aria-live="polite"></span>
    <div><strong>Selected stimulus neurons</strong><div id="stimulus-targets" class="row stimulus-targets" role="group" aria-label="Selected stimulus neurons"></div></div>
    <dialog id="stimulus-map-dialog" class="stimulus-map-dialog" aria-labelledby="stimulus-map-title">
      <div class="panel-title"><h2 id="stimulus-map-title">Pick stimulus neurons</h2><div class="row">
        ${button("Reset view", 'type="button" id="reset-stimulus-map"', "small")}
        ${button('Close <span aria-hidden="true">×</span>', 'type="button" id="close-stimulus-map"', "small primary")}
      </div></div>
      ${stimulusFilters("stimulus-map")}
      <div class="viz stimulus-map-stage"><canvas id="stimulus-map" tabindex="0" aria-label="Soma map of eligible dataset cells" aria-describedby="stimulus-map-help"></canvas>${mapCameraControls()}</div>
      <div class="viz-footer"><span id="stimulus-map-help"><span class="mouse-map-hint">${l23 ? "Click a soma to choose it" : "Click a soma to toggle it"} · Drag to pan · Shift-drag to rotate · Scroll to zoom</span><span class="touch-map-hint">${l23 ? "Tap a soma to choose it" : "Tap a soma to toggle it"} · Drag to pan or rotate</span></span>
        <span id="stimulus-map-count" role="status"></span></div>
      <div class="viz-footer"><div class="key"><span style="--key:${somaColors.E}">Excitatory</span><span style="--key:${somaColors.I}">Inhibitory</span><span style="--key:${somaColors.unknown}">E/I unknown</span><span style="--key:#ffd38f">Selected</span></div>
        <span id="stimulus-map-hover" class="mono"></span></div>
    </dialog>
  </div>`;
  const markup = `<div class="panel-body">
    <fieldset class="cell-modes"><legend>Which cells should the simulation include?</legend>
      <div class="mode-options">${modes
        .map(
          ([key, label, hint]) =>
            `<label class="mode-option"><input type="radio" name="cell-mode" value="${key}" ${key === ui.mode ? "checked" : ""}>
          <span><strong>${label}</strong><small>${hint}</small></span></label>`,
        )
        .join("")}</div>
    </fieldset>
    <div class="cell-filters">
      <label>Root ID<input id="pick-cell" type="search" placeholder="Search by ID" value="${esc(ui.query)}"></label>
      <label>Cell type<select id="pick-type">${options([["", "All types"], ...types.map((type) => [type, type])], ui.type)}</select></label>
      <label>Polarity<select id="pick-polarity">${options([["", "Any polarity"], ...polarity], ui.polarity)}</select></label>
    </div>
    <div class="cell-actions">
      <span id="match-count" class="muted" aria-live="polite"></span>
      ${button("Use matching cells", 'type="button" id="apply-group"', "small")}
      <label id="only-selected-label"><input type="checkbox" id="only-selected" ${ui.only ? "checked" : ""}> Show selected only</label>
      ${button("Clear picks", 'type="button" id="clear-cells"', "small")}
      ${button("Reset cell picks", 'type="button" id="reset-cells"', "small")}
    </div>
    <p id="selection-help" class="notice"></p>
    <div class="selection table-wrap"><table class="cell-picker-table">
      <thead><tr><th scope="col">Cell · root ID</th><th scope="col">Simulate</th>
        ${inject ? '<th scope="col">Clamp</th>' : ""}${branchProbes ? '<th scope="col">Cell skeleton recording</th>' : ""}</tr></thead>
      <tbody id="selections"></tbody></table></div>
    <div class="cell-actions cell-list-footer"><span id="showing-cells" class="muted"></span>
      ${button("Show more", 'type="button" id="more-picks"', "small")}</div>
    <p class="notice">Soma voltage and spikes are recorded for every simulated cell.
      ${l23 ? "Select one stimulus target." : branchProbes ? "Select up to eight cells to record voltage along their skeletons." : ""}</p>
    </div>`;

  function attach(refresh) {
    const stimulusSearch = $("#stimulus-search");
    const stimulusResults = $("#stimulus-results");
    const selectedTargets = $("#stimulus-targets");
    const scroller = stimulusResults.closest(".cell-table-scroll");
    const batchSize = 32;
    let limit = batchSize;
    let stimulusMatches = [];
    let mapMatches = [];
    function showStimulusPicker() {
      const pending = needsApply();
      const active = new Set(spec.stimulate);
      const terms = (ui.stimulusQuery || "")
        .toLowerCase()
        .split(/\s+/)
        .filter(Boolean);
      stimulusSearch.disabled = pending || !eligible.length;
      $("#open-stimulus-map").disabled = stimulusSearch.disabled;
      $("#stimulus-type").disabled = $("#stimulus-polarity").disabled = stimulusSearch.disabled;
      mapMatches = stimulusSearch.disabled ? [] : eligible.filter((cell) => {
        if (ui.stimulusType && cell.type !== ui.stimulusType) return false;
        if (ui.stimulusPolarity && (cell.ei || "unknown") !== ui.stimulusPolarity) return false;
        return terms.every(term => {
          if (term === "e" || term === "i") return cell.ei === term.toUpperCase();
          return cell.id.includes(term) || cell.type?.toLowerCase().includes(term) ||
            stimulusPolarity(cell).toLowerCase().includes(term);
        });
      }).map(cell => cell.id);
      stimulusMatches = mapMatches.filter(root => !active.has(root));
      const sort = ui.stimulusSort;
      for (const control of $("#stimulus-head").querySelectorAll("[data-stimulus-sort]")) {
        const heading = control.closest("th");
        const active = control.dataset.stimulusSort === sort;
        if (active) heading.setAttribute("aria-sort", ui.stimulusDescending ? "descending" : "ascending");
        else heading.removeAttribute("aria-sort");
        control.querySelector("span").textContent = active ? (ui.stimulusDescending ? "↓" : "↑") : "↕";
      }
      if (sort) {
        const cells = data().index;
        const numeric = sort === "incoming" || sort === "outgoing";
        stimulusMatches.sort((left, right) => {
          const a = cells[left], b = cells[right];
          let order;
          if (numeric) order = a[sort] - b[sort];
          else if (sort === "ei") order = stimulusPolarity(a).localeCompare(stimulusPolarity(b));
          else order = stimulusCollator.compare(a[sort] ?? "", b[sort] ?? "");
          return (ui.stimulusDescending ? -order : order) || left.localeCompare(right);
        });
      }
      selectedTargets.innerHTML =
        spec.stimulate
          .map((root) =>
            button(
              `${root} <span aria-hidden="true">×</span>`,
              `type="button" data-remove-stimulus="${root}" aria-label="Remove stimulus neuron ${root}" ${pending ? "disabled" : ""}`,
              "small mono",
            ),
          )
          .join("") ||
        '<span class="muted">No stimulus neurons selected.</span>';
      stimulusResults.innerHTML = renderRows(0, limit) ||
        `<tr><td colspan="6" class="notice">${pending ? "Apply the filtered group to choose a stimulus neuron." : mapMatches.length ? "All matching neurons are selected." : "No matching eligible neurons."}</td></tr>`;
      $("#stimulus-match-count").textContent = stimulusMatches.length
        ? `${fmt(stimulusMatches.length)} matching cells` : "";
    }
    function renderRows(start, end) {
      return stimulusMatches.slice(start, end).map((root) => {
        const cell = data().index[root];
        return `<tr><td class="mono">${root}</td><td>${esc(cell.type)}</td><td>${stimulusPolarity(cell)}</td>
          <td>${fmt(cell.incoming)}</td><td>${fmt(cell.outgoing)}</td>
          <td>${button("Add", `type="button" data-stimulus="${root}" aria-label="Add stimulus neuron ${root}"`, "small")}</td></tr>`;
      }).join("");
    }
    scroller.onscroll = () => {
      if (limit >= stimulusMatches.length || scroller.scrollTop + scroller.clientHeight < scroller.scrollHeight - 80) return;
      stimulusResults.insertAdjacentHTML("beforeend", renderRows(limit, limit + batchSize));
      limit += batchSize;
    };
    function restartResults() {
      limit = batchSize;
      scroller.scrollTop = 0;
      showStimulusPicker();
    }
    function display() {
      const filtered = matches();
      const simulated = new Set(spec.simulate);
      const stimulated = new Set(spec.stimulate);
      const probes = new Set(spec.branches);
      const group = ui.mode === "group";
      const individual = ui.mode === "individual";
      const visible = filtered.filter(
        (cell) => !individual || !ui.only || simulated.has(cell.id),
      );
      if (individual) {
        visible.sort(
          (a, b) => Number(simulated.has(b.id)) - Number(simulated.has(a.id)),
        );
      }
      $("#match-count").textContent =
        `${fmt(filtered.length)} of ${fmt(eligible.length)} usable cells match`;
      $("#apply-group").hidden = !group;
      $("#apply-group").disabled =
        !filtered.length || !(ui.query || ui.type || ui.polarity) || ui.applied;
      $("#apply-group").textContent = ui.applied
        ? "Group applied"
        : `Use ${fmt(filtered.length)} matching cells`;
      $("#only-selected-label").hidden = !individual;
      $("#clear-cells").hidden = !individual;
      $("#clear-cells").disabled = !spec.simulate.length;
      $("#selection-help").textContent = group
        ? ui.applied
          ? "These cells are in the simulation. Choose stimulus targets from the list."
          : "Filter by ID, type, or polarity, then apply the matching group."
        : individual
          ? "Check Simulate to include a cell, then choose stimulus targets from those cells."
          : "Every usable cell is included. Filters help you find stimulus targets.";
      const checkbox = (cell, role, set, disabled) =>
        `<input type="checkbox" data-group="${role}" data-root="${cell.id}"
          aria-label="${role === "branches" ? "Record cell skeleton for" : role === "stimulate" ? "Stimulate" : "Simulate"} ${cell.id}"
          ${set.has(cell.id) ? "checked" : ""} ${disabled ? "disabled" : ""}>`;
      $("#selections").innerHTML =
        visible
          .slice(0, ui.limit)
          .map(
            (cell) =>
              `<tr><td><span class="mono">${cell.id}</span><small>${esc(cell.type)}${cell.ei ? ` · ${cell.ei === "E" ? "Excitatory" : "Inhibitory"}` : ""}</small></td>
          <td>${checkbox(cell, "simulate", simulated, !individual)}</td>
          ${inject ? `<td>${checkbox(cell, "stimulate", stimulated, !simulated.has(cell.id) || needsApply())}</td>` : ""}
          ${branchProbes ? `<td>${checkbox(cell, "branches", probes, !simulated.has(cell.id) || needsApply() || (!probes.has(cell.id) && probes.size >= 8))}</td>` : ""}</tr>`,
          )
          .join("") ||
        `<tr><td colspan="${2 + Number(inject) + Number(branchProbes)}">No usable cells match the current filters.</td></tr>`;
      $("#showing-cells").textContent =
        `Showing ${fmt(Math.min(visible.length, ui.limit))} of ${fmt(visible.length)}`;
      $("#more-picks").hidden = visible.length <= ui.limit;
      showStimulusPicker();
    }

    page.querySelectorAll("[name=cell-mode]").forEach((radio) => {
      radio.onchange = () => {
        ui.mode = radio.value;
        ui.limit = 40;
        ui.applied = false;
        if (ui.mode === "all")
          replaceSimulationCells(
            spec,
            eligible.map((cell) => cell.id),
          );
        display();
        refresh();
      };
    });
    const filter = (key, input) => {
      ui[key] = input.value.trim();
      ui.limit = 40;
      if (ui.mode === "group") ui.applied = false;
      display();
      if (ui.mode === "group") refresh();
    };
    $("#pick-cell").oninput = (event) => filter("query", event.target);
    $("#pick-type").onchange = (event) => filter("type", event.target);
    $("#pick-polarity").onchange = (event) => filter("polarity", event.target);
    $("#only-selected").onchange = (event) => {
      ui.only = event.target.checked;
      ui.limit = 40;
      display();
    };
    $("#apply-group").onclick = () => {
      replaceSimulationCells(
        spec,
        matches().map((cell) => cell.id),
      );
      ui.applied = true;
      display();
      refresh();
    };
    $("#clear-cells").onclick = () => {
      replaceSimulationCells(spec, []);
      ui.only = false;
      $("#only-selected").checked = false;
      display();
      refresh();
    };
    $("#reset-cells").onclick = () => {
      const initial = defaultDraft();
      for (const role of ["simulate", "stimulate", "branches"])
        spec[role] = initial[role];
      cellPickers.delete(spec);
      render();
    };
    $("#more-picks").onclick = () => {
      ui.limit += 40;
      display();
    };
    for (const [field, key] of [["search", "stimulusQuery"], ["type", "stimulusType"], ["polarity", "stimulusPolarity"]]) {
      const controls = ["stimulus", "stimulus-map"].map(prefix => $(`#${prefix}-${field}`));
      for (const control of controls) {
        control[field === "search" ? "oninput" : "onchange"] = () => {
          ui[key] = control.value;
          for (const other of controls) if (other !== control) other.value = control.value;
          restartResults();
          if ($("#stimulus-map-dialog").open) updateMap();
        };
      }
    }
    $("#stimulus-head").onclick = (event) => {
      const control = event.target.closest("[data-stimulus-sort]");
      if (!control) return;
      const key = control.dataset.stimulusSort;
      ui.stimulusDescending = key === ui.stimulusSort ? !ui.stimulusDescending : ["incoming", "outgoing"].includes(key);
      ui.stimulusSort = key;
      restartResults();
    };
    stimulusSearch.onkeydown = (event) => {
      if (event.key !== "Enter") return;
      event.preventDefault();
      if (stimulusMatches.length !== 1) return;
      setStimulusTarget(spec, stimulusMatches[0], true, l23);
      display();
      refresh();
    };
    stimulusResults.onclick = (event) => {
      const control = event.target.closest("[data-stimulus]");
      if (!control || needsApply()) return;
      const root = control.dataset.stimulus;
      setStimulusTarget(
        spec,
        root,
        true,
        l23,
      );
      display();
      stimulusResults
        .querySelector(`[data-stimulus="${root}"]`)
        ?.focus({ preventScroll: true });
      if (!stimulusResults.contains(document.activeElement)) stimulusSearch.focus({ preventScroll: true });
      refresh();
    };
    selectedTargets.onclick = (event) => {
      const control = event.target.closest("[data-remove-stimulus]");
      if (!control || needsApply()) return;
      setStimulusTarget(spec, control.dataset.removeStimulus, false, l23);
      display();
      stimulusSearch.focus({ preventScroll: true });
      refresh();
    };
    $("#selections").onchange = (event) => {
      const { group, root } = event.target.dataset;
      const checked = event.target.checked;
      const restoreFocus = document.activeElement === event.target;
      if (group === "simulate") {
        replaceSimulationCells(
          spec,
          checked
            ? [...spec.simulate, root]
            : spec.simulate.filter((id) => id !== root),
        );
      } else if (group === "stimulate") {
        setStimulusTarget(spec, root, checked, l23);
      } else {
        spec[group] = checked
          ? [...spec[group], root]
          : spec[group].filter((id) => id !== root);
      }
      display();
      if (restoreFocus) {
        $("#selections")
          .querySelector(
            `[data-group="${group}"][data-root="${CSS.escape(root)}"]`,
          )
          ?.focus({ preventScroll: true });
      }
      refresh();
    };
    const updateMap = connectStimulusMap(spec, () => mapMatches, (root) => {
      setStimulusTarget(spec, root, l23 || !spec.stimulate.includes(root), l23);
      display();
      refresh();
    });
    display();
  }
  return {
    markup,
    stimulusMarkup,
    attach,
    needsApply,
    summary: () =>
      ui.mode === "all"
        ? "All usable cells selected."
        : ui.mode === "group"
          ? needsApply()
            ? "Filtered group is pending."
            : "Filtered group selected."
          : "Individual selection.",
  };
}

const sweepFields = [
  ["threads", "Compute threads", "", "1, 2"],
  ["duration", "Simulation duration", "ms", "25, 50"],
  ["amplitude", "Current", "nA", "0.25, 0.5, 1"],
  ["onset", "Stimulus onset", "ms", "5, 10"],
  ["pulse", "Pulse width", "ms", "5, 10"],
  ["field_onset", "Field onset", "ms", "0, 5"],
  ["field_pulse", "Field duration", "ms", "5, 10"],
  ["weight", "Synaptic conductance", "µS", "0.005, 0.01"],
  ["compartments_per_cell", "Target compartments per cell", "", "native, 1000, 2000"],
];
function sweepValues(values) {
  return sweepFields
    .filter(([key]) => key in values)
    .map(([key, label, unit]) => `${label} ${values[key] ?? "native"}${unit ? ` ${unit}` : ""}`)
    .join(" · ");
}
// Re-rendering the stimulus panels must not restart a full-column measurement.
const nativeCountsByDraft = new WeakMap();
async function experiment(token) {
  const inventory = usableModels();
  if (archivedDataset() || !inventory.length) {
    page.innerHTML =
      header("Experiment", data().name) +
      panel(
        "Catalog availability",
        `<div class="panel-body"><p class="notice">${
          archivedDataset()
            ? "Restore this dataset revision before starting an experiment."
            : "Register or restore a model to start an experiment."
        }</p>
        <a class="btn" href="#catalog">Open Catalog</a></div>`,
      );
    return;
  }
  const spec = draft(),
    l23 = data().kind !== "minnie";
  const example = exampleExperiment();
  const exampleReplay = example?.run
    ? "?" + new URLSearchParams({
        dataset: example.experiment.dataset, run: example.run, cell: example.experiment.stimulate[0],
      }) + "#replay"
    : "";
  if (location.hash === "#experiment" && deepLink.get("stimulus") === "field") {
    const chosen = inventory.find(m => m.runtime === deepLink.get("runtime") && m.extracellular_field);
    if (chosen && !l23) {
      spec.model = chosen.id;
      spec.field_v_m = [0, 0, 1];
      spec.inject = false;
      spec.fieldEnabled = true;
    }
    deepLink.delete("stimulus");
  }
  if (!inventory.some((model) => model.id === spec.model))
    spec.model = state.catalog.experiment_defaults[data().kind].model || inventory[0].id;
  const model = inventory.find((entry) => entry.id === spec.model);
  const cableSettings = Boolean(model.cable_settings);
  const temperatureSupported = Boolean(model.simulation_temperature);
  const fullGrid = cableSettings && spec.compartment_grid === "full_d_lambda";
  const targetSupported = model.target_compartments && !fullGrid;
  const timesteps = l23 ? [] : model.timesteps_ms ?? [];
  if (!timesteps.includes(spec.dt_ms)) spec.dt_ms = 0.025;
  const branchProbes = !l23 && model.branch_voltage;
  const videoSupported = !l23 && model.propagation_video;
  const fieldSupported = !l23 && model.extracellular_field;
  spec.inject ??= !spec.baseline && (!spec.field_v_m || spec.stimulate.length > 0);
  spec.fieldEnabled ??= Boolean(spec.field_v_m);
  spec.field_onset ??= spec.onset;
  spec.field_pulse ??= spec.pulse;
  const inject = l23 || spec.inject;
  const field = fieldSupported && spec.fieldEnabled && spec.field_v_m;
  const combined = Boolean(field && inject);
  const mpi = !l23 && model.mpi;
  const manual = mpi && spec.execution?.mode === "manual";
  const singleThread = model.runtime === "lif" || (field && !mpi);
  const cpuLimit = state.catalog.max_threads;
  const execution = () => manual
    ? { mode: "manual", ranks: spec.execution.ranks, threads_per_rank: field ? 1 : spec.execution.threads_per_rank }
    : { mode: "auto", total_cpus: spec.threads };
  const availableSweepFields = sweepFields.filter(([key]) => {
    if (key === "amplitude") return inject;
    if (key === "field_onset" || key === "field_pulse") return Boolean(field);
    if (key === "threads") return false; // Still display thread counts on historical sweeps.
    if (key === "compartments_per_cell") return targetSupported;
    if (key === "onset" || key === "pulse") return inject && !l23;
    return true;
  });
  const requestSpec = () => ({
    ...spec,
    field_v_m: field || null,
    inject: undefined,
    fieldEnabled: undefined,
    baseline: !field && !inject,
    field_onset: combined ? spec.field_onset : undefined,
    field_pulse: combined ? spec.field_pulse : undefined,
    onset: inject ? spec.onset : field ? spec.field_onset : 0,
    pulse: inject ? spec.pulse : field ? spec.field_pulse : spec.dt_ms,
    stimulate: inject ? spec.stimulate : [],
    amplitude: inject ? spec.amplitude : 0,
    branches: branchProbes ? spec.branches : [],
    propagation_video: videoSupported && Boolean(spec.propagation_video),
    threads: singleThread ? 1 : manual ? execution().ranks * execution().threads_per_rank : spec.threads,
    execution: mpi ? execution() : undefined,
    layout: undefined,
    compartments_per_cell: targetSupported ? spec.compartments_per_cell : null,
    compartment_grid: fullGrid ? "full_d_lambda" : null,
    simulation_temperature_c: temperatureSupported ? spec.simulation_temperature_c : null,
  });
  const picker = experimentCellPicker(spec, l23, branchProbes, inject);
  const sweep = (state.sweepDrafts[state.dataset] ||= { active: {} });
  const sweepLimit = state.catalog.sweep_limit;
  const sweeping = () => availableSweepFields.some(([key]) => sweep.active[key]);
  function parameter(key, label, value, min, max, step, { optional = false, disabled = false, note = "", descriptionId = "" } = {}) {
    const axis = availableSweepFields.find(([field]) => field === key);
    const active = Boolean(axis && sweep.active[key]);
    const compartments = key === "compartments_per_cell";
    return `<div class="parameter-editor" data-parameter="${key}">
      <div class="parameter-heading"><label for="${active ? "sweep-" : "f-"}${key}">${label}</label>
      ${axis ? button("Sweep", `type="button" id="toggle-sweep-${key}" aria-label="Sweep ${esc(axis[1].toLowerCase())}" aria-pressed="${active}"`, "small parameter-sweep") : ""}</div>
      <div id="single-${key}" ${active ? "hidden" : ""}>
        <input id="f-${key}" type="number" ${optional ? "" : "required"} ${disabled || active ? "disabled" : ""}
          value="${esc(value)}" min="${min}" max="${max}" step="${step}" ${compartments ? 'placeholder="Model default" aria-describedby="compartment-note"' : ""}
          ${descriptionId ? `aria-describedby="${descriptionId}"` : ""}>${note}
      </div>
      ${axis ? `<div id="values-${key}" ${active ? "" : "hidden"}>
        <input id="sweep-${key}" type="text" maxlength="240" ${active ? "" : "disabled"}
          value="${esc(sweep[key])}" placeholder="${axis[3]}" aria-describedby="sweep-hint${compartments ? " sweep-native-hint" : ""}">
        ${compartments ? '<small id="sweep-native-hint" class="notice">Use native to include the model’s native counts.</small>' : ""}
      </div>` : ""}
    </div>`;
  }
  page.innerHTML =
    header(
      "Experiment",
      data().name,
      button("Open jobs", 'id="open-runs"', ""),
    ) +
    (example
      ? `<div class="experiment-example">${panel("Example experiment", `<div class="panel-body">
        <p class="notice">${esc(example.datasetName)} · ${fmt(example.experiment.simulate.length)} connected neurons · ${fmt(example.experiment.duration)} ms</p>
        <p>Stimulate one neuron and watch its neighbors respond.</p>
        <div class="actions">${button("Run example", 'type="button" id="run-example"', "primary")}
          ${exampleReplay ? `<a class="btn" href="${esc(exampleReplay)}">Watch example replay</a>` : ""}</div>
      </div>`)}</div>`
      : "") +
    `<form id="experiment" class="layout"><div class="stack">
    ${panel(
      "Model and protocol",
      `<div class="panel-body field-grid">
      <label class="wide-field">Job name<input id="f-name" type="text" maxlength="80" value="${esc(spec.name)}"
        placeholder="Automatic name"><small class="notice">Leave blank to name the job from settings that differ from the defaults.</small></label>
      <label>Neuron model<select id="f-model">${options(
        inventory.map((m) => [m.id, m.name]),
        spec.model,
      )}</select></label>
      ${parameter("threads", mpi ? (manual ? "Total CPUs" : "CPU budget") : "Compute threads",
        singleThread ? 1 : manual ? execution().ranks * execution().threads_per_rank : spec.threads, 1, cpuLimit, 1, {
          disabled: singleThread || manual,
          note: field && !mpi ? '<small class="notice">Extracellular stimulation requires one thread in this runtime.</small>' : "",
        })}
      ${timesteps.length ? `<label>Integration timestep (ms)<select id="f-dt_ms">${options(
        timesteps.map(dt => [dt, dt === 0.025 ? "0.025 (default)" : String(dt)]), spec.dt_ms,
      )}</select></label>` : ""}
      ${parameter("duration", "Simulation (ms)", spec.duration, 1, 1000, 0.1)}
      ${parameter("weight", "Synaptic conductance (µS)", spec.weight, 0, 1, 0.001)}
      ${cableSettings ? `<label>Compartment grid<select id="f-compartment-grid">${options(
        [["model_default", "Model default"], ["full_d_lambda", "Full d_lambda (100 Hz)"]],
        fullGrid ? "full_d_lambda" : "model_default",
      )}</select><small class="notice">Full d_lambda uses each section’s cable properties instead of a target count.</small></label>` : ""}
      ${temperatureSupported ? parameter("simulation_temperature_c", "Simulation temperature (°C)", spec.simulation_temperature_c, 0, 50, 0.1, {
        optional: true, note: '<small class="notice">Leave blank to use the model default.</small>',
      }) : ""}
      ${
        !targetSupported
          ? ""
          : parameter("compartments_per_cell", "Target compartments per cell", spec.compartments_per_cell, 1, 2147483647, 1, {
              optional: true, note: '<small id="compartment-note" class="notice">Native counts vary by cell.</small>',
            })
      }
      <small id="sweep-hint" class="notice wide-field" ${sweeping() ? "" : "hidden"}>Enter comma-separated values for each swept parameter. Up to ${sweepLimit} combinations.</small>
      <div class="notice">${timesteps.length ? `Record every ${Math.round(0.1 / spec.dt_ms)} steps (0.1 ms). Smaller steps increase compute time.` : l23 ? "0.025 ms timestep · 0.1 ms recordings" : "Timestep controlled by runtime."}${l23 ? " · 1 ms pulse at onset" : ""}${model.point_model ? " · Single compartment per cell" : ""}</div>
    </div>`,
    )}
    ${panel("Stimulation", `<div class="panel-body field-grid">
      <div class="wide-field stimulus-switches">
        <label><input type="checkbox" id="stim-current" ${inject ? "checked" : ""} ${l23 ? "disabled" : ""}> Current injection</label>
        <label><input type="checkbox" id="stim-field" ${field ? "checked" : ""} ${fieldSupported ? "" : "disabled"}> Extracellular field</label>
      </div>
      ${!fieldSupported ? '<small class="notice wide-field">Extracellular fields require a supported multicompartment model on a Minnie dataset.</small>' : ""}
      <div id="stim-plan" class="wide-field"></div>
    </div>`)}
    <div ${inject ? "" : "hidden"}>${panel("Current injection",
      `<div class="panel-body stimulation">
        ${inject ? `<div class="field-grid clamp-parameters">
        ${parameter("amplitude", "Current (nA)", spec.amplitude, -5, 5, 0.005)}
        ${l23 ? "" : parameter("onset", "Clamp onset (ms)", spec.onset, 0, 1000, spec.dt_ms) +
          parameter("pulse", "Clamp duration (ms)", spec.pulse, spec.dt_ms, 1000, spec.dt_ms)}
        </div>` : ""}
        ${picker.stimulusMarkup}
      </div>`,
      button("Pick on soma map", 'type="button" id="open-stimulus-map" aria-haspopup="dialog"', "small"),
    )}</div>
    ${field ? panel("Extracellular field", `<div class="panel-body stimulation">
        <div class="field-grid">
          ${parameter("field_onset", "Field onset (ms)", spec.field_onset, 0, 1000, spec.dt_ms)}
          ${parameter("field_pulse", "Field duration (ms)", spec.field_pulse, spec.dt_ms, 1000, spec.dt_ms)}
        </div>
        <div class="field-editor">
          <div class="field-components">
            ${["X", "Y", "Z"].map((axis, i) => `<label>${axis} (V/m)
              <input type="number" id="field-${i}" min="-1000" max="1000" step="any" required value="${esc(field[i])}">
            </label>`).join("")}
          </div>
          <div class="field-preview">
            <canvas id="field-direction" tabindex="0" aria-label="Electric field direction in dataset coordinates" aria-describedby="field-help"></canvas>
            <output id="field-strength" for="field-0 field-1 field-2"></output>
            <small id="field-help">Drag or use arrow keys to rotate</small>
          </div>
        </div>
        <p class="notice">Uniform field across all simulated cells. Set X, Y and Z to zero for a control run.</p>
      </div>`) : ""}
    ${panel(
      "Cell selection",
      picker.markup,
      state.catalog.references.some(
        (r) => r.dataset === state.dataset && r.model === "published",
      )
        ? button("Load reference", 'type="button" id="load-recipe"', "small")
        : "",
    )}
    </div><div class="stack">${panel(
      "Launch review",
      `<div class="panel-body">
    <div class="review-job-name" id="review-job-name"></div><div id="preview"></div><p class="notice" id="selection-summary"></p><p class="notice" id="cut"></p><p class="error" id="form-error" hidden></p>
    <details id="sweep-preview" hidden><summary id="sweep-count"></summary><ol id="sweep-variants"></ol></details>
    <details class="review-cells" id="review-cells"><summary>Selected cell IDs</summary><div id="review-ids"></div></details>
    <div class="actions" style="margin-top:13px">${button("Start simulation", 'type="submit" id="launch"', "primary")}</div>
    </div>`,
    )}${panel(
      "Execution",
      `<div class="panel-body"><span class="pill ok">${state.catalog.scheduler === "slurm" ? "Slurm" : "Local queue"}</span>
    ${mpi ? `<div class="field-grid execution-layout">
      <label class="wide-field">CPU allocation<select id="execution-mode">${options(
        [["auto", "Automatic"], ["manual", "Manual"]], manual ? "manual" : "auto"
      )}</select></label>
      ${manual ? `<label>MPI ranks<input id="mpi-ranks" type="number" min="1" max="${cpuLimit}" required value="${esc(spec.execution.ranks)}"></label>
        <label>Threads per rank<input id="mpi-threads" type="number" min="1" max="${cpuLimit}" required value="${esc(execution().threads_per_rank)}" ${field ? "disabled" : ""}></label>` : ""}
      <output id="execution-plan" class="wide-field" aria-live="polite"></output>
      <small class="notice wide-field">${field ? "Extracellular stimulation uses one thread per MPI rank." : manual ? "Each solver thread needs at least one cell." : "Studio divides the CPU budget among the selected cells."} Up to ${cpuLimit} CPUs on one node.</small>
    </div>` : ""}
    <p class="notice">The run saves its exact cell IDs, settings, and source data hashes.</p>
    ${videoSupported ? `<label class="propagation-option"><input id="f-propagation-video" type="checkbox" ${spec.propagation_video ? "checked" : ""} aria-describedby="propagation-hint"> Generate propagation video</label>
      <p id="propagation-hint" class="notice">Shows gray soma markers and absolute membrane potential along every simulated skeleton. Branch color blends from blue through green to yellow as voltage rises from −80 to +52 mV. Rendering adds time to each run.</p>` : ""}</div>`,
    )}</div></form>`;
  const videoOption = $("#f-propagation-video");
  if (videoOption) videoOption.onchange = () => { spec.propagation_video = videoOption.checked; };
  $("#open-runs").onclick = () => route("runs");
  const exampleButton = $("#run-example");
  if (exampleButton) exampleButton.onclick = handle(async () => {
    exampleButton.disabled = true;
    try {
      const queued = await api("/api/runs", { simulation_temperature_c: null, ...example.experiment });
      state.dataset = example.experiment.dataset;
      state.activeJob = queued.id;
      fillDatasetPicker();
      toast(queued.job_id ? `Submitted Slurm job ${queued.job_id}.` : "Example submitted.");
      route("runs");
    } catch (error) {
      exampleButton.disabled = false;
      throw error;
    }
  });
  const fields = [
    "name",
    "duration",
    ...(inject ? ["amplitude"] : []),
    ...(field ? ["field_onset", "field_pulse"] : []),
    "weight",
    "threads",
    ...(targetSupported ? ["compartments_per_cell"] : []),
    ...(temperatureSupported ? ["simulation_temperature_c"] : []),
    ...(inject && !l23 ? ["onset", "pulse"] : []),
  ];
  const selectedIds = $("#review-cells");
  function sweepRequest() {
    const axes = {};
    let count = 1;
    for (const [key, label] of availableSweepFields) {
      if (!sweep.active[key]) continue;
      if (!sweep[key]?.trim()) throw Error(`Enter sweep values for ${label.toLowerCase()}.`);
      const parts = sweep[key].split(",").map((value) => value.trim());
      const compartmentAxis = key === "compartments_per_cell";
      const values = parts.map((part) => {
        if (compartmentAxis && part.toLowerCase() === "native") return null;
        if (!/^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i.test(part) || !Number.isFinite(Number(part)))
          throw Error(`${label} values must be numbers${compartmentAxis ? " or native" : ""}.`);
        return Number(part);
      });
      if (new Set(values).size !== values.length)
        throw Error(`${label} sweep values must be unique.`);
      count *= values.length;
      if (count > sweepLimit)
        throw Error(`A sweep can have at most ${sweepLimit} combinations.`);
      // Field-only protocols retain the original single-window API.
      axes[field && !inject ? key.replace(/^field_/, "") : key] = values;
    }
    if (count < 2) throw Error("Enter at least two parameter combinations.");
    return { experiment: requestSpec(), axes };
  }
  const showIds = () => {
    if (!selectedIds.open) return;
    $("#review-ids").innerHTML = [
      ["simulate", "Simulated cells"],
      ...(inject ? [["stimulate", "Clamp targets"]] : []),
      ...(branchProbes ? [["branches", "Cell skeleton recordings"]] : []),
    ]
      .map(
        ([key, label]) => `<label>${label} · ${fmt(spec[key].length)}
      <textarea class="mono" readonly rows="${Math.min(4, Math.max(1, spec[key].length))}">${esc(spec[key].join("\n"))}</textarea></label>`,
      )
      .join("");
  };
  selectedIds.ontoggle = showIds;
  const compartmentField = $("#f-compartments_per_cell");
  let compartmentSelection;
  let nativeCompartments = null;
  let measuringCompartments = false;
  const showCompartmentDefault = () => {
    if (!compartmentField) return;
    const note = $("#compartment-note");
    if (spec.compartments_per_cell != null) {
      note.textContent =
        "Custom target. Clear the field to restore native counts.";
      return;
    }
    if (document.activeElement !== compartmentField)
      compartmentField.value = nativeCompartments?.average ?? "";
    if (nativeCompartments) {
      const { min, max, sample_size: sampleSize } = nativeCompartments;
      note.textContent = sampleSize
        ? `Estimated native average from ${fmt(sampleSize)} selected cells (${fmt(min)}–${fmt(max)} per cell in the sample).`
        : min === max
          ? "Native default for the selected cells."
          : `Rounded native average for the selected cells (${fmt(min)}–${fmt(max)} per cell).`;
    } else {
      note.textContent = measuringCompartments
        ? "Calculating native defaults…"
        : spec.simulate.length
          ? "Native counts vary by cell."
          : "Select cells to see the native default.";
    }
  };
  if (compartmentField) compartmentField.onblur = showCompartmentDefault;
  const refreshCompartmentDefault = async () => {
    if (!compartmentField) return;
    const key = spec.simulate.join(",");
    if (key === compartmentSelection) {
      showCompartmentDefault();
      return;
    }
    compartmentSelection = key;
    nativeCompartments = null;
    measuringCompartments = Boolean(key);
    showCompartmentDefault();
    if (!key) return;
    let counts = null;
    try {
      let cached = nativeCountsByDraft.get(spec);
      if (cached?.key !== key) {
        const pending = api("/api/compartment-default", { dataset: spec.dataset, cells: spec.simulate });
        cached = { key, pending };
        nativeCountsByDraft.set(spec, cached);
      }
      counts = await cached.pending;
    } catch {
      if (nativeCountsByDraft.get(spec)?.key === key) nativeCountsByDraft.delete(spec);
      // Native discretization is still available if a preview cannot be measured.
    }
    if (token !== epoch || key !== compartmentSelection) return;
    nativeCompartments = counts;
    measuringCompartments = false;
    showCompartmentDefault();
  };
  const plan = $("#stim-plan");
  const ms = value => Number(value.toFixed(5));
  const rangeText = (start, end) => `${ms(start)}–${ms(end)} ms`;
  function band(label, key, width, color) {
    if (sweep.active.duration || sweep.active[key] || sweep.active[width])
      return `<div class="notice">${label} · timing varies by sweep</div>`;
    const start = l23 ? 0 : spec[key], end = start + (l23 ? 1 : spec[width]);
    if (!(spec.duration > 0 && start >= 0 && end > start)) return "";
    const max = l23 ? "" : button("Max",
      `type="button" data-max="${key}" data-width="${width}" aria-label="Set ${label.toLowerCase()} to full simulation" title="Start at 0 ms and run for the full simulation"`,
      "small stim-max");
    if (end > spec.duration + 1e-9)
      return `<div class="notice stim-overflow">${label} ends at ${ms(end)} ms, past the simulation. ${max}</div>`;
    const handles = l23 ? "" : `
      <i class="stim-grip start" data-action="start" title="Drag to adjust ${label.toLowerCase()} onset"></i>
      <i class="stim-grip end" data-action="end" title="Drag to adjust ${label.toLowerCase()} end"></i>`;
    return `<div class="stim-band" style="--band:${color}" data-start="${key}" data-width="${width}">
      <strong>${label}</strong>
      <div class="stim-track">
        <div class="stim-range" style="left:${100*start/spec.duration}%;width:${100*(end-start)/spec.duration}%">
          ${handles}
        </div>
      </div>
      <small>${rangeText(start, end)}</small>${max}</div>`;
  }

  // Keep the captured element mounted during a drag. Re-estimate only on release.
  let drag;
  plan.onclick = event => {
    const control = event.target.closest(".stim-max");
    if (!control || drag || submitting) return;
    const { max: key, width } = control.dataset;
    $("#f-" + key).value = spec[key] = 0;
    $("#f-" + width).value = spec[width] = spec.duration;
    refresh();
    plan.querySelector(`[data-max="${key}"]`)?.focus({ preventScroll: true });
  };
  plan.onpointerdown = event => {
    const range = event.target.closest(".stim-range");
    if (!range || l23 || drag || submitting || event.button !== 0 || !event.isPrimary) return;
    const row = range.closest(".stim-band");
    const { start: key, width } = row.dataset;
    const dt = spec.dt_ms;
    const ticks = Math.round(spec.duration / dt);
    if (!ticks) return;
    event.preventDefault();
    plan.setPointerCapture(event.pointerId);
    drag = {
      id: event.pointerId, range, row, key, width, dt, ticks,
      action: event.target.dataset.action || "move",
      x: event.clientX, pixels: range.parentElement.getBoundingClientRect().width,
      onset: spec[key], duration: spec[width],
    };
    plan.dataset.dragging = drag.action;
    clearTimeout(estimateTimer);
    ++estimateRequest;
    $("#launch").disabled = true;
  };
  plan.onpointermove = event => {
    if (!drag || event.pointerId !== drag.id) return;
    const { range, row, key, width, dt, ticks, x, pixels, onset, duration, action } = drag;
    const delta = Math.round((event.clientX - x) * ticks / pixels);
    const length = clamp(Math.round(duration / dt), 1, ticks);
    let start = clamp(Math.round(onset / dt), 0, ticks - length);
    let end = start + length;
    if (action === "start") start = clamp(start + delta, 0, end - 1);
    else if (action === "end") end = clamp(end + delta, start + 1, ticks);
    else {
      start = clamp(start + delta, 0, ticks - length);
      end = start + length;
    }
    spec[key] = ms(start * dt);
    spec[width] = ms((end - start) * dt);
    $("#f-" + key).value = spec[key];
    $("#f-" + width).value = spec[width];
    range.style.left = 100 * start / ticks + "%";
    range.style.width = 100 * (end - start) / ticks + "%";
    row.querySelector("small").textContent = rangeText(start * dt, end * dt);
  };
  function endDrag(event) {
    if (!drag || event.pointerId !== drag.id) return;
    const { key, width, onset, duration } = drag;
    drag = null;
    delete plan.dataset.dragging;
    if (event.type === "pointercancel") {
      $("#f-" + key).value = spec[key] = onset;
      $("#f-" + width).value = spec[width] = duration;
    }
    refresh();
  }
  plan.onpointerup = plan.onpointercancel = plan.onlostpointercapture = endDrag;
  let automaticLayout;
  let estimateRequest = 0;
  let submitting = false;
  const refresh = () => {
    if (token !== epoch) return;
    const request = ++estimateRequest;
    automaticLayout = null;
    if (mpi) $("#execution-plan").textContent = "";
    if (manual) $("#f-threads").value = execution().ranks * execution().threads_per_rank || "";
    $("#launch").disabled = true;
    const isSweep = sweeping();
    $("#launch").textContent = isSweep ? "Start sweep" : "Start simulation";
    $("#sweep-hint").hidden = !isSweep;
    $("#sweep-preview").hidden = true;
    $("#f-name").placeholder = "Automatic name";
    $("#review-job-name").textContent = spec.name?.trim() || "Automatic name";
    $("#selection-summary").textContent = picker.summary();
    showIds();
    $("#cut").textContent = "";
    $("#form-error").hidden = true;
    $("#preview").innerHTML =
      `<div class="stats"><div><strong>${fmt(spec.simulate.length)}</strong><span>Simulate</span></div>
      <div><strong>${fmt(inject ? spec.stimulate.length : field ? spec.simulate.length : 0)}</strong><span>${inject ? "Clamped" : "Field targets"}</span></div>${branchProbes ? `<div><strong>${fmt(spec.branches.length)}</strong><span>Cell skeleton recordings</span></div>` : ""}</div>`;
    clearTimeout(estimateTimer);
    plan.innerHTML = [
      inject && band("Clamp", "onset", "pulse", "var(--amber)"),
      field && band("Field", "field_onset", "field_pulse", "var(--cyan)"),
    ].filter(Boolean).join("") || (!field && !inject ? '<div class="notice">Baseline · no external stimulation</div>' : "");
    if (plan.querySelector(".stim-grip"))
      plan.insertAdjacentHTML("beforeend", '<p class="notice">Drag a bar to move it or drag either end to resize it.</p>');
    if (inject && !spec.stimulate.length) {
      $("#form-error").textContent = "Select at least one neuron for current injection.";
      $("#form-error").hidden = false;
      return;
    }
    if (picker.needsApply()) {
      $("#cut").textContent = "Apply the filtered group before launching.";
      return;
    }
    refreshCompartmentDefault();
    let body = requestSpec();
    if (isSweep) {
      try {
        body = sweepRequest();
      } catch (error) {
        $("#form-error").textContent = error.message;
        $("#form-error").hidden = false;
        return;
      }
    }
    const estimateUrl = isSweep ? "/api/sweeps/estimate" : "/api/estimate";
    estimateTimer = setTimeout(async () => {
      try {
        const check = await api(estimateUrl, body);
        if (token !== epoch || request !== estimateRequest) return;
        if (mpi && check.layout) {
          if (!manual) automaticLayout = check.layout;
          $("#execution-plan").textContent = layoutLabel(check.layout);
        }
        if (check.variants) {
          $("#sweep-count").textContent = `${check.variants.length} combinations`;
          $("#sweep-variants").innerHTML = check.variants.map((values) => `<li>${esc(sweepValues(values))}</li>`).join("");
          $("#sweep-preview").hidden = false;
        }
        const name = check.job_name;
        $("#review-job-name").textContent = name;
        if (!spec.name?.trim()) $("#f-name").placeholder = name;
        $("#cut").textContent =
          `${fmt(check.retained)} contacts retained · ${fmt(check.incoming_cut)} incoming and ${fmt(check.outgoing_cut)} outgoing omitted.`;
        $("#form-error").hidden = true;
        $("#launch").disabled = submitting;
      } catch (error) {
        if (token !== epoch || request !== estimateRequest) return;
        $("#cut").textContent = "";
        $("#form-error").textContent = error.message;
        $("#form-error").hidden = false;
        $("#launch").disabled = true;
      }
    }, 180);
  };
  for (const [key] of availableSweepFields) {
    const toggle = $("#toggle-sweep-" + key);
    toggle.onclick = () => {
      const active = !sweep.active[key];
      sweep.active[key] = active;
      toggle.setAttribute("aria-pressed", String(active));
      $("#single-" + key).hidden = active;
      $("#values-" + key).hidden = !active;
      const single = $("#f-" + key);
      const inputs = $("#sweep-" + key);
      single.disabled = active;
      inputs.disabled = !active;
      const visible = active ? inputs : single;
      toggle.parentElement.querySelector("label").htmlFor = visible.id;
      visible.focus();
      refresh();
    };
    $("#sweep-" + key).oninput = (event) => {
      sweep[key] = event.target.value;
      refresh();
    };
  }
  if (mpi) {
    $("#execution-mode").onchange = (event) => {
      const cpus = Math.min(spec.simulate.length || 1, spec.threads || 1, cpuLimit);
      spec.execution = event.target.value === "manual"
        ? { mode: "manual", ranks: automaticLayout?.ranks ?? cpus, threads_per_rank: automaticLayout?.threads_per_rank ?? 1 }
        : { mode: "auto" };
      render();
    };
    if (manual) {
      for (const [id, key] of [["mpi-ranks", "ranks"], ["mpi-threads", "threads_per_rank"]]) {
        $("#" + id).oninput = (event) => {
          spec.execution[key] = event.target.valueAsNumber;
          refresh();
        };
      }
    }
  }
  fields.forEach(
    (field) =>
      ($("#f-" + field).oninput = (e) => {
        spec[field] =
          field === "name"
            ? e.target.value
            : ["compartments_per_cell", "simulation_temperature_c"].includes(field) && !e.target.value
              ? null
              : e.target.valueAsNumber;
        refresh();
      }),
  );
  $("#stim-current").onchange = e => {
    spec.inject = e.target.checked;
    render();
  };
  $("#stim-field").onchange = e => {
    spec.fieldEnabled = e.target.checked;
    spec.field_v_m ??= [0, 0, 1];
    render();
  };
  if (field) {
    const draw = connectFieldPreview(field);
    field.forEach((_, i) => {
      $("#field-" + i).oninput = (event) => {
        field[i] = event.target.valueAsNumber;
        draw();
        refresh();
      };
    });
  }
  if (timesteps.length) $("#f-dt_ms").onchange = (event) => {
    spec.dt_ms = Number(event.target.value);
    render();
  };
  if (cableSettings) $("#f-compartment-grid").onchange = (event) => {
    spec.compartment_grid = event.target.value;
    render();
  };
  $("#f-model").onchange = (event) => {
    spec.model = event.target.value;
    if (!inventory.find(m => m.id === spec.model)?.extracellular_field) spec.fieldEnabled = false;
    spec.compartment_grid = null;
    render();
  };
  if ($("#load-recipe"))
    $("#load-recipe").onclick = handle(async () => {
      const reference = state.catalog.references.find(
        (r) => r.dataset === state.dataset && r.model === "published",
      );
      if (!reference)
        throw Error("The reference recordings are unavailable on this host.");
      if (!inventory.some((model) => model.id === reference.model))
        throw Error("Restore the reference model in Catalog first.");
      const [info, summary] = await Promise.all([
        api(resultUrl(reference.id, "overview")),
        api(resultUrl(reference.id, "summary.json")),
      ]);
      if (token !== epoch) return;
      spec.model = reference.model;
      spec.compartments_per_cell = null;
      spec.compartment_grid = null;
      spec.simulation_temperature_c = null;
      spec.weight =
        summary.conductance_us ?? summary.synapse_parameters?.weight_us ?? 0.01;
      spec.simulate = info.ids;
      spec.fieldEnabled = false;
      spec.inject = true;
      spec.stimulate = info.stimulus.cells || [info.stimulus.cell_id];
      spec.branches = info.branches;
      spec.duration = info.duration;
      spec.amplitude = info.stimulus.amplitude_na;
      spec.onset = info.stimulus.onset_ms ?? 0;
      spec.pulse = info.stimulus.duration_ms;
      cellPickers.delete(spec);
      render();
    });
  $("#experiment").onsubmit = handle(async (e) => {
    e.preventDefault();
    if (picker.needsApply() || $("#launch").disabled || submitting) return;
    submitting = true;
    $("#launch").disabled = true;
    try {
      const queued = sweeping()
        ? await api("/api/sweeps", sweepRequest())
        : await api("/api/runs", requestSpec());
      state.activeJob = queued.runs?.[0] || queued.id;
      toast(
        queued.runs
          ? `Submitted a sweep with ${queued.runs.length} runs.`
          : queued.job_id
          ? `Submitted Slurm job ${queued.job_id}.`
          : "Experiment submitted.",
      );
      route("runs");
    } catch (error) {
      submitting = false;
      if (token === epoch) refresh();
      throw error;
    }
  });
  picker.attach(refresh);
  refresh();
}
function measuredProgress(label, done, total) {
  const numerator = Number(done.replaceAll(",", ""));
  const denominator = Number(total.replaceAll(",", ""));
  return {
    label,
    percent:
      denominator > 0
        ? Math.min(
            100,
            Math.max(0, Math.floor((100 * numerator) / denominator)),
          )
        : null,
  };
}

function jobPhase(log, job) {
  const stages = {
    preparing: "Preparing inputs",
    building: "Building cells",
    integrating: "Simulating",
    saving: "Saving recordings",
    aggregating: "Merging rank recordings",
    rendering: "Rendering propagation video",
    publishing: "Publishing recordings",
  };
  for (const line of log.trim().split("\n").reverse()) {
    const stage = line.match(/^Studio stage: (\w+)$/)?.[1];
    if (stage && stages[stage]) return { label: stages[stage] };
    if (line.includes("NeuronSim results ready"))
      return { label: "Recordings published", percent: 100 };
    const rendered = line.match(/^Propagation video: (\d+)\/(\d+) frames$/);
    if (rendered)
      return measuredProgress(`Rendering video · ${rendered[1]} / ${rendered[2]} frames`, rendered[1], rendered[2]);
    const integrated = line.match(
      /(?:long_protocol: |Simulated )(\d+(?:\.\d+)?)\/(\d+(?:\.\d+)?) ms/,
    );
    if (integrated) {
      const [, done, total] = integrated;
      return Number(done) >= Number(total)
        ? { label: `Saving recordings · ${total} ms integrated` }
        : measuredProgress(`Integrating · ${done} / ${total} ms`, done, total);
    }
    if (
      line.includes("Starting fixed-step simulation") ||
      /^\s*"construction_seconds":/.test(line)
    )
      return { label: "Starting integration" };
    const pairs = line.match(/Connected ([\d,]+)\/([\d,]+) observed pairs/);
    if (pairs)
      return measuredProgress(
        `Connecting cells · ${pairs[1]} / ${pairs[2]} pairs`,
        pairs[1],
        pairs[2],
      );
    if (/All \d+ cells use/.test(line)) return { label: "Connecting cells" };
    const rankBuild = line.match(/Rank (\d+): Building cells (\d+)\/(\d+)/);
    if (rankBuild) {
      const latest = new Map();
      for (const [, rank, built] of log.matchAll(/Rank (\d+): Building cells (\d+)\//g))
        latest.set(rank, Number(built));
      const total = job?.cell_count ?? job?.experiment?.simulate?.length;
      if (total && latest.size === job.experiment.layout?.ranks) {
        const done = [...latest.values()].reduce((a, b) => a + b, 0);
        return measuredProgress(`Building cells · ${fmt(done)} / ${fmt(total)}`, String(done), String(total));
      }
      return { label: `Building cells · rank ${rankBuild[1]} · ${rankBuild[2]} / ${rankBuild[3]}` };
    }
    const built = line.match(
      /(?:Building cells |Loaded )(\d+)\/(\d+)(?: cells)?; elapsed ([\d.]+) s/,
    );
    if (built) {
      const [, done, total, elapsed] = built;
      const label =
        done === total
          ? `Building cells complete · ${fmt(Number(total))} cells · ${elapsed} s elapsed`
          : `Building cells · ${fmt(Number(done))} / ${fmt(Number(total))} · ${elapsed} s elapsed`;
      return measuredProgress(label, done, total);
    }
    const legacy = line.match(
      /Published regional cells \d+\/\d+; elapsed ([\d.]+) s/,
    );
    if (legacy) return { label: `Building cells · ${legacy[1]} s elapsed` };
    if (line.includes("NeuronSim started as Slurm job"))
      return { label: "Preparing input files" };
  }
  return null;
}

function wallTime(run) {
  const seconds = run?.elapsed_seconds;
  if (run?.state !== "COMPLETED" || !Number.isFinite(seconds) || seconds < 0)
    return "";
  const rounded = Math.round(seconds);
  const hours = Math.floor(rounded / 3600);
  const minutes = Math.floor((rounded % 3600) / 60);
  const remainder = rounded % 60;
  const duration =
    seconds < 1
      ? seconds < 0.001
        ? "<1 ms"
        : `${Math.round(seconds * 1000)} ms`
      : [
          hours && `${hours}h`,
          minutes && `${minutes}m`,
          remainder && `${remainder}s`,
        ]
          .filter(Boolean)
          .join(" ");
  return `Wall time ${run.elapsed_estimated ? "≈" : ""}${duration}`;
}

function compartmentUsage(run) {
  const counts = run?.compartment_counts;
  if (!counts) return "";
  const min = fmt(counts.min_per_cell);
  const perCell =
    counts.min_per_cell === counts.max_per_cell
      ? min
      : `${min}–${fmt(counts.max_per_cell)}`;
  return `${fmt(counts.total)} compartments · ${perCell} per cell`;
}

function showJobProgress(job, log) {
  const phase = ["RUNNING", "COMPLETING"].includes(job.state) ? jobPhase(log, job) : null;
  const complete = job.state === "COMPLETED";
  const waiting = ["CREATED", "SUBMITTING", "QUEUED", "PENDING", "CONFIGURING"].includes(job.state);
  const reason = job.detail && job.detail !== "None" ? job.detail : "";
  const label = complete
    ? ["Completed", "Recordings ready", wallTime(job)]
        .filter(Boolean)
        .join(" · ")
    : waiting
      ? [job.state === "CONFIGURING" ? "Starting worker" : "Waiting for worker", reason].filter(Boolean).join(" · ")
      : phase?.label || reason || (job.state === "RUNNING" ? "Starting worker" : job.state);
  const status = $("#job-progress");
  if (status.textContent !== label) status.textContent = label;

  const visible =
    complete || ["RUNNING", "CONFIGURING", "COMPLETING"].includes(job.state);
  const meter = $("#job-meter");
  meter.hidden = !visible;
  if (!visible) return;
  const progress = $("#job-progress-bar");
  const value = complete ? 100 : phase?.percent;
  if (value == null) progress.removeAttribute("value");
  else progress.value = value;
  $("#job-meter-label").textContent = complete
    ? "Job complete"
    : value == null
      ? "Working"
      : "Stage progress";
  $("#job-meter-value").textContent = value == null ? "" : `${value}%`;
}
function statePill(s) {
  const status = s.state;
  return `<span class="pill ${status === "COMPLETED" ? "ok" : activeStates.has(status) ? "" : "warn"}">${esc(status.replaceAll("_", " "))}</span>`;
}
async function listRuns(...selectedIds) {
  const rows = await api("/api/runs");
  // Replay and Compare can open a recording older than the recent-run window.
  for (const id of new Set(selectedIds)) {
    if (/^[a-f0-9]{32}$/.test(id) && !rows.some(row => row.id === id)) {
      const run = await api(resultUrl(id, "status"));
      if (run.experiment.dataset === state.dataset) rows.push(run);
    }
  }
  state.runList = rows;
}
const runDateFormat = new Intl.DateTimeFormat(undefined, {
  year: "numeric", month: "short", day: "numeric",
  hour: "numeric", minute: "2-digit", timeZoneName: "short",
});
function runCreatedAt(value) {
  if (!value) return "";
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) return "";
  return `<small>Created <time datetime="${date.toISOString()}">${esc(runDateFormat.format(date))}</time></small>`;
}
function somaCsvLink(id) {
  return `<a class="btn small" href="${resultUrl(id, "soma_voltage.csv")}" download
    title="Membrane potential of every recorded soma (mV) at every sample (ms)">Soma CSV</a>`;
}
function runRows(list, selectedId) {
  const groups = new Map();
  for (const run of list) {
    const key = run.sweep?.id || run.id;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(run);
  }
  const row = (run) => `<div class="job${run.id === selectedId ? " is-selected" : ""}"><div><strong class="job-name">${esc(run.sweep ? sweepValues(run.sweep.values) : run.experiment.name || run.model_name || modelLabel(run.experiment.model))}</strong>
    ${runCreatedAt(run.created)}
    ${run.sweep ? `<small>Combination ${run.sweep.variant} of ${run.sweep.total} · Attempt ${run.sweep.attempt}${run.latest_attempt ? "" : " · Previous attempt"}</small>` : ""}
    <small>${run.experiment.name ? esc(run.model_name || modelLabel(run.experiment.model)) + " · " : ""}${run.id.slice(0, 8)} · ${run.cell_count ?? run.experiment.simulate.length} cells · ${run.experiment.duration} ms simulated${run.job_id ? ` · Slurm #${esc(run.job_id)}` : ""}${wallTime(run) ? ` · ${esc(wallTime(run))}` : ""}</small>
    ${run.experiment.compartments_per_cell ? `<small>${fmt(run.experiment.compartments_per_cell)} compartments/cell requested${run.compartment_counts ? ` · ${esc(compartmentUsage(run))}` : ""}</small>` : ""}</div>
    ${statePill(run)}<div class="actions">${button("Logs", `data-logs="${run.id}" aria-pressed="${run.id === selectedId}" aria-controls="run-log-pane"`, "small")}
    ${button("Duplicate", `data-duplicate="${run.id}"`, "small")}
    ${
      run.state === "COMPLETED"
        ? button("Replay", `data-replay="${run.id}"`, "small") + somaCsvLink(run.id)
        : run.retryable
          ? button("Retry", `data-retry="${run.id}"`, "small")
          : activeStates.has(run.state) && (run.source === "local" || run.job_id)
          ? button("Cancel", `data-cancel="${run.id}"`, "small danger")
          : ""
    }</div></div>`;
  const sections = Array.from(groups.values(), (runs) => {
    const group = runs[0].sweep;
    if (!group) return row(runs[0]);
    runs.sort((a, b) => a.sweep.variant - b.sweep.variant || b.sweep.attempt - a.sweep.attempt);
    const finished = runs.filter((run) => run.latest_attempt && run.state === "COMPLETED");
    return `<section class="sweep-group" aria-label="${esc(group.name)}">
      <div class="sweep-group-head"><div><strong>${esc(group.name)}</strong><small>${finished.length} of ${group.total} completed</small></div>
      ${finished.length >= 2 ? button("Compare", `data-sweep-compare="${group.id}"`, "small") : ""}</div>
      ${runs.map(row).join("")}</section>`;
  });
  return sections.join("") || '<div class="empty">No experiments submitted for this dataset yet.</div>';
}

function connectJobLog() {
  const output = $("#job-log");
  const control = $("#follow-log");
  let following = true;
  let latest = "";
  function updateButton() {
    control.textContent = following ? "Pause follow" : "Follow latest";
  }
  function showLatest() {
    if (output.textContent !== latest) output.textContent = latest;
    output.scrollTop = output.scrollHeight;
  }
  control.onclick = () => {
    following = !following;
    updateButton();
    if (following) showLatest();
  };
  output.onscroll = () => {
    if (
      following &&
      output.scrollHeight - output.clientHeight - output.scrollTop > 12
    ) {
      following = false;
      updateButton();
    }
  };
  return (log) => {
    latest = log || "Waiting for scheduler output…";
    if (following && output.textContent !== latest) showLatest();
  };
}

const runHistory = new Map();
function runPage(dataset, after) {
  const query = new URLSearchParams({ summary: 1, dataset, limit: 20 });
  if (after) query.set("after", after);
  return api("/api/runs?" + query);
}

async function runs(token) {
  const dataset = state.dataset;
  const caption = state.catalog.datasets.find(d => d.id === dataset)?.name ?? dataset;
  let history = runHistory.get(dataset);
  const cached = history?.runs.length &&
    (!state.activeJob || history.runs.some(r => r.id === state.activeJob));
  if (!cached) {
    page.innerHTML = header("Runs", caption) +
      panel("Experiments", '<div class="empty" role="status">Loading experiments…</div>');
    const first = await runPage(dataset);
    if (token !== epoch) return;
    history = { ...first, refreshed: Date.now(), scroll: 0 };
    runHistory.set(dataset, history);
  }
  const reference = state.catalog.references.filter(run => run.dataset === dataset);
  let list = history.runs;
  const current =
    list.find((run) => run.id === state.activeJob) ||
    list.find((run) => activeStates.has(run.state)) ||
    list[0];
  history.selected = state.activeJob = current?.id;
  let rowMarkup = runRows(list, current?.id);
  page.innerHTML =
    header(
      "Runs",
      `${caption} · ${state.catalog.scheduler === "slurm" ? "Slurm scheduler" : "Local scheduler"}`,
      button("New experiment", 'id="new-run"', "primary"),
    ) +
    `<div class="stack"><div class="runs-workspace">
    ${panel("Experiments", `<div id="run-rows" tabindex="0" aria-label="Experiments list"><div id="run-items">${rowMarkup}</div><div id="run-more" role="status" hidden></div></div>`)}
    <div id="run-log-pane">${
      current
        ? panel(
            `Job log · ${current.job_id ? "Slurm #" + esc(current.job_id) : current.id.slice(0, 8)}`,
            `<div class="panel-body">${current.experiment?.layout ? `<div class="notice">${esc(layoutLabel(current.experiment.layout))}</div>` : ""}<div id="job-progress" class="notice" role="status">${esc(current.detail || current.state)}</div>
      <div class="job-meter" id="job-meter" hidden>
        <div class="job-meter-caption"><span id="job-meter-label">Stage progress</span><strong id="job-meter-value"></strong></div>
        <progress id="job-progress-bar" max="100" aria-labelledby="job-meter-label" aria-describedby="job-progress"></progress>
      </div>
      <pre class="log" id="job-log" tabindex="0" aria-label="Job log output">Loading log…</pre>
      <div class="run-provenance"><a class="btn small" href="${resultUrl(current.id, "manifest.json")}">Download manifest</a>
      <a class="btn small" id="job-runtime" href="${resultUrl(current.id, "runtime.json")}" hidden>Download runtime</a>
      <small id="job-runtime-summary" class="notice"></small></div></div>`,
            button(
              "Pause follow",
              'id="follow-log" aria-controls="job-log"',
              "small",
            ),
          )
        : panel(
            "Job log",
            '<div class="empty">Submit an experiment to see its log.</div>',
          )
    }
    </div></div>
    ${panel(
      "Saved reference runs",
      `<div id="reference-runs" class="panel-body references">${
        reference
          .map((run) => button(esc(nameFor(run.id)), `data-replay="${run.id}"`))
          .join("") ||
        '<span class="muted">No saved reference runs on this host.</span>'
      }</div>`,
    )}</div>`;
  $("#new-run").onclick = () => route("experiment");

  function replayRun(id) {
    state.replayId = id;
    state.time = 0;
    route("replay");
  }
  $("#reference-runs").onclick = (event) => {
    const id = event.target.closest("[data-replay]")?.dataset.replay;
    if (id) replayRun(id);
  };

  const rowContainer = $("#run-rows");
  const items = $("#run-items");
  const more = $("#run-more");
  let loading = false;
  rowContainer.scrollTop = history.scroll;
  rowContainer.onscroll = () => {
    history.scroll = rowContainer.scrollTop;
    loadOlder();
  };
  function updateRows() {
    const updated = runRows(list, current?.id);
    if (updated === rowMarkup) return;
    const top = rowContainer.scrollTop;
    items.innerHTML = updated;
    rowMarkup = updated;
    rowContainer.scrollTop = top;
  }
  async function loadOlder() {
    if (token !== epoch || loading || !history.next || !more.hidden ||
        rowContainer.scrollHeight - rowContainer.scrollTop - rowContainer.clientHeight > 300) return;
    loading = true;
    more.textContent = "Loading older experiments…";
    more.hidden = false;
    try {
      const older = await runPage(dataset, history.next);
      if (token !== epoch) return;
      const ids = new Set(list.map(run => run.id));
      const added = older.runs.filter(run => !ids.has(run.id));
      list.push(...added);
      history.next = older.next;
      if (added.length) {
        const markup = runRows(added, current?.id);
        items.insertAdjacentHTML("beforeend", markup);
        rowMarkup += markup;
        if (added.some(run => activeStates.has(run.state))) scheduleRefresh();
      }
      more.hidden = true;
      requestAnimationFrame(loadOlder);
    } catch {
      if (token !== epoch) return;
      more.innerHTML = 'Could not load older experiments. ' + button("Retry", 'type="button"', "small");
      more.querySelector("button").onclick = () => {
        more.hidden = true;
        loadOlder();
      };
    } finally {
      loading = false;
    }
  }
  requestAnimationFrame(loadOlder);
  rowContainer.onclick = handle(async (event) => {
    const control = event.target.closest("button");
    if (!control) return;
    const { replay, logs, duplicate, cancel, retry, sweepCompare } = control.dataset;
    if (replay) {
      replayRun(replay);
    } else if (sweepCompare) {
      const finished = list.filter((run) => run.sweep?.id === sweepCompare && run.latest_attempt && run.state === "COMPLETED")
        .sort((a, b) => a.sweep.variant - b.sweep.variant);
      if (finished.length < 2) return;
      state.compareA = finished[0].id;
      state.compareB = finished[1].id;
      route("compare");
    } else if (logs) {
      if (state.activeJob !== logs) {
        history.scroll = rowContainer.scrollTop;
        state.activeJob = logs;
        await render();
      }
      if (state.activeJob === logs) {
        if (matchMedia("(max-width: 1050px)").matches)
          $("#run-log-pane")?.scrollIntoView({ block: "start" });
        else
          $("#run-rows [data-logs][aria-pressed=true]")?.focus({
            preventScroll: true,
          });
      }
    } else if (duplicate) {
      let run = list.find((item) => item.id === duplicate);
      if (!run.experiment.simulate) {
        control.disabled = true;
        try {
          run = await api(resultUrl(duplicate, "status"));
        } finally {
          control.disabled = false;
        }
        if (token !== epoch) return;
      }
      const copy = structuredClone(run.experiment);
      copy.simulation_temperature_c ??= null;
      if (copy.name_source === "auto") copy.name = "";
      if (copy.execution?.mode === "auto") copy.threads = copy.execution.total_cpus ?? copy.threads;
      state.drafts[state.dataset] = copy;
      delete state.sweepDrafts[state.dataset];
      route("experiment");
    } else if (retry) {
      control.disabled = true;
      try {
        const attempt = await api(resultUrl(retry, "retry"), {});
        state.activeJob = attempt.id;
        toast("Retry submitted.");
        await render();
      } finally {
        control.disabled = false;
      }
    } else if (cancel) {
      control.disabled = true;
      try {
        await api(resultUrl(cancel, "cancel"), {});
        toast("Cancellation requested.");
        await refreshRuns();
      } finally {
        control.disabled = false;
      }
    }
  });

  const showLog = current ? connectJobLog() : null;
  if (current) showJobProgress(current, "");
  let refreshVersion = 0;
  async function refreshLog(version = refreshVersion) {
    if (!current) return;
    const job = list.find((run) => run.id === current.id) || current;
    const info = await api(resultUrl(job.id, "logs"));
    if (token !== epoch || version !== refreshVersion) return;
    showLog(info.log);
    showJobProgress(job, info.log);
    const runtime = job.runtime_versions;
    $("#job-runtime").hidden = !runtime;
    $("#job-runtime-summary").textContent = runtime
      ? `NEURON ${runtime.neuron} · Python ${runtime.python} · ${runtime.architecture}`
      : "";
  }

  async function refreshRuns() {
    const version = ++refreshVersion;
    clearTimeout(pollTimer);
    try {
      const first = await runPage(dataset);
      if (token !== epoch || version !== refreshVersion) return;
      // Bridge a gap if more than one page arrived while Runs was closed.
      const known = new Set(list.map(run => run.id));
      while (first.next && !first.runs.some(run => known.has(run.id))) {
        const next = await runPage(dataset, first.next);
        if (token !== epoch || version !== refreshVersion) return;
        first.runs.push(...next.runs);
        first.next = next.next;
      }
      const fresh = new Map(first.runs.map(run => [run.id, run]));
      // Older completed pages are immutable. Only poll active jobs outside page one.
      const active = list.filter(run => !fresh.has(run.id) && activeStates.has(run.state));
      for (const run of active) {
        fresh.set(run.id, await api(resultUrl(run.id, "status")));
        if (token !== epoch || version !== refreshVersion) return;
      }
      const firstIds = new Set(first.runs.map(run => run.id));
      const tail = list.filter(run => !firstIds.has(run.id));
      if (!tail.length) history.next = first.next;
      history.runs = list = [...first.runs, ...tail.map(run => fresh.get(run.id) || run)];
      history.refreshed = Date.now();
      updateRows();
      await refreshLog(version);
    } catch (error) {
      if (token !== epoch || version !== refreshVersion) return;
      if ($("#job-progress"))
        $("#job-progress").textContent = "Unable to refresh logs. Retrying…";
      else toast(error.message);
      pollTimer = setTimeout(refreshRuns, 2600);
      return;
    }
    if (version === refreshVersion) scheduleRefresh();
  }

  function scheduleRefresh() {
    if (token === epoch && list.some((run) => activeStates.has(run.state))) {
      clearTimeout(pollTimer);
      pollTimer = setTimeout(refreshRuns, 2600);
    }
  }

  if (cached && Date.now() - history.refreshed > 1000) return refreshRuns();
  try {
    await refreshLog();
  } catch (error) {
    if (token !== epoch) return;
    $("#job-progress").textContent = "Unable to refresh logs. Retrying…";
    pollTimer = setTimeout(refreshRuns, 2600);
    return;
  }
  scheduleRefresh();
}
const replayPlaybackIcons = {
  Play: "M8 5v14l11-7z",
  Pause: "M7 5h4v14H7zM13 5h4v14h-4z",
};
function setReplayPlaying(control, playing) {
  if (!control) return;
  const label = playing ? "Pause" : "Play";
  control.setAttribute("aria-label", label);
  control.title = label;
  control.querySelector("path").setAttribute("d", replayPlaybackIcons[label]);
}
function stopReplay() {
  clearInterval(replayTimer);
  replayTimer = null;
  clearTimeout(frameTimer);
  $("#propagation-player")?.pause();
  setReplayPlaying($("#play"), false);
}
function syncReplayAddress() {
  if (location.hash !== "#replay") return;
  const url = new URL(location.href);
  url.searchParams.set("dataset", state.dataset);
  if (state.replayId) {
    url.searchParams.set("run", state.replayId);
    url.searchParams.set("t", String(state.time));
  } else {
    url.searchParams.delete("run");
    url.searchParams.delete("t");
  }
  const root = selected();
  if (root) url.searchParams.set("cell", root);
  else url.searchParams.delete("cell");
  if (url.href !== location.href) history.replaceState(history.state, "", url);
}
const plotLeft = 44;
const plotWidth = (width) => Math.max(1, width - plotLeft - 15);
const clamp = (value, low, high) => Math.min(high, Math.max(low, value));

function stimulusWindow(info, spec) {
  const recorded = info.stimulus;
  if (spec?.baseline || (!recorded?.field_v_m && recorded?.cells?.length === 0)) return null;
  const onset = recorded?.onset_ms ?? recorded?.delay_ms ?? spec?.onset;
  const pulse = recorded?.duration_ms ?? spec?.pulse;
  if (!Number.isFinite(onset) || !Number.isFinite(pulse) || pulse <= 0) return null;
  const start = Math.max(0, onset), end = Math.min(info.duration, onset + pulse);
  if (end <= start) return null;
  const fieldStart = recorded?.field_onset_ms ?? spec?.field_onset;
  const fieldWidth = recorded?.field_duration_ms ?? spec?.field_pulse;
  const combined = Number.isFinite(fieldStart) && Number.isFinite(fieldWidth);
  return { start, end, label: combined ? "Clamp" : recorded?.field_v_m ? "Field" : "Stimulus",
    field: combined ? {start: fieldStart, end: fieldStart + fieldWidth} : null };

}

function drawTimeAxis({ ctx, w, h }, window, top, stimulus) {
  const width = plotWidth(w);
  const span = window.end - window.start;
  const x = (time) => plotLeft + ((time - window.start) / span) * width;
  for (const band of [stimulus, stimulus?.field]) {
    if (!band) continue;
    const start = Math.max(band.start, window.start);
    const end = Math.min(band.end, window.end);
    if (end <= start) continue;
    const left = Math.min(x(start), plotLeft + width - 1);
    const bandWidth = Math.max(1, x(end) - left);
    const color = band === stimulus ? "#f7c477" : "#72cffc";
    ctx.fillStyle = color + "26";
    ctx.fillRect(left, top, bandWidth, h - 22 - top);
    ctx.fillStyle = color + "b3";
    ctx.fillRect(left, top + (band === stimulus ? 0 : 3), bandWidth, 2);
  }
  const tickSize = span / Math.max(2, Math.floor(width / 80));
  const power = 10 ** Math.floor(Math.log10(tickSize));
  const interval = [1, 2, 5, 10].find((n) => n * power >= tickSize) * power;
  ctx.font = "11px monospace";
  ctx.strokeStyle = "#2e435a";
  ctx.fillStyle = "#a1b1c5";
  ctx.lineWidth = 1;
  ctx.textAlign = "center";
  for (
    let tick = Math.ceil(window.start / interval);
    tick * interval <= window.end;
    tick++
  ) {
    const time = tick * interval;
    const px = x(time);
    const label = fmt(time) + " ms";
    const half = ctx.measureText(label).width / 2;
    ctx.beginPath();
    ctx.moveTo(px, top);
    ctx.lineTo(px, h - 22);
    ctx.stroke();
    ctx.fillText(label, clamp(px, half + 3, w - half - 3), h - 6);
  }
  ctx.textAlign = "left";
  return x;
}

function paintTrace(
  canvas,
  traces,
  duration,
  time,
  window = { start: 0, end: duration },
  stimulus,
) {
  if (!canvas?.isConnected || !canvas.clientWidth) return;
  const surface = canvasSize(canvas);
  if (!surface) return;
  const { ctx, w, h } = surface;
  const x = drawTimeAxis(surface, window, 12, stimulus);
  const voltages = traces.filter((d) => d?.recorded);
  const low = Math.min(-80, ...voltages.flatMap((d) => d.v)),
    high = Math.max(30, ...voltages.flatMap((d) => d.v));
  const y = (v) => h - 22 - ((v - low) / (high - low)) * (h - 36);
  ctx.font = "11px monospace";
  ctx.strokeStyle = "#2e435a";
  ctx.fillStyle = "#a1b1c5";
  ctx.lineWidth = 1;
  for (const v of [-80, -40, 0, 30]) {
    ctx.beginPath();
    ctx.moveTo(44, y(v));
    ctx.lineTo(w - 15, y(v));
    ctx.stroke();
    ctx.fillText(v + "", 12, y(v) + 4);
  }
  ctx.fillText("mV", 12, 13);
  ctx.save();
  ctx.beginPath();
  ctx.rect(plotLeft, 12, plotWidth(w), h - 34);
  ctx.clip();
  traces.forEach((d, i) => {
    if (!d?.recorded) return;
    ctx.strokeStyle = i ? "#c3a4ff" : "#61e4c3";
    ctx.lineWidth = 1.35;
    ctx.beginPath();
    const first = d.t.findIndex((t) => t >= window.start);
    if (first < 0) return;
    const start = Math.max(0, first - 1);
    for (let j = start; j < d.t.length; j++) {
      const p = [x(d.t[j]), y(d.v[j])];
      if (j === start) ctx.moveTo(...p);
      else ctx.lineTo(...p);
      if (d.t[j] >= window.end) break;
    }
    ctx.stroke();
  });
  if (!voltages.length) {
    ctx.fillStyle = "#a1b1c5";
    ctx.fillText("No voltage recording for this cell", 55, h / 2);
  }
  ctx.strokeStyle = "#f7c477";
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(x(time), 12);
  ctx.lineTo(x(time), h - 22);
  ctx.stroke();
  ctx.restore();
}
function paintRaster(info, time, window, stimulus) {
  const canvas = $("#raster");
  if (!canvas?.clientWidth) return;
  const surface = canvasSize(canvas);
  if (!surface) return;
  const { ctx, w, h } = surface;
  const y = (i) => h - 24 - (i / Math.max(1, info.ids.length - 1)) * (h - 40);
  ctx.fillStyle = "#0f1927";
  ctx.fillRect(0, 0, w, h);
  const x = drawTimeAxis(surface, window, 15, stimulus);
  ctx.fillText("Cell", 9, 14);
  ctx.strokeStyle = "#2e435a";
  ctx.strokeRect(plotLeft, 15, plotWidth(w), h - 37);
  ctx.save();
  ctx.beginPath();
  ctx.rect(plotLeft, 15, plotWidth(w) + 1, h - 37);
  ctx.clip();
  const visible = [];
  for (const [t, root] of info.events) {
    if (t < window.start) continue;
    if (t > window.end) break;
    visible.push([t, root]);
    ctx.fillStyle = root === selected() ? "#ffd38f" : "#78cdff99";
    ctx.fillRect(
      x(t),
      y(state.voltageIndex[root]),
      root === selected() ? 3 : 1.4,
      root === selected() ? 3 : 1.5,
    );
  }
  ctx.strokeStyle = "#f7c477";
  ctx.beginPath();
  ctx.moveTo(x(time), 14);
  ctx.lineTo(x(time), h - 22);
  ctx.stroke();
  ctx.restore();
  canvas.onclick = handle(async (e) => {
    const px = e.offsetX,
      py = e.offsetY;
    let best = 12,
      event = null;
    for (const [t, id] of visible) {
      const distance = Math.hypot(px - x(t), py - y(state.voltageIndex[id]));
      if (distance < best) {
        best = distance;
        event = [t, id];
      }
    }
    if (event) {
      state.time = event[0];
      await choose(event[1]);
    } else if (state.setReplayTime)
      state.setReplayTime(
        window.start +
          clamp((px - plotLeft) / plotWidth(w), 0, 1) *
            (window.end - window.start),
      );
  });
}

function connectTimeZoom(id, info, redraw) {
  const duration = info.duration;
  if (state.replayWindow?.id !== id)
    state.replayWindow = { id, start: 0, end: duration };
  const range = state.replayWindow;
  const minSpan = Math.min(
    duration,
    (20 * duration) / Math.max(1, info.samples - 1),
  );
  const charts = [$("#raster"), $("#trace")];
  const update = () => {
    const span = range.end - range.start;
    const scale = duration / span;
    $("#chart-scale").textContent =
      `${fmt(range.start)}–${fmt(range.end)} ms · ${scale.toFixed(1)}×`;
    $("#chart-zoom-in").disabled = span <= minSpan + 1e-9;
    $("#chart-zoom-out").disabled = span >= duration - 1e-9;
    $("#chart-zoom-reset").disabled = $("#chart-zoom-out").disabled;
    for (const canvas of charts)
      canvas.classList.toggle("can-pan", !$("#chart-zoom-out").disabled);
    redraw(range);
  };
  const zoom = (factor, anchor) => {
    const span = range.end - range.start;
    const next = clamp(span * factor, minSpan, duration);
    if (Math.abs(next - span) < 1e-9) return false;
    range.start = clamp(
      range.start + (span - next) * anchor,
      0,
      duration - next,
    );
    range.end = range.start + next;
    update();
    return true;
  };
  for (const canvas of charts) {
    let drag;
    let dragged = false;
    canvas.addEventListener("pointerdown", (event) => {
      if (
        !event.isPrimary ||
        event.button !== 0 ||
        event.pointerType === "touch"
      )
        return;
      dragged = false;
      drag = {
        pointerId: event.pointerId,
        x: event.clientX,
        start: range.start,
        span: range.end - range.start,
      };
      canvas.setPointerCapture(event.pointerId);
    });
    canvas.addEventListener("pointermove", (event) => {
      if (event.pointerId !== drag?.pointerId) return;
      const delta = event.clientX - drag.x;
      if (!dragged && Math.abs(delta) < 4) return;
      dragged = true;
      if (drag.span >= duration - 1e-9) return;
      canvas.classList.add("panning");
      const start = clamp(
        drag.start - (delta / plotWidth(canvas.clientWidth)) * drag.span,
        0,
        duration - drag.span,
      );
      if (start === range.start) return;
      range.start = start;
      range.end = start + drag.span;
      update();
    });
    const finishDrag = (event) => {
      if (event.pointerId !== drag?.pointerId) return;
      drag = undefined;
      canvas.classList.remove("panning");
    };
    canvas.addEventListener("pointerup", finishDrag);
    canvas.addEventListener("pointercancel", finishDrag);
    canvas.addEventListener("lostpointercapture", finishDrag);
    canvas.addEventListener(
      "click",
      (event) => {
        if (!dragged || !event.detail || event.pointerType === "touch") return;
        dragged = false;
        event.stopImmediatePropagation();
      },
      { capture: true },
    );
    canvas.addEventListener(
      "wheel",
      (event) => {
        if (drag || !event.deltaY || event.ctrlKey || event.metaKey) return;
        const anchor = clamp(
          (event.offsetX - plotLeft) / plotWidth(canvas.clientWidth),
          0,
          1,
        );
        const pixels =
          event.deltaY *
          (event.deltaMode === 1
            ? 16
            : event.deltaMode === 2
              ? canvas.clientHeight
              : 1);
        if (zoom(Math.exp(clamp(pixels, -500, 500) * 0.004), anchor))
          event.preventDefault();
      },
      { passive: false },
    );
  }
  $("#chart-zoom-in").onclick = () => zoom(0.5, 0.5);
  $("#chart-zoom-out").onclick = () => zoom(2, 0.5);
  $("#chart-zoom-reset").onclick = () => {
    range.start = 0;
    range.end = duration;
    update();
  };
  const observer = new ResizeObserver(() => redraw(range));
  for (const canvas of charts) observer.observe(canvas);
  $("#morph").addEventListener("studio-dispose", () => observer.disconnect(), {
    once: true,
  });
  update();
  return () => redraw(range);
}

function playbackControls(duration, stimulus) {
  const slider = `<input id="scrub" aria-label="Replay time" type="range" min="0" max="${duration}" step=".1" value="${state.time}" ${stimulus ? 'aria-describedby="stimulus-window-caption"' : ""}>`;
  const bandStyle = (band, prefix) => band
    ? `--${prefix}-start:${100 * band.start / duration}%;--${prefix}-end:${100 * band.end / duration}%;` : "";
  const second = stimulus?.field;
  const timeline = stimulus ? `<div class="stimulus-timeline ${second ? "dual" : ""}" style="${bandStyle(stimulus, "stimulus")}${bandStyle(second, "field")}">
    ${slider}<span id="stimulus-window-caption" class="stimulus-window-caption">${stimulus.label} ${fmt(stimulus.start)}–${fmt(stimulus.end)} ms${second ? `<br><span>Field ${fmt(second.start)}–${fmt(second.end)} ms</span>` : ""}</span>
  </div>` : slider;
  const playIcon = `<svg width="16" height="16" viewBox="0 0 24 24" aria-hidden="true" fill="currentColor"><path d="${replayPlaybackIcons.Play}"/></svg>`;
  return `<div class="transport">${button(playIcon, 'id="play" type="button" aria-label="Play" title="Play"', "small primary")}${button("− frame", 'id="back"', "small")}${button("+ frame", 'id="forward"', "small")}
    ${timeline}
    <span id="time" class="time mono"></span><select id="speed" aria-label="Playback speed">${options(
      [
        ["0.5", "0.5×"],
        ["1", "1×"],
        ["2", "2×"],
      ],
      "1",
    )}</select></div>`;
}
function hookReplayDivider(stage, canvas) {
  const divider = stage.querySelector(".replay-divider");
  const stacked = matchMedia("(max-width: 820px)");
  const minimum = 25, maximum = 70;
  const defaultShare = () => stacked.matches ? 51 : 58;
  const get = () => state.replayVideoShare ?? defaultShare();
  const render = () => {
    stage.style.setProperty("--replay-video-share", `${get()}%`);
    divider.setAttribute("aria-orientation", stacked.matches ? "horizontal" : "vertical");
    divider.setAttribute("aria-valuenow", String(get()));
    divider.setAttribute("aria-valuetext", `${get()}% video`);
  };
  const set = (value) => {
    state.replayVideoShare = Math.round(clamp(value, minimum, maximum));
    render();
  };
  divider.setAttribute("aria-valuemin", String(minimum));
  divider.setAttribute("aria-valuemax", String(maximum));
  stacked.addEventListener("change", render);
  canvas.addEventListener("studio-dispose", () => stacked.removeEventListener("change", render), { once: true });
  divider.onpointerdown = (event) => {
    if (event.button !== 0 || !event.isPrimary) return;
    divider.focus({ preventScroll: true });
    divider.setPointerCapture(event.pointerId);
  };
  divider.onpointermove = (event) => {
    if (!divider.hasPointerCapture(event.pointerId)) return;
    const bounds = divider.parentElement.getBoundingClientRect();
    const fraction = stacked.matches
      ? (bounds.bottom - event.clientY) / bounds.height
      : (bounds.right - event.clientX) / bounds.width;
    set(fraction * 100);
  };
  divider.ondblclick = () => {
    state.replayVideoShare = undefined;
    render();
  };
  divider.onkeydown = (event) => {
    if (event.key === "Home") set(minimum);
    else if (event.key === "End") set(maximum);
    else if (event.key === (stacked.matches ? "ArrowUp" : "ArrowLeft")) set(get() + 5);
    else if (event.key === (stacked.matches ? "ArrowDown" : "ArrowRight")) set(get() - 5);
    else return;
    event.preventDefault();
  };
  render();
  return divider;
}
function connectVideoPlayback(player, video, cells, dt, token, get, display) {
  const times = video.frame_times_ms;
  const last = times.length - 1;
  const stage = player.closest(".map-stage");
  const media = player.parentElement;
  const canvas = $("#morph");
  const divider = hookReplayDivider(stage, canvas);
  const play = $("#play");
  const scrub = $("#scrub");
  const speed = $("#speed");
  const status = $("#replay-video-status");
  const blockSize = clamp(Math.floor(75000 / cells), 1, 24);
  const stride = Math.max(1, Math.round((times[1] - times[0]) / dt));
  const blocks = new Map();
  let wanted = -1;
  let displayed = -1;
  let cancelFrame;

  function frameIndex(time) {
    let low = 0, high = last;
    while (low < high) {
      const middle = (low + high) >> 1;
      if (times[middle] < time) low = middle + 1;
      else high = middle;
    }
    return low > 0 && time - times[low - 1] <= times[low] - time ? low - 1 : low;
  }

  function show(mode) {
    state.replayPresentation = mode;
    stage.dataset.replayView = mode;
    divider.hidden = mode !== "split";
    media.hidden = mode === "map";
    canvas.hidden = mode === "video";
    for (const button of stage.querySelectorAll("[data-replay-presentation]")) {
      button.setAttribute("aria-pressed", String(button.dataset.replayPresentation === mode));
    }
    if (mode !== "video") drawMorph();
    untrack();
    track();
  }

  function message(text = "") {
    if (status.textContent !== text) status.textContent = text;
    status.hidden = !text;
  }

  function present() {
    const first = Math.floor(wanted / blockSize) * blockSize;
    const frame = blocks.get(first)?.frames?.[wanted - first];
    if (token === epoch && wanted !== displayed && frame) {
      displayed = wanted;
      message();
      display(frame);
    }
  }

  function load(first) {
    if (first > last || blocks.has(first)) return;
    const block = {};
    blocks.set(first, block);
    const count = Math.min(blockSize, times.length - first);
    get(times[first] - dt / 4, count, stride).then((frames) => {
      block.frames = frames;
      present();
    }).catch((error) => {
      blocks.delete(first);
      if (token !== epoch || Math.floor(wanted / blockSize) * blockSize !== first) return;
      player.pause();
      message("Could not load the replay frame. Press Play to retry.");
      toast(error.message);
    });
  }

  function sync(index) {
    if (token !== epoch || index === wanted) return;
    wanted = index;
    const first = Math.floor(index / blockSize) * blockSize;
    load(first);
    if (index - first >= Math.floor(blockSize / 3)) load(first + blockSize);
    for (const key of blocks.keys()) {
      if (key < first - blockSize || key > first + blockSize) blocks.delete(key);
    }
    present();
  }

  const mediaIndex = (time) => clamp(Math.floor(time * video.fps + 1e-4), 0, last);
  const readMedia = () => sync(mediaIndex(player.currentTime));
  const track = () => {
    if (player.paused || token !== epoch) return;
    if (!media.hidden && player.requestVideoFrameCallback) {
      const callback = player.requestVideoFrameCallback((_, frame) => {
        sync(mediaIndex(frame.mediaTime));
        track();
      });
      cancelFrame = () => player.cancelVideoFrameCallback(callback);
    } else {
      const callback = requestAnimationFrame(() => {
        readMedia();
        track();
      });
      cancelFrame = () => cancelAnimationFrame(callback);
    }
  };
  const untrack = () => {
    cancelFrame?.();
    cancelFrame = undefined;
  };

  function seek(index) {
    player.pause();
    player.currentTime = index / video.fps;
    sync(index);
  }

  for (const button of stage.querySelectorAll("[data-replay-presentation]")) {
    button.onclick = () => show(button.dataset.replayPresentation);
  }
  show(stage.dataset.replayView);
  player.onseeked = readMedia;
  player.onplay = () => {
    untrack();
    setReplayPlaying(play, true);
    track();
  };
  player.onpause = () => {
    untrack();
    if (token === epoch && player.paused) {
      setReplayPlaying(play, false);
      syncReplayAddress();
    }
  };
  player.onended = () => sync(last);
  player.onerror = () => message("The propagation video could not be loaded.");
  speed.onchange = () => { player.playbackRate = Number(speed.value); };
  canvas.addEventListener("studio-dispose", untrack, { once: true });
  state.setReplayTime = (time) => seek(frameIndex(time));
  scrub.oninput = () => state.setReplayTime(Number(scrub.value));
  $("#back").onclick = () => seek(Math.max(0, wanted - 1));
  $("#forward").onclick = () => seek(Math.min(last, wanted + 1));
  play.onclick = handle(async () => {
    if (!player.paused) {
      player.pause();
      return;
    }
    if (player.ended || wanted === last) seek(0);
    load(Math.floor(wanted / blockSize) * blockSize);
    player.playbackRate = Number(speed.value);
    await player.play();
  });
  seek(frameIndex(state.time));
}

function connectPlayback(primaryId, info, token, afterDraw) {
  let request = 0,
    clip = [],
    playback = 0;
  const duration = info.duration,
    dt = duration / Math.max(1, info.samples - 1);
  const player = $("#propagation-player");
  let lastAddressUpdate = -Infinity;
  const stop = () => {
    stopReplay();
    clip = [];
    playback++;
    if (token === epoch) syncReplayAddress();
  };
  const display = (frame) => {
    state.time = frame.time;
    state.frame = frame;
    if ($("#scrub")) $("#scrub").value = state.time;
    if ($("#time")) $("#time").textContent = state.time.toFixed(1) + " ms";
    const now = performance.now();
    const playing = player ? !player.paused : Boolean(replayTimer);
    if (!playing || now - lastAddressUpdate >= 400) {
      syncReplayAddress();
      lastAddressUpdate = now;
    }
    afterDraw();
  };
  async function get(t, count = 1, step = 1) {
    const query = new URLSearchParams({ t, count, step });
    if (info.branch_segments) query.set("branches", "all");
    const result = await api(resultUrl(primaryId, "frames") + "?" + query);
    return result.times.map((time, i) => ({
      time,
      soma: result.soma[i],
      branch: result.branch?.[i],
      recentSpikes: new Set(result.recent_spikes[i]),
    }));
  }
  const frameWidth = info.ids.length + (info.branch_segments || 0);
  if (player && info.propagation_video) {
    connectVideoPlayback(player, info.propagation_video, frameWidth, dt, token, get, display);
    return;
  }
  async function seek(t) {
    const turn = ++request;
    const [frame] = await get(Math.max(0, Math.min(duration, t)));
    if (token === epoch && turn === request) display(frame);
  }
  state.setReplayTime = (time) => {
    stop();
    seek(time).catch((e) => toast(e.message));
  };
  $("#scrub").oninput = (e) => {
    stop();
    const t = Number(e.target.value);
    $("#time").textContent = t.toFixed(1) + " ms";
    frameTimer = setTimeout(
      () => seek(t).catch((error) => toast(error.message)),
      55,
    );
  };
  $("#back").onclick = () => state.setReplayTime(state.time - dt * 1.01);
  $("#forward").onclick = () => state.setReplayTime(state.time + dt * 0.99);
  $("#play").onclick = handle(async () => {
    if (replayTimer) {
      stop();
      return;
    }
    clearTimeout(frameTimer);
    request++;
    if (state.time >= duration - 0.001) await seek(0);
    if (token !== epoch) return;
    setReplayPlaying($("#play"), true);
    const session = ++playback;
    let fetching = false;
    const speed = Number($("#speed").value),
      samplesPerFrame = Math.max(2, duration / 400 / dt),
      step = Math.max(1, Math.round(samplesPerFrame * speed));
    replayTimer = setInterval(async () => {
      if (token !== epoch || state.time >= duration - 0.0001) {
        stop();
        return;
      }
      if (!clip.length && !fetching) {
        fetching = true;
        try {
          const frames = await get(state.time + step * dt * 0.995, clamp(Math.floor(75000 / frameWidth), 1, 32), step);
          if (token === epoch && session === playback) clip = frames;
        } catch (error) {
          if (token !== epoch || session !== playback) return;
          stop();
          toast(error.message);
        } finally {
          fetching = false;
        }
      }
      if (clip.length && token === epoch && session === playback)
        display(clip.shift());
    }, 44);
  });
  seek(state.time).catch((error) => toast(error.message));
}
function selectResult(id, label, choices, active) {
  return `<label class="row"><span class="muted">${label}</span><select aria-label="${label}" id="${id}">${options(
    choices.map((r) => [r.id, r.title]),
    active,
  )}</select></label>`;
}
function recordedSettings(run, info, summary) {
  const spec = run?.experiment ?? {};
  const stimulus = summary?.stimulus ?? info.stimulus ?? {};
  const synapse = summary?.synapse_parameters ?? {};
  const recordedModel = summary?.studio_model ?? {};
  const target = stimulus.cells ?? (stimulus.cell_id ? [stimulus.cell_id] : spec.stimulate);
  const number = (value, unit = "") =>
    Number.isFinite(value) ? `${value}${unit ? " " + unit : ""}` : "";
  const count = (value) => Number.isFinite(value) ? fmt(value) : "";
  const list = (values) => values?.length ? values.join(", ") : "";
  const duration = summary?.duration_ms ?? info.duration ?? spec.duration;
  const vector = stimulus.field_v_m ?? spec.field_v_m;
  const onset = stimulus.onset_ms ?? stimulus.delay_ms ?? spec.onset;
  const pulse = stimulus.duration_ms ?? spec.pulse;
  const fieldStart = stimulus.field_onset_ms ?? spec.field_onset;
  const fieldWidth = stimulus.field_duration_ms ?? spec.field_pulse;
  const baseline = spec.baseline || (!vector && target?.length === 0);
  const methods = [];
  if (!baseline && (vector ? fieldStart != null || fieldWidth != null : target?.length || onset != null)) {
    methods.push({
      name: "Current injection", label: "Clamp", color: "amber", start: onset, width: pulse,
      rows: [["Current", number(stimulus.amplitude_na ?? spec.amplitude, "nA")], ["Target IDs", list(target)]],
    });
  }
  if (!baseline && vector) {
    const magnitude = Math.hypot(...vector);
    methods.push({
      name: "Extracellular field", label: "Field", color: "cyan",
      start: fieldStart ?? onset, width: fieldWidth ?? pulse,
      rows: [["Strength", magnitude ? number(Number(magnitude.toPrecision(5)), "V/m") : zeroFieldLabel],
        ["XYZ (V/m)", list(vector)], ["Targets", "All simulated cells"]],
    });
  }
  const modelSettings = summary?.point_model_parameters ?? recordedModel.overrides ?? run?.model_overrides ?? {};
  const conductance = synapse.weight_us ?? (Number.isFinite(summary?.conductance_us)
    ? Number((summary.conductance_us * (summary.weight_factor ?? 1)).toPrecision(12))
    : spec.weight);
  return { spec, synapse, recordedModel, number, count, list, duration, methods, baseline, modelSettings, conductance };
}
function replaySetup(run, info, summary, datasetName) {
  const { spec, synapse, recordedModel, number, count, list, duration, methods, baseline, modelSettings, conductance } =
    recordedSettings(run, info, summary);
  const facts = rows => rows
    .filter(([, value]) => value !== "" && value != null)
    .map(([label, value]) => `<dt>${esc(label)}</dt><dd>${esc(value)}</dd>`)
    .join("");
  const section = (title, rows) => {
    const body = facts(rows);
    return body ? `<section><h3>${esc(title)}</h3><dl class="runtime-facts">${body}</dl></section>` : "";
  };
  const timeline = methods.map(({label, color, start, width}) => {
    if (!(duration > 0 && Number.isFinite(start) && Number.isFinite(width))) return "";
    const end = Number((start + width).toFixed(8));
    const percent = t => Math.min(100, Math.max(0, t / duration * 100));
    const range = start === 0 && end === duration ? "Full simulation" : `${start}–${end} ms`;
    return `<div class="stim-band" style="--band:var(--${color})"><strong>${label}</strong>
      <div class="stim-track"><span class="stim-range" style="left:${percent(start)}%;width:${percent(end)-percent(start)}%"></span></div>
      <small>${range}</small></div>`;
  }).join("");
  const cards = methods.map(({name, color, start, width, rows}) =>
    `<div class="setup-method"><h4 style="color:var(--${color})">${name}</h4>
      <dl class="runtime-facts">${facts([["Onset", number(start, "ms")], ["Duration", number(width, "ms")], ...rows])}</dl></div>`
  ).join("");
  const stimulation = `<section><h3>Stimulation</h3>${timeline}
    <div class="setup-methods">${cards || (baseline ? "Baseline · No stimulation" : "Stimulation settings unavailable")}</div></section>`;
  const overrides = Object.entries(modelSettings).map(([key, value]) => [
    key.replaceAll("_", " "), typeof value === "boolean" ? (value ? "On" : "Off") : value,
  ]);
  const threads = summary?.threads ?? spec.threads;
  const runtime = run?.runtime_versions;
  return section("Simulation", [
    ["Duration", number(duration, "ms")],
    ["Dataset", run?.dataset_name ?? datasetName],
    ["Model", recordedModel.name ?? run?.model_name ?? summary?.biophysics_profile ??
      (summary?.modeldb_id ? `ModelDB ${summary.modeldb_id}` : "")],
    ["Temperature", number(summary?.temperature_c ?? summary?.point_model_parameters?.temperature_c ?? spec.simulation_temperature_c, "°C")],
    ["Initial voltage", number(summary?.v_init_mv ?? summary?.point_model_parameters?.initial_voltage_mv, "mV")],
  ]) + stimulation + section("Synapses", [
    ["Synaptic conductance", number(conductance, "µS")],
    ["Synaptic delay", number(synapse.delay_ms ?? summary?.synaptic_delay_ms, "ms")],
    ["Synaptic rise time", number(synapse.rise_ms ?? summary?.synaptic_tau1_ms, "ms")],
    ["Synaptic decay time", number(synapse.decay_ms ?? summary?.synaptic_tau2_ms, "ms")],
  ]) + section("Network and integration", [
    ["Simulated cells", count(summary?.neurons ?? spec.simulate?.length)],
    ["Recorded cells", count(info.ids.length)],
    ["Synaptic contacts", count(summary?.anatomical_contact_count ?? summary?.simulated_contacts ?? run?.topology?.retained)],
    ["Compartment grid", spec.compartment_grid === "full_d_lambda" ? "Full d_lambda (100 Hz)" : null],
    ["Target compartments per cell", count(summary?.compartment_counts?.target_per_cell ?? spec.compartments_per_cell)],
    ["Actual compartments", count(summary?.compartment_counts?.total ?? summary?.segments ?? run?.compartment_counts?.total)],
    ["Discretization", summary?.discretization],
    ["Integration step", number(summary?.dt_ms ?? run?.dt_ms, "ms")],
  ]) + section("Recording", [
    ["Recording interval", number(summary?.record_interval_ms ?? summary?.record_dt_ms ?? run?.record_interval_ms, "ms")],
    ["Recording samples", count(info.samples)],
    ["Recorded cell skeleton IDs", list(info.branches)],
    ["Propagation video", info.propagation_video ? `${fmt(info.propagation_video.frames)} frames` : ""],
  ]) + section("Execution", [
    ["Solver", summary?.solver],
    ["NEURON version", runtime?.neuron ?? summary?.neuron_version ?? summary?.solver_version],
    ["Total CPUs", count(spec.layout?.total_cpus ?? summary?.execution?.total_cpus ?? threads)],
    ["MPI ranks", count(summary?.mpi_ranks ?? spec.layout?.ranks)],
    ["Threads per rank", count(spec.layout?.threads_per_rank ?? threads)],
    ["Slurm job", run?.job_id],
    ["Wall time", wallTime(run).replace(/^Wall time /, "")],
    ["Sweep variant", run?.sweep ? `${run.sweep.variant} of ${run.sweep.total}` : ""],
  ]) + section("Dataset and model versions", [
    ["Dataset revision", run?.dataset_revision ?? number(summary?.connectivity_materialization)],
    ["Model revision", recordedModel.revision ?? run?.model_revision],
    ["Pinned source", run?.source_revision],
    ["Model runtime", recordedModel.runtime ?? run?.model_runtime],
  ]) + section(summary?.point_model_parameters ? "Model parameters" : "Model overrides", overrides);
}

function showReplayLoading() {
  page.innerHTML = `<div class="replay-loading" role="status" aria-atomic="true">
    <strong>Loading replay…</strong>
    <span id="replay-loading-stage">Loading dataset</span>
  </div>`;
}

async function replay(token) {
  const stage = $("#replay-loading-stage");
  if (stage) stage.textContent = "Finding recordings";
  await listRuns(state.replayId);
  if (token !== epoch) return;
  const choices = runsFor();
  if (!choices.length) {
    state.replayId = null;
    state.time = 0;
    syncReplayAddress();
    page.innerHTML =
      header("Replay", data().name) +
      panel(
        "Recordings",
        '<div class="empty">Complete an experiment to start a replay.</div>',
      );
    return;
  }
  if (!choices.some((c) => c.id === state.replayId)) {
    state.time = 0;
    state.replayId =
      choices.find((run) => run.id === state.dataset + "-downloaded")?.id ||
      choices[0].id;
  }
  const id = state.replayId;
  if (stage) stage.textContent = "Loading recording overview";
  const info = await api(resultUrl(id, "overview"));
  if (token !== epoch) return;
  if (!info.ids.includes(selected()) && state.replaySeen !== id) {
    state.selected[state.dataset] = info.ids[0];
  }
  state.replaySeen = id;
  const root = selected();
  if (stage) stage.textContent = "Preparing the soma map and voltage trace";
  const [detail, trace, probePoints] = await Promise.all([
    api(cellUrl(root)),
    api(resultUrl(id, "trace") + "?cell=" + root + "&full=1"),
    info.branch_segments && replayProbes?.id !== id
      ? api(resultUrl(id, "geometry") + "?branches=all") : null,
  ]);
  if (token !== epoch) return;
  if (probePoints) replayProbes = {id, points: probePoints, roots: info.branches};
  if (!info.branch_segments) replayProbes = null;
  state.detail = detail;
  state.frame = null;
  state.voltageIndex = Object.fromEntries(
    info.ids.map((value, i) => [value, i]),
  );
  state.time = Math.min(state.time, info.duration);
  const run = state.runList.find((entry) => entry.id === id);
  const elapsed = wallTime(run);
  const video = info.propagation_video;
  const stimulus = stimulusWindow(info, run?.experiment);
  const stimulusDescription = stimulus ? 'aria-describedby="stimulus-window-caption"' : "";
  const link = (file, label) =>
    `<a class="btn small" href="${resultUrl(id, file)}" download>${label}</a>`;
  page.innerHTML =
    header(
      "Replay",
      [
        data().name,
        `${fmt(info.ids.length)} recorded cells`,
        `${info.duration} ms simulated`,
        compartmentUsage(run),
        elapsed,
      ]
        .filter(Boolean)
        .join(" · "),
      `<div class="map-page-actions replay-run-actions">
        <label for="replay-run" class="muted">Recorded run</label>
        <div class="replay-run-controls">
          <select id="replay-run">${options(choices.map((run) => [run.id, run.title]), id)}</select>
          ${button("Run setup", 'type="button" id="open-replay-setup" aria-haspopup="dialog"', "replay-run-setup-button")}
        </div>
      </div>`,
    ) +
    viz(
      true,
      `<div class="replay-signals">
    ${panel(
      "Spike raster",
      `<canvas id="raster" class="chart raster" aria-label="Recorded spike raster" ${stimulusDescription} title="Scroll to zoom · Drag to pan · Click a spike to inspect"></canvas>`,
      `<div class="chart-zoom row" role="group" aria-label="Shared chart time zoom">
        <output id="chart-scale" class="mono muted" aria-label="Visible time range and zoom"></output>
        ${button("−", 'id="chart-zoom-out" aria-label="Zoom out"', "small")}
        ${button("+", 'id="chart-zoom-in" aria-label="Zoom in"', "small")}
        ${button("Reset zoom", 'id="chart-zoom-reset"', "small")}
      </div>`,
    )}
    ${panel(
      `Soma voltage <span class="trace-root mono muted">${esc(root)}</span>`,
      `<canvas id="trace" class="chart" aria-label="Recorded soma voltage for ${esc(root)}" ${stimulusDescription} title="Scroll to zoom · Drag to pan"></canvas>`,
    )}
    </div>`,
      `${panel(
        "Recording",
        `<div class="panel-body">
      <div class="kicker">Selected cell</div><div class="mono meta-id">${root}</div>
      <div class="pillrow"><span class="pill ${trace.recorded ? "ok" : "warn"}">${trace.recorded ? "Soma recorded" : "Soma unavailable"}</span></div>
      <p class="notice">${trace.recorded ? `${fmt(trace.spikes.length)} recorded spikes · ${fmt(info.samples)} time samples` : "This cell has no voltage trace in the selected run."}</p>
      <div class="actions" style="margin-top:12px">${link("recordings.npz", "Soma NPZ")}
      ${info.soma_csv ? somaCsvLink(id) : ""}
      ${link("summary.json", "Summary JSON")}
      ${info.branches.length ? link("branch_recordings.npz", "Cell skeleton recording (NPZ)") : ""}
      ${video ? link("propagation.mp4", "Download MP4") : ""}
      ${state.runList.some((job) => job.id === id) ? link("manifest.json", "Experiment manifest") : ""}</div></div>`,
      )}${cellPanel()}`,
      playbackControls(info.duration, stimulus),
      video ? resultUrl(id, "propagation.mp4") : "",
    ) + `<dialog class="replay-setup-dialog" id="replay-setup" aria-labelledby="replay-setup-title">
      <header class="compute-dialog-header">
        <h2 id="replay-setup-title">Run setup</h2>
        <form method="dialog">${button("Close", 'autofocus', "small")}</form>
      </header>
      <div class="panel-body">
        <p class="replay-setup-run">${esc(nameFor(id))}</p>
        <div id="replay-setup-content"></div>
        <div class="actions">${link("summary.json", "Summary JSON")}${run ? link("manifest.json", "Experiment manifest") : ""}</div>
      </div>
    </dialog>`;
  const setup = $("#replay-setup");
  const content = $("#replay-setup-content");
  const datasetName = data().name;
  let summary;
  $("#open-replay-setup").onclick = async () => {
    setup.showModal();
    if (summary === undefined) {
      content.innerHTML = '<p class="notice" role="status">Loading recorded settings…</p>';
      try {
        summary = await api(resultUrl(id, "summary.json"));
      } catch {
        if (token === epoch)
          content.innerHTML = replaySetup(run, info, undefined, datasetName) + '<p class="notice">The recording summary could not be loaded.</p>';
        return;
      }
    }
    if (token === epoch) content.innerHTML = replaySetup(run, info, summary, datasetName);
  };
  $("#replay-run").onchange = (e) => {
    state.replayId = e.target.value;
    state.time = 0;
    syncReplayAddress();
    render();
  };
  hookViz();
  connectCellPanel();
  hookSelects();
  if (info.stimulus?.field_v_m && stimulus) {
    viewCanvas.field = { vector: info.stimulus.field_v_m, window: stimulus.field ?? stimulus };
    drawMorph();
  }
  const redrawCharts = connectTimeZoom(id, info, (range) => {
    paintRaster(info, state.time, range, stimulus);
    paintTrace($("#trace"), [trace], info.duration, state.time, range, stimulus);
  });
  connectPlayback(id, info, token, () => {
    drawMorph();
    redrawCharts();
  });
}
function voltageComparison(two) {
  return panel(
    "Soma voltage",
    `<div id="waves">
    <div class="wave-tools">
      <select id="wave-display" aria-label="Heatmap display" hidden>
        <option value="voltage">Voltage · A and B</option>
        <option value="signed">Difference · B − A</option>
        <option value="absolute">Absolute difference · |B − A|</option>
      </select>
      <select id="wave-limit" aria-label="Difference color limit" hidden>
        <option value="1">Scale · 1 mV</option>
        <option value="10" selected>Scale · 10 mV</option>
        <option value="100">Scale · 100 mV</option>
      </select>
      <select id="wave-filter" aria-label="Filter recorded cells"></select>
      <select id="wave-sort" aria-label="Sort somas">
        <option value="type">Cell type</option><option value="first">First spike · A</option>
        <option value="count">Spike count · A</option>${two ? '<option value="change">Spike count change</option>' : ""}
        <option value="id">Soma ID</option></select>
      <span id="wave-count" class="muted"></span>
      <div class="row"><button class="btn small" id="wave-reset" disabled>Reset zoom</button>
      <button class="btn small" id="wave-expand">Expand</button></div>
    </div>
    <div id="wave-scale" class="row"></div>
    <div class="wave-stage">
      <div id="wave-plots"></div>
      <span id="wave-loading" role="status">Loading…</span>
    </div>
    <div class="transport"><input id="shared-time" type="range" aria-label="Shared time cursor" min="0" step="any"><span id="compare-time" class="mono time"></span></div>
    <output id="wave-readout" class="mono"></output>
    <div class="wave-tools" id="wave-selection" hidden>
      <button class="btn small primary" id="wave-add" aria-haspopup="dialog">Select somas</button>
      <dialog id="wave-picker" class="replay-setup-dialog" aria-labelledby="wave-picker-title">
        <header class="compute-dialog-header">
          <h2 id="wave-picker-title">Select somas for overlay</h2>
          <button class="btn small" id="wave-close">Close</button>
        </header>
        <div class="wave-tools">
          <input type="search" id="wave-search" placeholder="Search soma ID" aria-label="Search soma ID" autofocus>
          <select id="wave-type" aria-label="Cell type"></select>
          <select id="wave-polarity" aria-label="Polarity">
            <option value="">All polarities</option><option value="E">Excitatory</option><option value="I">Inhibitory</option>
          </select>
          <label class="row"><input type="checkbox" id="wave-only">Selected only</label>
        </div>
        <div class="wave-results">
          <table aria-label="Recorded somas"><thead><tr><th scope="col">Pick</th>
            ${[["id","Soma ID"],["type","Type"],["ei","Polarity"],["incoming","Incoming"],["outgoing","Outgoing"]]
              .map(([key,label])=>`<th scope="col"><button class="cell-sort" data-wave-sort="${key}">${label}<span aria-hidden="true">↕</span></button></th>`).join("")}
          </tr></thead><tbody></tbody></table>
        </div>
        <footer class="wave-tools">
          <span id="wave-total" aria-live="polite"></span>
          <button class="btn small" id="wave-clear">Clear selection</button>
          <button class="btn primary" id="wave-apply">Apply selection</button>
        </footer>
      </dialog>
      <div id="wave-chips" class="row"></div>
    </div>
    <div id="wave-status" role="status"></div>
  </div>`,
    `<div class="replay-view-switch" role="group" aria-label="Voltage view">${["Heatmap", "Overlay", "Population"].map((mode) => button(mode, `data-wave="${mode}"`, "small")).join("")}</div>`,
  );
}
async function sampleSomas(run, info, start, end, signal) {
  // Request only visible time points, in bounded batches, without branch voltages.
  const dt = info.duration / Math.max(1, info.samples - 1);
  const first = Math.max(0, Math.floor(start / dt));
  const last = Math.min(info.samples - 1, Math.ceil(end / dt));
  const budget = clamp(Math.floor(1500000 / info.ids.length), 64, 1000);
  const step = Math.max(1, Math.ceil((last - first) / budget));
  const batch = clamp(Math.floor(90000 / info.ids.length), 1, 100);
  const times = [],
    rows = [];
  for (let i = first; i <= last; ) {
    const count =
      step > 500 ? 1 : Math.min(batch, Math.floor((last - i) / step) + 1);
    const params = new URLSearchParams({
      t: Math.max(0, (i - 0.25) * dt),
      step,
      count,
    });
    const response = await fetch(resultUrl(run, "frames") + "?" + params, {
      signal,
    });
    if (!response.ok) throw Error("Could not load soma samples.");
    const frames = await response.json();
    times.push(...frames.times);
    rows.push(...frames.soma);
    if (i + (count - 1) * step === last) break;
    i = Math.min(last, i + count * step);
  }
  return { times, rows, step, dt };
}
function connectWavePicker(paired, types, cell, limit, getPins, apply) {
  const dialog = $("#wave-picker"),
    body = dialog.querySelector("tbody");
  const scroller = dialog.querySelector(".wave-results");
  const search = $("#wave-search"),
    type = $("#wave-type"),
    polarity = $("#wave-polarity"),
    only = $("#wave-only");
  const headings = dialog.querySelectorAll("[data-wave-sort]");
  let draft,
    matches,
    sort = "incoming",
    desc = true;
  type.innerHTML = options(
    [["", "All cell types"], ...types.map((t) => [t, t])],
    "",
  );
  function append() {
    const start = body.rows.length;
    body.insertAdjacentHTML(
      "beforeend",
      matches
        .slice(start, start + 80)
        .map((id) => {
          const c = cell(id);
          const count = (key) => (Number.isFinite(c[key]) ? fmt(c[key]) : "—");
          return `<tr><td><input type="checkbox" value="${esc(id)}" aria-label="Select soma ${esc(id)}" ${draft.has(id) ? "checked" : ""} ${draft.size >= limit && !draft.has(id) ? "disabled" : ""}></td>
        <td class="mono">${esc(id)}</td><td>${esc(c.type || "Unknown")}</td>
        <td>${stimulusPolarity(c)}</td><td>${count("incoming")}</td><td>${count("outgoing")}</td></tr>`;
        })
        .join(""),
    );
  }
  function update() {
    $("#wave-total").textContent =
      `${fmt(matches.length)} matching · ${draft.size} of ${limit} selected`;
    $("#wave-clear").disabled = !draft.size;
    $("#wave-apply").disabled = !draft.size;
    for (const input of body.querySelectorAll("input"))
      input.disabled = !input.checked && draft.size >= limit;
  }
  function list() {
    const term = search.value.trim();
    matches = paired.filter((id) => {
      const c = cell(id);
      return (
        (!only.checked || draft.has(id)) &&
        id.includes(term) &&
        (!type.value || type.value === c.type) &&
        (!polarity.value || polarity.value === c.ei)
      );
    });
    matches.sort((x, y) => {
      const a = cell(x),
        b = cell(y);
      const order =
        sort === "incoming" || sort === "outgoing"
          ? (a[sort] ?? -1) - (b[sort] ?? -1)
          : sort === "id"
            ? x.localeCompare(y)
            : stimulusCollator.compare(a[sort] ?? "", b[sort] ?? "");
      return (desc ? -order : order) || x.localeCompare(y);
    });
    for (const btn of headings) {
      const active = btn.dataset.waveSort === sort;
      if (active)
        btn
          .closest("th")
          .setAttribute("aria-sort", desc ? "descending" : "ascending");
      else btn.closest("th").removeAttribute("aria-sort");
      btn.querySelector("span").textContent = active ? (desc ? "↓" : "↑") : "↕";
    }
    scroller.scrollTop = 0;
    body.innerHTML = matches.length
      ? ""
      : '<tr><td colspan="6" class="muted">No matching somas.</td></tr>';
    append();
    update();
  }
  for (const btn of headings)
    btn.onclick = () => {
      const key = btn.dataset.waveSort;
      desc = key === sort ? !desc : key === "incoming" || key === "outgoing";
      sort = key;
      list();
    };
  scroller.onscroll = () => {
    if (
      body.rows.length < matches.length &&
      scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 100
    )
      append();
  };
  body.onclick = (e) => {
    if (!e.target.matches("input"))
      e.target.closest("tr")?.querySelector("input")?.click();
  };
  body.onchange = (e) => {
    const input = e.target;
    if (input.checked) draft.add(input.value);
    else draft.delete(input.value);
    if (only.checked) list();
    else update();
  };
  search.oninput = type.onchange = polarity.onchange = only.onchange = list;
  $("#wave-add").onclick = () => {
    draft = new Set(getPins());
    search.value = type.value = polarity.value = "";
    only.checked = false;
    list();
    dialog.showModal();
  };
  $("#wave-clear").onclick = () => {
    draft.clear();
    only.checked = false;
    list();
  };
  $("#wave-close").onclick = () => dialog.close();
  $("#wave-apply").onclick = () => {
    dialog.close();
    apply([...draft]);
  };
}

function differenceSamples(batch, ids, indices) {
  // Align by soma ID and by physical time, never by array position.
  const [a, b] = batch;
  const first = Math.max(a.times[0], b.times[0]);
  const last = Math.min(a.times.at(-1), b.times.at(-1));
  if (last < first) throw Error("No overlapping voltage samples.");
  const interval = Math.max(a.step * a.dt, b.step * b.dt);
  const count = Math.max(1, Math.round((last - first) / interval));
  const dt = (last - first) / count || interval;
  const times = Array.from(
    { length: first === last ? 1 : count + 1 },
    (_, i) => (i === count ? last : first + i * dt),
  );
  const order = indices.map((index) => ids.map((id) => index.get(id)));
  let interpolated = false;
  const aligned = batch.map((s) => {
    let j = 0;
    return times.map((t) => {
      while (j + 1 < s.times.length && s.times[j + 1] <= t) j++;
      const next = Math.min(j + 1, s.times.length - 1);
      const weight =
        next === j ? 0 : (t - s.times[j]) / (s.times[next] - s.times[j]);
      if (weight > 1e-6 && weight < 1 - 1e-6) interpolated = true;
      return { left: s.rows[j], right: s.rows[next], weight };
    });
  });
  function value(run, x, y) {
    const { left, right, weight } = aligned[run][x];
    const index = order[run][y];
    return left[index] + weight * (right[index] - left[index]);
  }
  const rows = times.map((_, x) => {
    const row = new Float32Array(ids.length);
    for (let y = 0; y < ids.length; y++)
      row[y] = value(1, x, y) - value(0, x, y);
    return row;
  });
  return { times, rows, dt, step: 1, value, interpolated };
}

function connectWaves(runs, paired, duration, token) {
  const box = $("#waves"),
    plots = $("#wave-plots"),
    slider = $("#shared-time");
  const status = $("#wave-status"),
    readout = $("#wave-readout");
  const colors = [
    "#65e6c4",
    "#c3a4ff",
    "#ffc479",
    "#72c8ff",
    "#ff97b7",
    "#d5eb77",
    "#ff9464",
    "#acbddd",
  ];
  const two = runs.length === 2;
  const [a, b] = runs.map((r) => r.info);
  const indices = runs.map((r) => new Map(r.info.ids.map((id, i) => [id, i])));
  const cell = (id) => data().index[id] || {};
  const types = [
    ...new Set(paired.map((id) => cell(id).type).filter(Boolean)),
  ].sort();
  $("#wave-filter").innerHTML = options(
    [
      ["", "All somas"],
      ["E", "Excitatory"],
      ["I", "Inhibitory"],
      ...types.map((t) => ["type:" + t, t]),
    ],
    "",
  );
  let ids,
    mode = "Heatmap",
    start = 0,
    end = duration,
    samples,
    overview,
    pending,
    timer,
    version = 0;
  let pins = [];
  const traces = new Map();
  slider.max = duration;
  const dispose = () => {
    clearTimeout(timer);
    pending?.abort();
    observer.disconnect();
  };
  box.addEventListener("studio-dispose", dispose);
  const observer = new ResizeObserver(() => draw());
  observer.observe(plots);
  const position = (t, w) =>
    plotLeft + ((t - start) / (end - start)) * plotWidth(w);
  const nearest = (times, t) => {
    let lo = 0,
      hi = times.length - 1;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (times[mid] < t) lo = mid + 1;
      else hi = mid;
    }
    return lo && t - times[lo - 1] < times[lo] - t ? lo - 1 : lo;
  };
  function filter() {
    backdrop = [];
    baseDifference = null;
    const kind = $("#wave-filter").value,
      sort = $("#wave-sort").value;
    ids = paired.filter(
      (id) =>
        !kind ||
        (kind.startsWith("type:")
          ? cell(id).type === kind.slice(5)
          : cell(id).ei === kind),
    );
    const score = (id) =>
      sort === "first"
        ? (a.first[id] ?? Infinity)
        : sort === "count"
          ? -a.counts[id]
          : sort === "change"
            ? -Math.abs(b.counts[id] - a.counts[id])
            : 0;
    ids.sort(
      (x, y) =>
        (sort === "type"
          ? (cell(x).type || "").localeCompare(cell(y).type || "")
          : score(x) - score(y)) || x.localeCompare(y),
    );
    $("#wave-count").textContent =
      fmt(ids.length) + (two ? " matched" : " recorded") + " somas";
    refresh();
  }
  function pin(id) {
    if (!pins.includes(id)) {
      if (pins.length === colors.length)
        return toast("Remove a soma before adding another (8 maximum).");
      pins.push(id);
    }
    mode = "Overlay";
    refresh();
  }
  function chips() {
    $("#wave-chips").innerHTML = pins
      .map(
        (id, i) =>
          `<button class="btn small mono" style="color:${colors[i]}" data-pin="${esc(id)}" title="Remove from overlay">${esc(id)} ×</button>`,
      )
      .join("");
    for (const el of box.querySelectorAll("[data-pin]"))
      el.onclick = () => {
        pins = pins.filter((id) => id !== el.dataset.pin);
        refresh();
      };
  }
  function sync() {
    slider.value = state.time;
    $("#compare-time").textContent = fmt(state.time) + " ms";
    for (const canvas of plots.querySelectorAll("canvas")) {
      const bar = canvas.nextElementSibling;
      bar.hidden = state.time < start || state.time > end;
      bar.style.left = position(state.time, canvas.clientWidth) + "px";
    }
  }
  function reading(color, text) {
    const span = document.createElement("span");
    span.style.color = color;
    span.textContent = text;
    return span;
  }
  function graph(title, painter, detail, existing) {
    // Keep pointer capture and the current image during background refinement.
    if (existing) {
      existing.paint = painter;
      existing.detail = detail;
      return;
    }
    const node = document.createElement("div");
    node.innerHTML = `<div class="wave-title">${esc(title)}</div><div class="wave-plot"><canvas class="chart" aria-label="${esc(title)}"></canvas><i></i></div>`;
    plots.append(node);
    const canvas = node.querySelector("canvas");
    canvas.paint = painter;
    canvas.detail = detail;
    const fraction = (e) =>
      clamp(
        (e.clientX - canvas.getBoundingClientRect().left - plotLeft) /
          plotWidth(canvas.clientWidth),
        0,
        1,
      );
    const row = (e) =>
      clamp(
        Math.floor(
          ((e.clientY - canvas.getBoundingClientRect().top - 14) /
            (canvas.clientHeight - 36)) *
            ids.length,
        ),
        0,
        ids.length - 1,
      );
    let drag;
    canvas.onpointerdown = (e) => {
      if (e.button !== 0) return;
      canvas.setPointerCapture(e.pointerId);
      drag = { x: e.clientX, start, end };
    };
    canvas.onpointermove = (e) => {
      if (drag && Math.abs(e.clientX - drag.x) > 3) {
        drag.moved = true;
        const span = drag.end - drag.start;
        setRange(
          drag.start -
            ((e.clientX - drag.x) * span) / plotWidth(canvas.clientWidth),
          span,
        );
      } else if (!drag)
        readout.replaceChildren(
          ...canvas.detail(start + fraction(e) * (end - start), row(e)),
        );
    };
    canvas.onpointerup = (e) => {
      if (drag && !drag.moved) {
        state.time = start + fraction(e) * (end - start);
        sync();
        if (mode === "Heatmap") pin(ids[row(e)]);
      }
      drag = null;
    };
    canvas.onpointercancel = () => (drag = null);
    canvas.onwheel = (e) => {
      e.preventDefault();
      const span = clamp(
        (end - start) * Math.exp(clamp(e.deltaY, -300, 300) * 0.003),
        Math.min(duration, (10 * a.duration) / Math.max(1, a.samples - 1)),
        duration,
      );
      setRange(start + fraction(e) * (end - start - span), span);
    };
  }
  function draw() {
    for (const canvas of plots.querySelectorAll("canvas")) {
      const surface = canvasSize(canvas);
      if (surface) canvas.paint(surface);
    }
    sync();
  }
  function setRange(left, span) {
    start = clamp(left, 0, duration - span);
    end = start + span;
    $("#wave-reset").disabled = span >= duration;
    draw();
    if (mode !== "Overlay") {
      pending?.abort();
      clearTimeout(timer);
      if (!coversRange(samples))
        timer = setTimeout(() => refresh(true), 220);
    }
  }
  function stimulusBands(surface, only) {
    const x = drawTimeAxis(surface, { start, end }, 12, null);
    runs.forEach(({ info }, i) => {
      if (only != null && only !== i) return;
      const stim = stimulusWindow(info);
      for (const band of [stim, stim?.field]) {
        if (!band) continue;
        const l = x(clamp(band.start, start, end)),
          r = x(clamp(band.end, start, end));
        surface.ctx.fillStyle =
          band === stim?.field || band.label === "Field"
            ? "#72cffc"
            : "#f7c477";
        surface.ctx.fillRect(
          l,
          1 + i * 6 + (band === stim?.field ? 3 : 0),
          r - l,
          2,
        );
      }
    });
    return x;
  }

  function coversRange(batch) {
    return batch && (batch.key === start + ":" + end ||
      batch.every(s => s.step === 1 && s.times[0] <= start && s.times.at(-1) >= end - 1e-7));
  }

  const display = $("#wave-display"), limit = $("#wave-limit");
  const negative = "#71ceff", neutral = "#142133", positive = "#ffc36c";
  function heatTile(sample, k) {
    const difference = Boolean(sample.value);
    const absolute = display.value === "absolute";
    const { rows, times } = sample;
    const tile = document.createElement("canvas");
    tile.width = times.length;
    tile.height = Math.min(ids.length, 2048);
    const ctx = tile.getContext("2d");
    const palette = document.createElement("canvas");
    palette.width = difference ? 513 : 116;
    const pc = palette.getContext("2d");
    if (difference) {
      const gradient = pc.createLinearGradient(0, 0, 513, 0);
      gradient.addColorStop(0, negative);
      gradient.addColorStop(.5, neutral);
      gradient.addColorStop(1, positive);
      pc.fillStyle = gradient;
      pc.fillRect(0, 0, 513, 1);
    } else for (let i = 0; i <= 115; i++) {
      pc.fillStyle = voltageColor(i - 85);
      pc.fillRect(i, 0, 1, 1);
    }
    const lut = new Uint32Array(pc.getImageData(0, 0, palette.width, 1).data.buffer);
    const pixels = ctx.createImageData(tile.width, tile.height);
    const packed = new Uint32Array(pixels.data.buffer);
    const order = ids.map((id,i) => difference ? i : indices[k].get(id));
    const scale = 256 / Number(limit.value);
    // Preserve peaks when multiple somas share one display row.
    for (let y = 0; y < tile.height; y++) {
      const from = Math.floor((y * ids.length) / tile.height),
        to = Math.floor(((y + 1) * ids.length) / tile.height);
      for (let x = 0; x < rows.length; x++) {
        let peak = rows[x][order[from]];
        for (let j = from + 1; j < to; j++) {
          const v = rows[x][order[j]];
          if (difference ? Math.abs(v) > Math.abs(peak) : v > peak) peak = v;
        }
        const index = difference
          ? clamp(256 + Math.round((absolute ? Math.abs(peak) : peak) * scale), 0, 512)
          : clamp(Math.round(peak + 85), 0, 115);
        packed[y * tile.width + x] = lut[index];
      }
    }
    ctx.putImageData(pixels, 0, 0);
    return tile;
  }

  // Keep the full time span underneath detail tiles when panning out of bounds.
  let backdrop = [];
  let baseDifference;
  function heat(sample, k) {
    const difference = Boolean(sample.value);
    const absolute = display.value === "absolute";
    const base = difference ? baseDifference : overview?.[k];
    if (base && !backdrop[k]) backdrop[k] = heatTile(base, k);
    const tile = base === sample ? backdrop[k] : heatTile(sample, k);
    const stimulus = runs[k].info.stimulus;
    const field = stimulus?.field_v_m;
    const caption = difference
      ? (absolute ? "Absolute difference |B − A|" : "Voltage difference B − A") +
        (sample.interpolated ? " · linearly interpolated to shared times" : "")
      : [
      runs[k].label,
      runs[k].id.slice(0, 8),
      field && fieldLabel(field),
    ]
      .filter(Boolean)
      .join(" · ");
    graph(
      caption,
      (surface) => {
        const { ctx, w, h } = surface,
          x = stimulusBands(surface, difference ? undefined : k);
        ctx.save();
        ctx.beginPath();
        ctx.rect(plotLeft, 14, plotWidth(w), h - 36);
        ctx.clip();
        ctx.imageSmoothingEnabled = tile.height > h - 36;
        const paint = (image, { times, dt, step }) => {
          const half = dt * step / 2;
          const l = x(times[0] - half), r = x(times.at(-1) + half);
          ctx.drawImage(image, l, 14, r - l, h - 36);
        };
        if (base && base !== sample) paint(backdrop[k], base);
        paint(tile, sample);
        ctx.restore();
        const stride = Math.max(1, Math.ceil((ids.length * 18) / (h - 36)));
        for (let i = 0; i < ids.length; i += stride) {
          const byType = $("#wave-sort").value === "type";
          const label = (byType && cell(ids[i]).type) || String(i + 1);
          if (byType && i && label === cell(ids[i - stride]).type) continue;
          ctx.fillText(label, 5, 18 + ((i + 0.5) * (h - 36)) / ids.length, 36);
        }
      },
      (t, i) => {
        const label = [cell(ids[i]).type, ids[i]].filter(Boolean).join(" · ");
        if (difference) {
          const s = base && (t < sample.times[0] || t > sample.times.at(-1)) ? base : sample;
          const x = nearest(s.times, t);
          const a = s.value(0,x,i), b = s.value(1,x,i);
          const delta = absolute ? Math.abs(b-a) : b-a;
          return [
            label + " · " + fmt(s.times[x]) + " ms",
            reading(colors[0], "Run A " + fmt(a) + " mV"),
            reading(colors[1], "Run B " + fmt(b) + " mV"),
            reading(delta < 0 ? negative : positive, (absolute ? "|B − A| " : "B − A ") + fmt(delta) + " mV"),
          ];
        }
        return [label,
        ...samples.map((s, n) => {
          if (overview && (t < s.times[0] || t > s.times.at(-1))) s = overview[n];
          const j = nearest(s.times, t);
          const voltage = s.rows[j][indices[n].get(ids[i])];
          return reading(colors[n], `${runs[n].label} ${voltage} mV @ ${fmt(s.times[j])} ms`);
        }),
      ];
      },
      plots.querySelectorAll("canvas")[k],
    );
  }
  function lines(series) {
    graph(
      mode === "Population"
        ? "Mean membrane potential · shaded 10th–90th percentile"
        : "Membrane potential · mV",
      (surface) => {
        const { ctx, h, w } = surface,
          x = stimulusBands(surface);
        let min = Infinity,
          max = -Infinity;
        for (const s of series)
          for (let j = 0; j < s.t.length; j++) {
            if (s.t[j] < start || s.t[j] > end) continue;
            min = Math.min(min, s.lo?.[j] ?? s.v[j]);
            max = Math.max(max, s.hi?.[j] ?? s.v[j]);
          }
        if (!Number.isFinite(min)) return;
        const step = Math.max(
          0.1,
          10 ** Math.floor(Math.log10(Math.max(0.1, max - min) / 4)),
        );
        min = Math.floor(min / step) * step - step;
        max = Math.ceil(max / step) * step + step;
        const y = (v) => 14 + ((max - v) / (max - min)) * (h - 36);
        for (let i = 0; i <= 4; i++) {
          const v = min + ((max - min) * i) / 4;
          ctx.fillText(fmt(+v.toFixed(2)), 2, y(v) + 4, 39);
          ctx.fillStyle = "#a1b1c5";
          ctx.fillRect(plotLeft, y(v), plotWidth(w), 0.15);
        }
        ctx.save();
        ctx.beginPath();
        ctx.rect(plotLeft, 12, plotWidth(w), h - 34);
        ctx.clip();
        for (const s of series) {
          const first = Math.max(0, nearest(s.t, start) - 1),
            last = Math.min(s.t.length - 1, nearest(s.t, end) + 1);
          if (s.lo) {
            ctx.beginPath();
            for (let j = first; j <= last; j++)
              ctx.lineTo(x(s.t[j]), y(s.lo[j]));
            for (let j = last; j >= first; j--)
              ctx.lineTo(x(s.t[j]), y(s.hi[j]));
            ctx.fillStyle = s.color + "30";
            ctx.fill();
          }
          ctx.beginPath();
          ctx.strokeStyle = s.color;
          ctx.lineWidth = 1.6;
          ctx.setLineDash(s.dashed ? [6, 4] : []);
          for (let j = first; j <= last; j++) ctx.lineTo(x(s.t[j]), y(s.v[j]));
          ctx.stroke();
        }
        ctx.restore();
      },
      (t) => [
        fmt(t) + " ms",
        ...series.map((s) =>
          reading(s.color, `${s.label} ${fmt(s.v[nearest(s.t, t)])} mV`),
        ),
      ],
    );
  }
  function population(sample, k) {
    const order = ids.map((id) => indices[k].get(id));
    const lo = [],
      hi = [],
      v = [];
    for (const row of sample.rows) {
      const sorted = order.map((i) => row[i]).sort((a, b) => a - b);
      const quantile = (p) => {
        const j = (sorted.length - 1) * p;
        return (
          sorted[Math.floor(j)] +
          (j % 1) * (sorted[Math.ceil(j)] - sorted[Math.floor(j)])
        );
      };
      lo.push(quantile(0.1));
      hi.push(quantile(0.9));
      v.push(sorted.reduce((x, y) => x + y, 0) / order.length);
    }
    return {
      t: sample.times,
      v,
      lo,
      hi,
      label: runs[k].label,
      color: colors[k],
    };
  }
  async function refresh(refine = false) {
    clearTimeout(timer);
    const turn = ++version;
    pending?.abort();
    pending = new AbortController();
    const { signal } = pending;
    const overlay = mode === "Overlay",
      heatmap = mode === "Heatmap";
    for (const el of page.querySelectorAll("[data-wave]"))
      el.setAttribute("aria-pressed", el.dataset.wave === mode);
    if (!refine) plots.replaceChildren();
    const difference = two && heatmap && display.value !== "voltage";
    const signed = display.value === "signed";
    display.hidden = !two || !heatmap;
    limit.hidden = !difference;
    plots.classList.toggle("paired", two && heatmap && !difference);
    $("#wave-selection").hidden = !overlay;
    for (const id of ["#wave-filter", "#wave-sort", "#wave-count"]) $(id).hidden = overlay;
    if (overlay) chips();
    $("#wave-scale").innerHTML =
      (difference
        ? `<span class="row" title="Values beyond the scale use the endpoint colors">
          ${signed ? "B lower · −" + limit.value : "0"} <i class="delta-scale" style="background:linear-gradient(90deg,${signed ? negative + ',' : ''}${neutral},${positive})"></i>
          ${signed ? "+" : ""}${limit.value} mV${signed ? " · B higher" : ""}</span>` +
          (signed ? '<span class="muted">Center = 0 mV</span>' : "")
        : heatmap
        ? '<span class="voltage-range">−85 <i></i> +30 mV</span>'
        : two
          ? overlay
            ? "A solid · B dashed"
            : '<span style="color:#65e6c4">Run A</span><span style="color:#c3a4ff">Run B</span>'
          : "Run A") +
      '<span class="muted">Stimulus bars' +
      (two && (!heatmap || difference) ? " · A above B" : "") +
      '</span><span style="color:var(--amber)">Clamp</span><span style="color:var(--cyan)">Field</span>';
    readout.textContent = heatmap
      ? "Hover to inspect · Click a row to overlay its trace"
      : "Hover for voltages · Click to move the cursor";
    if (overlay ? !pins.length : !ids.length) {
      plots.ariaBusy = "false";
      readout.textContent = "";
      status.textContent = overlay
        ? "Use Select somas to compare traces."
        : "No matching cells. Change the filter or recording.";
      return;
    }
    plots.ariaBusy = "true";
    if (!refine) status.textContent = "";
    try {
      if (overlay) {
        const series = await Promise.all(
          pins.flatMap((id, i) =>
            runs.map(async ({ id: run, label }, k) => {
              const key = run + ":" + id;
              if (!traces.has(key)) {
                const response = await fetch(
                  resultUrl(run, "trace") +
                    "?full=1&cell=" +
                    encodeURIComponent(id),
                  { signal },
                );
                if (!response.ok) throw Error("Could not load trace.");
                const trace = await response.json();
                if (!trace.recorded) throw Error("Trace unavailable.");
                if (traces.size >= 16)
                  traces.delete(traces.keys().next().value);
                traces.set(key, trace);
              }
              return {
                ...traces.get(key),
                color: colors[i],
                dashed: k === 1,
                label: label + " …" + id.slice(-6),
              };
            }),
          ),
        );
        if (turn !== version || token !== epoch) return;
        lines(series);
        status.textContent =
          "Full traces · " + pins.length + " of 8 somas selected";
      } else {
        const key = start + ":" + end;
        if (coversRange(overview)) samples = overview;
        if (!coversRange(samples)) {
          const loaded = await Promise.all(
            runs.map((r) => sampleSomas(r.id, r.info, start, end, signal)),
          );
          if (signal.aborted || turn !== version || token !== epoch) return;
          samples = loaded;
          samples.key = key;
          if (start === 0 && end === duration) overview = samples;
        }
        if (difference) {
          if (overview && !baseDifference) baseDifference = differenceSamples(overview, ids, indices);
          heat(samples === overview ? baseDifference : differenceSamples(samples, ids, indices), 0);
        } else if (heatmap) samples.forEach(heat);
        else {
          const series = samples.map(population);
          plots.replaceChildren();
          lines(series);
        }
        status.textContent =
          samples
            .map(
              (s, i) =>
                runs[i].label +
                " · " +
                (s.step === 1
                  ? "all samples"
                  : "every " + s.step + " samples") +
                " (" +
                fmt(s.dt * s.step) +
                " ms)",
            )
            .join(" · ") +
          (heatmap && ids.length > 2048 ? " · Peak per group of rows" : "");
      }
      status.textContent += " · Scroll to zoom · Drag to pan";
      draw();
    } catch (error) {
      if (!signal.aborted && turn === version)
        status.textContent = error.message + " Change view to retry.";
    } finally {
      if (turn === version && token === epoch) plots.ariaBusy = "false";
    }
  }
  for (const el of page.querySelectorAll("[data-wave]"))
    el.onclick = () => {
      mode = el.dataset.wave;
      if (mode === "Overlay" && !pins.length)
        pins = (ids.length ? ids : paired).slice(0, 2);
      refresh();
    };
  connectWavePicker(paired, types, cell, colors.length, () => pins, (next) => {
    pins = next;
    refresh();
  });
  display.onchange = limit.onchange = () => {
    backdrop = [];
    refresh();
  };
  $("#wave-filter").onchange = $("#wave-sort").onchange = filter;
  $("#wave-reset").onclick = () => setRange(0, duration);
  $("#wave-expand").onclick = (e) => {
    const expanded = box.closest(".panel").classList.toggle("wave-expanded");
    e.target.textContent = expanded ? "Collapse" : "Expand";
  };
  slider.oninput = () => {
    state.time = +slider.value;
    sync();
    const canvas = plots.querySelector("canvas");
    if (canvas && mode !== "Heatmap") {
      if (mode === "Population" && (state.time < start || state.time > end))
        readout.textContent = "Cursor outside the visible time range.";
      else readout.replaceChildren(...canvas.detail(state.time));
    }
  };
  for (const el of page.querySelectorAll("[data-wave-id]"))
    el.onclick = () => {
      pin(el.dataset.waveId);
      box.scrollIntoView({ block: "center" });
    };
  filter();
}
function comparisonFacts({ id, info, settings: s }) {
  const run = state.runList.find((entry) => entry.id === id);
  const spec = run?.experiment ?? {};
  const { methods, baseline, conductance, modelSettings } = recordedSettings(
    run,
    info,
    s,
  );
  const clamp = methods.find((method) => method.label === "Clamp");
  const field = methods.find((method) => method.label === "Field");
  const stim = s.stimulus ?? info.stimulus ?? {};
  const targets =
    stim.cells ?? (stim.cell_id ? [stim.cell_id] : spec.stimulate);
  const vector = stim.field_v_m ?? spec.field_v_m;
  const synapse = s.synapse_parameters ?? {};
  const facts = new Map([
    [
      "Stimulation",
      baseline ? "Baseline" : methods.map((m) => m.name).join(" + ") || null,
    ],
    ["Clamp current (nA)", clamp && (stim.amplitude_na ?? spec.amplitude)],
    ["Clamp onset (ms)", clamp?.start],
    ["Clamp duration (ms)", clamp?.width],
    ["Clamp target IDs", clamp && targets?.slice().sort().join(", ")],
    ["Field XYZ (V/m)", field && vector.join(", ")],
    ["Field onset (ms)", field?.start],
    ["Field duration (ms)", field?.width],
    [
      "Model",
      s.studio_model?.name ??
        run?.model_name ??
        s.biophysics_profile ??
        spec.model,
    ],
    ["Model revision", s.studio_model?.revision ?? run?.model_revision],
    [
      "Dataset revision",
      run?.dataset_revision ?? s.connectivity_materialization,
    ],
    ["Simulation duration (ms)", s.duration_ms ?? info.duration],
    [
      "Temperature (°C)",
      s.temperature_c ??
        modelSettings.temperature_c ??
        spec.simulation_temperature_c,
    ],
    ["Initial voltage (mV)", s.v_init_mv ?? modelSettings.initial_voltage_mv],
    ["Timestep (ms)", s.dt_ms ?? run?.dt_ms],
    ["Contact weight (µS)", conductance],
    ["Synaptic delay (ms)", synapse.delay_ms ?? s.synaptic_delay_ms],
    ["Synaptic rise (ms)", synapse.rise_ms ?? s.synaptic_tau1_ms],
    ["Synaptic decay (ms)", synapse.decay_ms ?? s.synaptic_tau2_ms],
    [
      "Target compartments per cell",
      s.compartment_counts?.target_per_cell ?? spec.compartments_per_cell,
    ],
    ["Contacts", s.anatomical_contact_count ?? s.simulated_contacts],
    [
      "Simulated cells",
      s.neurons ?? s.simulated_cells ?? spec.simulate?.length,
    ],
    [
      "Recording interval (ms)",
      s.record_interval_ms ?? s.record_dt_ms ?? run?.record_interval_ms,
    ],
    [
      "Skeleton recordings",
      info.branches?.length ? [...info.branches].sort().join(", ") : "None",
    ],
    ["Propagation video", info.propagation_video ? "On" : "Off"],
    ["MPI ranks", s.mpi_ranks ?? spec.layout?.ranks],
    [
      "Threads per rank",
      spec.layout?.threads_per_rank ?? s.threads ?? spec.threads,
    ],
  ]);
  for (const [key, value] of Object.entries(modelSettings)) {
    if (key === "temperature_c" || key === "initial_voltage_mv") continue;
    facts.set(
      "Model · " + key.replaceAll("_", " "),
      typeof value === "object" ? JSON.stringify(value) : value,
    );
  }
  return facts;
}

function comparisonPanel(runs) {
  const facts = runs.map(comparisonFacts);
  const two = runs.length === 2;
  const labels = new Set(facts.flatMap((values) => [...values.keys()]));
  const rows = [...labels]
    .map((label) => {
      const values = facts.map((values) => values.get(label) ?? null);
      return { label, values, changed: two && values[0] !== values[1] };
    })
    .filter((row) => row.values.some((value) => value != null))
    .sort((a, b) => Number(b.changed) - Number(a.changed));
  const count = rows.filter((row) => row.changed).length;
  const controls = two
    ? `<div class="row"><span class="muted">${count ? `${count} ${count === 1 ? "difference" : "differences"}` : "All shown settings match"}</span>
    ${count ? '<label class="row"><input type="checkbox" id="compare-changes">Differences only</label>' : ""}</div>`
    : "";
  const cards = runs
    .map(
      ({ id, label, info }, i) => `<section class="compare-card">
    <div class="compare-card-title"><strong>${label}</strong>
      <a class="btn small" href="${resultUrl(id, "summary.json")}" download>Run settings</a></div>
    <div class="compare-name">${esc(nameFor(id))}</div>
    <div class="stats">
      <div><strong>${fmt(info.ids.length)}</strong><span>Recorded cells</span></div>
      <div><strong>${fmt(Object.values(info.counts).reduce((sum, n) => sum + n, 0))}</strong><span>Soma spikes</span></div>
    </div>
    ${rows
      .map(
        ({
          label,
          values,
          changed,
        }) => `<div class="compare-fact${changed ? " changed" : ""}">
      <span>${changed ? '<b title="Different setting" aria-label="Different setting">≠</b> ' : ""}${esc(label)}</span>
      <strong>${esc(values[i] ?? "—")}</strong></div>`,
      )
      .join("")}
  </section>`,
    )
    .join("");
  return panel(
    "Run settings",
    `<div class="compare-settings ${two ? "compare-grid" : ""}" style="--setting-rows:${rows.length + 3};--changed-rows:${count + 3}">${cards}</div>`,
    controls,
  );
}

async function compare(token) {
  const previous = $("#wave-plots");
  if (previous) previous.ariaBusy = "true";
  else page.innerHTML = header("Compare", data().name) +
    panel("Soma voltage", '<div class="empty" role="status">Loading…</div>');
  await listRuns(state.compareA, state.compareB);
  if (token !== epoch) return;
  const choices = runsFor();
  if (!choices.length) {
    page.innerHTML =
      header("Compare", data().name) +
      panel(
        "Recorded runs",
        '<div class="empty">Select a dataset with a completed run.</div>',
      );
    return;
  }
  const keys = choices.map((r) => r.id);
  const a = keys.includes(state.compareA)
    ? state.compareA
    : keys.find((id) => id === state.dataset + "-published") || keys[0];
  const b =
    state.compareB === ""
      ? ""
      : keys.includes(state.compareB) && state.compareB !== a
        ? state.compareB
        : (keys.find((key) => key !== a) ?? "");
  state.compareA = a;
  state.compareB = b;
  const runs = await Promise.all(
    [a, b].filter(Boolean).map(async (id, i) => {
      const [info, settings] = await Promise.all(
        ["overview", "summary.json"].map((file) => api(resultUrl(id, file))),
      );
      return { id, info, settings, label: i ? "Run B" : "Run A" };
    }),
  );
  if (token !== epoch) return;
  const { info: left } = runs[0];
  const { info: right } = runs[1] ?? runs[0];
  const paired = left.ids.filter((id) => Object.hasOwn(right.counts, id));
  const duration = Math.min(left.duration, right.duration);
  state.time = Math.min(state.time, duration);
  const identical =
    JSON.stringify(left.stimulus) === JSON.stringify(right.stimulus);
  const latency = state.compareMetric === "latency";
  const metric = latency ? "first" : "counts";
  const ranking = paired
    .filter(id => [left, right].every(run => Number.isFinite(run[metric][id])))
    .map(id => ({ id, delta: right[metric][id] - left[metric][id] }))
    .sort((x, y) => Math.abs(y.delta) - Math.abs(x.delta))
    .slice(0, 9);
  const metricValue = value => latency ? value.toFixed(2) : fmt(value);
  const unit = latency ? "ms" : "spikes";
  const rankedCells = ranking.length ? `
    <div class="rank-table"><table aria-label="Ranked matched somas">
      <thead><tr><th>#</th><th>Soma ID</th><th>Cell type</th><th>Polarity</th>
        <th>Incoming</th><th>Outgoing</th><th>Run A (${unit})</th>
        <th>Run B (${unit})</th><th>B − A (${unit})</th></tr></thead>
      <tbody>${ranking.map(({ id, delta }, index) => {
        const cell = data().index[id] ?? {};
        const count = key => Number.isFinite(cell[key]) ? fmt(cell[key]) : "—";
        return `<tr data-wave-id="${esc(id)}">
          <td>${index + 1}</td>
          <td><button class="mono" aria-label="Overlay soma ${esc(id)}">${esc(id)}</button></td>
          <td>${esc(cell.type || "Unknown")}</td><td>${stimulusPolarity(cell)}</td>
          <td>${count("incoming")}</td><td>${count("outgoing")}</td>
          <td>${metricValue(left[metric][id])}</td><td>${metricValue(right[metric][id])}</td>
          <td><strong>${delta > 0 ? "+" : ""}${metricValue(delta)}</strong></td>
        </tr>`;
      }).join("")}</tbody>
    </table></div>` : '<p class="notice">No matched cells for this metric.</p>';
  page.innerHTML =
    header(
      "Compare",
      `${data().name} · ${fmt(paired.length)} ${b ? "matched" : "recorded"} cells · 0–${duration} ms${b && !identical ? " · Stimulus settings differ" : ""}`,
    ) +
    `<div class="stack">${panel("Select recordings", `<div class="panel-body compare-recordings">${selectResult("compare-a", "Run A", choices, a)}${selectResult("compare-b", "Run B", [{ id: "", title: "None · Compare within A" }, ...choices.filter((r) => r.id !== a)], b)}</div>`)}
    ${paired.length ? voltageComparison(Boolean(b)) : '<p class="notice">No shared soma IDs. Choose another recording or set Run B to None.</p>'}
    ${comparisonPanel(runs)}
    ${
      !b
        ? ""
        : panel(
            "Rank matched cells",
            `<div class="panel-body"><select id="compare-metric" aria-label="Comparison metric">${options(
              [
                ["spikes", "Spike count change"],
                ["latency", "First-spike latency change"],
              ],
              latency ? "latency" : "spikes",
            )}</select>
      <p class="notice">${latency ? "First-spike times for cells that fired in both runs." : "Spike counts across each run’s full duration."} Largest absolute changes first. Select a row to overlay its traces.</p>
      ${rankedCells}</div>`,
          )
    }</div>`;
  if (paired.length) connectWaves(runs, paired, duration, token);
  if (b)
    $("#compare-metric").onchange = (e) => {
      state.compareMetric = e.target.value;
      render();
    };
  $("#compare-a").onchange = (e) => {
    state.compareA = e.target.value;
    render();
  };
  $("#compare-b").onchange = (e) => {
    state.compareB = e.target.value;
    render();
  };
}
function catalogTabs(category) {
  return `<div class="catalog-tabs row" aria-label="Catalog sections">
    ${[
      ["datasets", "Datasets"],
      ["models", "Models"],
      ["runtimes", "Runtimes"],
    ]
      .map(([key, label]) =>
        button(
          label,
          `data-catalog-tab="${key}" aria-pressed="${category === key}"`,
          category === key ? "primary" : "",
        ),
      )
      .join("")}
  </div>`;
}

function connectCatalogTabs() {
  page.querySelectorAll("[data-catalog-tab]").forEach((tab) => {
    tab.onclick = () => {
      state.catalogRegister = false;
      state.catalogTab = tab.dataset.catalogTab;
      state.catalogEdit = null;
      state.catalogParent = null;
      render();
    };
  });
}

function runtimeDetails(runtime) {
  if (!runtime)
    return '<p class="notice">The runtime is absent from this host’s configuration.</p>';
  const steps = runtime.launch_steps;
  const selected = steps.find(step => step.file.endsWith(".sbatch") && step.available)
    || steps.find(step => step.available);
  const stepKey = step => step.scope + "/" + step.file;
  const source = `<h3 class="catalog-subhead">How this model runs</h3><p>Studio calls <code>simulate(run)</code> in <code>${esc(runtime.entrypoint)}</code>.</p>
    <ol class="catalog-launch">${steps.map(step => `<li><button type="button" data-launch-source="${esc(stepKey(step))}" ${step.available ? "" : "disabled"} aria-pressed="${step === selected}"><strong>${esc(step.label)}</strong><code>${esc(step.file)}</code></button><p>${esc(step.description)}</p></li>`).join("")}</ol>
    <label class="runtime-source-label">View source<select id="runtime-source">
      <optgroup label="Launch scripts">${options(steps.filter(s=>s.available).map(s=>[stepKey(s),s.file]), selected && stepKey(selected))}</optgroup>
      <optgroup label="Model and mechanism files">${options(runtime.sources.filter(f=>!steps.some(step=>step.scope === "model" && step.file === f)).map(f=>["model/"+f,f]), "")}</optgroup>
    </select></label><pre id="runtime-code" class="log runtime-code" tabindex="0" aria-label="Selected source file"></pre>`;
  return `${source}<details class="catalog-install"><summary>Installation details</summary><dl class="runtime-facts">
    ${runtime.import_revision ? `<dt>Imported revision</dt><dd class="mono">${esc(runtime.import_revision)}</dd>
    <dt>Source</dt><dd>${esc(runtime.import_source.kind === "git" ? runtime.import_source.url+" · "+(runtime.import_source.ref || "HEAD") : "ZIP archive")}</dd>` : ""}
    <dt>Runtime folder</dt><dd class="mono">${esc(runtime.folder)}</dd>
    <dt>Python</dt><dd class="mono">${esc(runtime.python)}</dd>
    <dt>Mechanisms</dt><dd>${fmt(runtime.mechanism_count)} MOD files</dd>
    <dt>Compiled libraries</dt><dd class="mono">${esc(runtime.libraries.join(", ") || "None listed")}</dd>
  </dl></details>`;
}

function highlightCatalogSource(file, source) {
  const ext = file.split(".").pop().toLowerCase();
  const shell = ["sh", "bash", "sbatch"].includes(ext);
  const python = ext === "py";
  const mechanism = ext === "mod";
  const hoc = ext === "hoc";
  if (!(shell || python || mechanism || hoc || ext === "json")) return esc(source);

  const rules = [];
  if (shell) rules.push(["directive", /^#![^\n]*|^#SBATCH\b/]);
  if (python || shell) rules.push(["comment", /#[^\n]*/]);
  if (mechanism) rules.push(["comment", /\bCOMMENT\b[\s\S]*?(?:\bENDCOMMENT\b|(?![\s\S]))|:[^\n]*/]);
  if (hoc || mechanism) rules.push(["comment", /\/\*[\s\S]*?(?:\*\/|(?![\s\S]))|\/\/[^\n]*/]);
  if (python) rules.push(["docstring", /"""[\s\S]*?"""|'''[\s\S]*?'''/]);
  rules.push(["string", /"(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*'/]);
  if (shell) rules.push(["variable", /\$\{[^}\n]*\}|\$(?:[A-Za-z_]\w*|[0-9@?#])/]);
  const keywords = python ? "and as assert async await break case class continue def del elif else except False finally for from global if import in is lambda match None nonlocal not or pass raise return True try while with yield"
    : shell ? "case do done elif else esac exit export fi for function if in local set srun sbatch then trap while"
    : hoc ? "access begintemplate break connect create double else endtemplate external for forall forsec func if insert local localobj new objref obfunc proc public return strdef while"
    : mechanism ? "ASSIGNED BREAKPOINT BY CONSTANT CONDUCTANCE CONSERVE DERIVATIVE ENDCOMMENT ENDVERBATIM FUNCTION INITIAL KINETIC LOCAL METHOD NEURON NONSPECIFIC_CURRENT PARAMETER POINT_PROCESS PROCEDURE RANGE READ SOLVE STATE SUFFIX TABLE TITLE UNITS USEION VERBATIM WRITE FROM TO SOLVEFOR GLOBAL THREADSAFE if else"
    : "true false null";
  rules.push(["keyword", new RegExp("\\b(?:" + keywords.split(" ").join("|") + ")\\b")]);
  rules.push(["number", /(?:\b\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?/]);
  const pattern = new RegExp(rules.map(([name, re]) => "(?<" + name + ">" + re.source + ")").join("|"), "gm");
  const output = [];
  let end = 0;
  for (const match of source.matchAll(pattern)) {
    const kind = Object.keys(match.groups).find(key => match.groups[key] !== undefined);
    output.push(esc(source.slice(end, match.index)), '<span class="syntax-' + kind + '">' + esc(match[0]) + '</span>');
    end = match.index + match[0].length;
  }
  return output.join("") + esc(source.slice(end));
}

function connectRuntimeSource(runtime, token) {
  const picker = $("#runtime-source");
  if (!picker || !runtime) return;
  const box = $("#runtime-code");
  let sequence = 0;
  async function loadSource() {
    const request = ++sequence;
    box.textContent = "Loading source…";
    try {
      const split = picker.value.indexOf("/");
      const query = new URLSearchParams({ scope: picker.value.slice(0, split), file: picker.value.slice(split + 1) });
      page.querySelectorAll("[data-launch-source]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.launchSource === picker.value)));
      const result = await api(
        `/api/catalog/runtimes/${encodeURIComponent(runtime.id)}/source?${query}`,
      );
      if (token === epoch && request === sequence)
        box.innerHTML = highlightCatalogSource(query.get("file"), result.source);
    } catch (error) {
      if (token === epoch && request === sequence)
        box.textContent = error.message;
    }
  }
  page.querySelectorAll("[data-launch-source]").forEach(b => b.onclick = () => {
    picker.value = b.dataset.launchSource;
    loadSource();
  });
  picker.onchange = loadSource;
  loadSource();
}

function catalogSelectModel(id) {
  state.catalogTab = "models";
  state.catalogEdit = id;
  state.catalogParent = null;
  state.catalogRegister = false;
  render();
}

function runtimeImportForm(inventory) {
  if (!inventory.runtime_imports_enabled) return "";
  return `<dialog id="import-dialog" aria-labelledby="import-title">
    <header class="compute-dialog-header"><h2 id="import-title">Import model</h2>
    <button class="btn small" type="button" id="import-close">Close</button></header>
    <form id="package-import" class="panel-body catalog-form">
      <fieldset class="import-method"><legend>Model source</legend>
        <label><input type="radio" name="kind" value="zip" checked> ZIP archive</label>
        <label><input type="radio" name="kind" value="git"> GitHub repository</label>
      </fieldset>
      <fieldset data-zip><label>ZIP archive (up to 8 MiB)<input name="archive" type="file" accept=".zip" required></label></fieldset>
      <fieldset data-git hidden disabled><label>Public repository URL<input type="url" name="url" placeholder="https://github.com/owner/model" required></label>
        <label>Branch or tag (optional)<input name="ref" placeholder="Default branch"></label></fieldset>
      <p>Include <code>studio-runtime.json</code> at the package root.</p>
      <output aria-live="polite"></output><button class="btn primary" type="submit">Import model</button>
    </form></dialog>`;
}

function importAction(inventory) {
  return inventory.runtime_imports_enabled ? button("Import model", 'id="import-open" aria-haspopup="dialog"', "primary") : "";
}

function connectPackageImport() {
  const form = $("#package-import");
  if (!form) return;
  const dialog = $("#import-dialog");
  const fields = form.elements;
  $("#import-open").onclick = () => dialog.showModal();
  $("#import-close").onclick = () => dialog.close();
  form.onchange = event => {
    if (event.target.name !== "kind") return;
    const git = fields.kind.value === "git";
    for (const [selector, hidden] of [["[data-zip]", git], ["[data-git]", !git]]) {
      const group = form.querySelector(selector);
      group.hidden = group.disabled = hidden;
    }
    form.querySelector("output").textContent = "";
  };
  form.onsubmit = async event => {
    event.preventDefault();
    const submit = form.querySelector("button");
    const status = form.querySelector("output");
    submit.disabled = true;
    status.textContent = "Importing source…";
    try {
      const request = {kind: fields.kind.value};
      if (request.kind === "git") {
        request.url = fields.url.value.trim();
        request.ref = fields.ref.value.trim();
      } else {
        const file = fields.archive.files[0];
        if (file.size > 8 * 1024 * 1024) throw Error("Select a ZIP of 8 MiB or less.");
        request.archive = await new Promise((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve(reader.result.split(",")[1]);
          reader.onerror = () => reject(Error("Could not read ZIP"));
          reader.readAsDataURL(file);
        });
      }
      const model = await api("/api/catalog/import-runtime", request);
      state.catalog = await api("/api/catalog");
      catalogSelectModel(model.id);
    } catch (error) { status.textContent = error.message; }
    finally { submit.disabled = false; }
  };
}

function runtimeCatalog(inventory, token) {
  const runtimes = inventory.runtimes;
  const selected =
    runtimes.find((runtime) => runtime.id === state.catalogRuntime) ||
    runtimes[0];
  const linked = inventory.models.filter(model => model.runtime === selected?.id);
  const entries = runtimes
    .map(
      (runtime) => `<div class="catalog-item" data-selected="${runtime.id === selected?.id}">
    <div class="catalog-entry"><strong>${esc(runtime.name)}</strong><p>${esc(runtime.entrypoint)}${runtime.built_in ? "" : ` · ${fmt(runtime.mechanism_count)} MOD files`}</p></div>
    <span class="pill ${runtime.available ? "ok" : "warn"}">${runtime.available ? "Ready" : "Unavailable"}</span>
    ${button("Inspect", `data-runtime="${esc(runtime.id)}" aria-pressed="${selected?.id === runtime.id}"`, "small")}</div>`,
    )
    .join("");
  page.innerHTML =
    header(
      "Catalog",
      "A runtime is the installed code used to execute one or more model revisions.",
      importAction(inventory),
    ) +
    catalogTabs("runtimes") + runtimeImportForm(inventory) +
    `<div class="catalog-layout">${panel("Installed runtimes", entries || '<div class="empty">No runtimes configured.</div>')}
      ${panel(selected ? esc(selected.name) : "Runtime", `<div class="panel-body"><h3 class="catalog-subhead">Model revisions using this runtime</h3><div class="actions">${linked.map(m=>button(esc(m.name+" · "+m.revision), `data-linked-model="${esc(m.id)}"`, "small")).join("") || "No model revisions registered."}</div>${runtimeDetails(selected)}</div>`)}</div>`;
  connectCatalogTabs();
  connectPackageImport();
  page.querySelectorAll("[data-runtime]").forEach((element) => {
    element.onclick = () => {
      state.catalogRuntime = element.dataset.runtime;
      render();
    };
  });
  page.querySelectorAll("[data-linked-model]").forEach(b=>b.onclick=()=>catalogSelectModel(b.dataset.linkedModel));
  connectRuntimeSource(selected, token);
}

function datasetSizeLabel(size) {
  if (!size) return "Size unavailable";
  const format = (bytes) => {
    const units = ["B", "KiB", "MiB", "GiB", "TiB"];
    let unit = 0;
    while (bytes >= 1024 && unit < units.length - 1) {
      bytes /= 1024;
      unit += 1;
    }
    return bytes.toFixed(unit === 0 ? 0 : unit >= 3 ? 2 : 1) + " " + units[unit];
  };
  const data = format(size.data_bytes);
  if (!size.index_bytes) return data + " on disk";
  const total = format(size.data_bytes + size.index_bytes);
  return total + " on disk · " + data + " data + " + format(size.index_bytes) + " index";
}

async function catalog(token) {
  const inventory = await api("/api/catalog/manage");
  if (token !== epoch) return;
  const category = state.catalogTab || "datasets";
  if (category === "runtimes") {
    runtimeCatalog(inventory, token);
    return;
  }
  const isDataset = category === "datasets";
  const singular = isDataset ? "dataset" : "model";
  const entries = inventory[category].filter((entry) => !isDataset || !entry.hidden);
  const editing = entries.find((entry) => entry.id === state.catalogEdit)
    || (!state.catalogParent && !state.catalogRegister && (entries.find(entry => !entry.archived) || entries[0]));
  const parent = isDataset
    ? null
    : entries.find((entry) => entry.id === state.catalogParent);
  const current = editing || parent;
  const runtime =
    current && !isDataset
      ? inventory.runtimes.find((item) => item.id === current.runtime)
      : null;
  const parameterFields = isDataset
    ? ""
    : Object.entries(inventory.parameters)
        .map(
          ([key, param]) =>
            `<label data-model-param="${key}">${esc(param.name)}<input type="number" name="override-${key}" min="${param.min}" max="${param.max}"
      step="any" value="${esc(current?.overrides?.[key])}" placeholder="Runtime default" ${editing ? "readonly" : ""}>
      <span class="notice">${esc(param.description)}</span></label>`,
        )
        .join("");
  const types = [
    ["minnie", "Prepared Minnie column"],
    ["l23", "L2/3 layer archive"],
    ["cortical-archive", "Mouse visual cortex archive"],
  ];
  const labelFor = (entry) =>
    isDataset
      ? types.find(([key]) => key === entry.kind)?.[1]
      : inventory.runtimes.find((runtime) => runtime.id === entry.runtime)
          ?.name || entry.runtime;
  const runtimeOptions = inventory.runtimes
    .filter((runtime) => runtime.available)
    .map(({ id, name }) => [id, name]);
  const fields = `<label>Name<input name="name" required maxlength="100" value="${esc(current?.name)}"></label>
    ${
      editing
        ? `<label>Revision<input value="${esc(editing.revision)}" readonly></label>`
        : '<label>Revision<input name="revision" required maxlength="100" placeholder="e.g. v1"></label>'
    }
    ${
      editing
        ? `<label>${isDataset ? "Dataset format" : "Runtime"}<input value="${esc(labelFor(editing))}" readonly></label>`
        : isDataset
          ? `<label>Dataset format<select name="kind">${options(types, "minnie")}</select></label>`
          : parent
            ? `<label>Runtime<input value="${esc(labelFor(parent))}" readonly><input type="hidden" name="runtime" value="${esc(parent.runtime)}"></label>`
            : `<label>Installed runtime<select name="runtime" required>${options(runtimeOptions, runtimeOptions[0]?.[0])}</select></label>`
    }
    ${isDataset ? `<label class="wide">Folder on compute host<input ${editing ? "readonly" : 'name="path" required'} value="${esc(editing?.path)}" placeholder="/path/to/prepared/dataset"></label>` : ""}
    ${parameterFields}
    <label class="wide">Notes<textarea name="notes" maxlength="2000" rows="3" placeholder="Source, preparation, or model assumptions">${esc(current?.notes)}</textarea></label>`;
  const rows = entries
    .map(
      (entry) => `<div class="catalog-item" data-selected="${entry.id === editing?.id}">
    <div class="catalog-entry"><strong>${esc(entry.name)}</strong>
      <p>${esc(entry.revision)} · ${esc(labelFor(entry))}</p>
      ${isDataset ? `<p>${esc(datasetSizeLabel(entry.size))}</p>` : ""}

    </div>
    <span class="pill ${entry.archived || entry.available === false ? "warn" : "ok"}">${entry.archived ? "Archived" : entry.available === false ? "Runtime unavailable" : "Active"}</span>
    <div class="row">${button("Inspect", `data-catalog-edit="${entry.id}"`, "small")}
      </div></div>`,
    )
    .join("");
  page.innerHTML =
    header("Catalog", isDataset ? "Choose the cells and connectivity available to an experiment." : "A model revision pairs an installed runtime with a saved set of parameters.", isDataset ? "" : importAction(inventory)) +
    catalogTabs(category) + (isDataset ? "" : runtimeImportForm(inventory)) +
    `<div class="catalog-layout">
      ${panel(isDataset ? "Dataset revisions" : "Model revisions", rows || '<div class="empty">Nothing registered yet.</div>', button("Register " + singular, 'id="catalog-register"', "small"))}
      ${panel(
        editing
          ? esc(editing.name)
          : parent
            ? "New model revision"
            : "Register " + singular,
        `${editing ? `<div class="panel-body"><div class="catalog-selection"><strong>${esc(editing.revision)}</strong> · ${esc(labelFor(editing))}</div>
        ${editing.notes ? `<p>${esc(editing.notes)}</p>` : ""}
        ${isDataset ? `<p>${esc(datasetSizeLabel(editing.size))}</p><code>${esc(editing.path)}</code>` : button("Inspect installed runtime", 'id="catalog-open-runtime"', "small")}
        <div class="actions">${!isDataset && runtime?.available ? button("Create revision", 'id="catalog-revision"', "small") : ""}
        ${button(editing.archived ? "Restore" : "Archive", `data-catalog-archive="${esc(editing.id)}"`, "small")}</div>
        ${isDataset ? "" : runtimeDetails(runtime)}</div><details class="catalog-install"><summary>${isDataset ? "Edit dataset details" : "Metadata and model parameters"}</summary>` : ""}
        <form id="catalog-form" class="panel-body catalog-form">
        ${parent ? `<p class="notice wide">Based on ${esc(parent.name)} · ${esc(parent.revision)}</p>` : ""}
        ${fields}
        ${
          !editing
            ? `<p class="notice wide">${
                isDataset
                  ? "Register a prepared dataset folder on this host. Each revision keeps its own folder."
                  : "Leave an electrical parameter blank to inherit its runtime setting."
              }</p>`
            : ""
        }
        ${!editing && isDataset && inventory.dataset_roots.length ? `<details class="wide"><summary>Configured dataset roots</summary><ul>${inventory.dataset_roots.map((root) => `<li class="mono">${esc(root)}</li>`).join("")}</ul></details>` : ""}
        <p class="error wide" id="catalog-error" hidden></p>
        <div class="actions wide">${button(editing ? (isDataset ? "Save changes" : "Save metadata") : parent ? "Save new revision" : "Register " + singular, 'type="submit" id="catalog-save"', "primary")}

          ${!editing ? button("Cancel", 'type="button" id="catalog-reset"') : ""}</div>
      </form>${editing ? "</details>" : ""}`,
      )}
    </div>`;

  if (!isDataset) {
    const selector = $('#catalog-form select[name="runtime"]');
    const showParameters = () => {
      const selectedRuntime = selector
        ? inventory.runtimes.find((item) => item.id === selector.value)
        : runtime;
      page.querySelectorAll("[data-model-param]").forEach((label) => {
        const key = label.dataset.modelParam;
        const input = label.querySelector("input");
        label.hidden = !selectedRuntime?.parameters.includes(key);
        input.disabled = label.hidden;
        input.placeholder = selectedRuntime?.defaults[key] ?? "Runtime default";
      });
    };
    if (selector) selector.onchange = showParameters;
    showParameters();
  }

  async function updated(message) {
    state.catalog = await api("/api/catalog");
    fillDatasetPicker();
    state.datasets = {};
    state.detail = null;
    state.catalogEdit = null;
    state.catalogParent = null;
    state.catalogRegister = false;
    toast(message);
    await render();
  }

  connectCatalogTabs();
  connectPackageImport();
  connectRuntimeSource(runtime, token);
  $("#catalog-register").onclick = () => {
    state.catalogRegister = true;
    state.catalogEdit = state.catalogParent = null;
    render();
  };
  if ($("#catalog-open-runtime")) $("#catalog-open-runtime").onclick = () => {
    state.catalogTab = "runtimes";
    state.catalogRuntime = runtime?.id;
    render();
  };
  if ($("#catalog-revision"))
    $("#catalog-revision").onclick = () => {
      state.catalogParent = editing.id;
      state.catalogEdit = null;
      render();
    };
  page.querySelectorAll("[data-catalog-edit]").forEach((entry) => {
    entry.onclick = () => {
      state.catalogParent = null;
      state.catalogEdit = entry.dataset.catalogEdit;
      render();
    };
  });
  page.querySelectorAll("[data-catalog-archive]").forEach((entry) => {
    entry.onclick = handle(async () => {
      const target = entries.find(
        (item) => item.id === entry.dataset.catalogArchive,
      );
      entry.disabled = true;
      try {
        await api(`/api/catalog/${category}/${target.id}`, {
          archived: !target.archived,
        });
        await updated(
          target.archived
            ? "Restored to the catalog."
            : "Archived. Saved runs remain available.",
        );
      } finally {
        entry.disabled = false;
      }
    });
  });
  if ($("#catalog-reset"))
    $("#catalog-reset").onclick = () => {
      state.catalogRegister = false;
      state.catalogEdit = null;
      state.catalogParent = null;
      render();
    };
  $("#catalog-form").onsubmit = async (event) => {
    event.preventDefault();
    const save = $("#catalog-save"),
      errorNode = $("#catalog-error");
    save.disabled = true;
    errorNode.hidden = true;
    try {
      const fields = Object.fromEntries(new FormData(event.target));
      if (!isDataset) {
        const overrides = {};
        for (const key of Object.keys(inventory.parameters)) {
          const value = fields["override-" + key];
          if (value !== undefined && value !== "")
            overrides[key] = Number(value);
          delete fields["override-" + key];
        }
        if (!editing) fields.overrides = overrides;
        if (parent) fields.parent = parent.id;
      }
      await api(
        `/api/catalog/${category}${editing ? "/" + editing.id : ""}`,
        fields,
      );
      await updated(
        editing ? "Catalog entry updated." : "Registered in the catalog.",
      );
    } catch (error) {
      errorNode.textContent = error.message;
      errorNode.hidden = false;
      save.disabled = false;
    }
  };
}
async function render() {
  $("#waves")?.dispatchEvent(new Event("studio-dispose"));
  const token = ++epoch;
  clearSomaPick();
  stopReplay();
  clearTimeout(pollTimer);
  if (viewCanvas?.isConnected)
    viewCanvas.dispatchEvent(new Event("studio-dispose"));
  try {
    const views = { catalog, explore, experiment, runs, replay, compare };
    const part = location.hash.slice(1);
    const current = Object.hasOwn(views, part) ? part : "explore";
    if (current === "replay" &&
        (state.view !== "replay" || !$("#replay-run") || state.replaySeen !== state.replayId ||
         page.dataset.replayDataset !== state.dataset)) {
      showReplayLoading();
      page.dataset.replayDataset = state.dataset;
    }
    const mapWorkspace = current === "explore" || current === "replay";
    if (
      state.view !== current &&
      (mapWorkspace || document.body.classList.contains("map-workspace"))
    )
      window.scrollTo(0, 0);
    document.body.classList.toggle("map-workspace", mapWorkspace);
    state.view = current;
    if (current === "explore") state.frame = null;
    const label = current[0].toUpperCase() + current.slice(1);
    $("#location").textContent = label;
    document.title = label + " · NeuronSim Studio";
    document.querySelectorAll("[data-view]").forEach((link) => {
      const active = link.dataset.view === current;
      link.classList.toggle("active", active);
      if (active) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    });
    if (current !== "catalog" && current !== "runs") await loadDataset();
    if (token !== epoch) return;
    await views[current](token);
  } catch (error) {
    if (token === epoch)
      page.innerHTML = panel(
        "Workspace unavailable",
        `<div class="empty">${esc(error.message)}</div>`,
      );
  }
}
function showComputeStatus(info) {
  const labels = {
    unavailable: "Unavailable",
    standby: "Standby",
    started: "Online",
  };
  const status = Object.hasOwn(labels, info.compute_status) ? info.compute_status : "unavailable";
  const title = info.scheduler === "slurm" ? "Slurm compute" : "Local compute";
  const name = $("#service-name");
  const detail = $("#service-detail");
  if (name.textContent !== title) name.textContent = title;
  if (detail.textContent !== labels[status]) detail.textContent = labels[status];
  $("#service-dot").dataset.computeState = status;
  $("#compute-details").disabled = info.scheduler !== "slurm";
}

const computeDialog = $("#compute-dialog");
let computeTimer;
let checkingCompute = false;

function computeNodeLabel(node) {
  const state = node.state;
  if (state.includes("#")) return "Starting";
  if (state.includes("%")) return "Shutting down";
  if (state.includes("~")) return "Powered off";
  if (state.includes("!")) return "Shutdown requested";
  if (state.includes("*")) return "Not responding";
  const label = state.replace(/[^a-z_].*$/, "").replaceAll("_", " ");
  return label ? label[0].toUpperCase() + label.slice(1) : "Unknown";
}

function showComputeResources(info) {
  const content = $("#compute-content");
  if (!info.scheduler_ready) {
    content.innerHTML = '<div class="empty">Slurm is not responding. Retrying…</div>';
    return;
  }
  if (!info.nodes.length) {
    content.innerHTML = '<div class="empty">Slurm reports no visible nodes.</div>';
    return;
  }
  const nodes = info.nodes;
  const sum = (field) => nodes.reduce((total, node) => total + node[field], 0);
  const number = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 });
  const cpus = (allocated, total) => number.format(allocated) + " / " + number.format(total);
  const memory = (allocated, total) => cpus(allocated / 1024, total / 1024) + " GiB";
  const online = nodes.filter((node) => node.status === "started").length;
  content.innerHTML = `
    <p class="compute-description">Studio partition <strong>${esc(info.partition)}</strong> · Allocated / configured capacity</p>
    <dl class="compute-summary">
      <div><dt>Nodes online</dt><dd>${cpus(online, nodes.length)}</dd></div>
      <div><dt>CPUs</dt><dd>${cpus(sum("cpus_allocated"), sum("cpus"))}</dd></div>
      <div><dt>Memory</dt><dd>${memory(sum("memory_allocated_mib"), sum("memory_mib"))}</dd></div>
    </dl>
    <div class="compute-table-wrap">
      <table class="compute-table" aria-label="Slurm nodes">
        <thead><tr><th scope="col">Node</th><th scope="col">State</th><th scope="col">CPUs</th><th scope="col">Memory</th></tr></thead>
        <tbody>${nodes.map((node) => {
          const partitions = Object.entries(node.partitions).map(([name, availability]) =>
            availability === "up" ? name : name + " (" + availability + ")").join(", ");
          return `
            <tr>
              <th scope="row">${esc(node.name)}<small>${esc(partitions)}</small></th>
              <td data-state="${esc(node.status)}">${esc(computeNodeLabel(node))}${node.reason ? `<small>${esc(node.reason)}</small>` : ""}</td>
              <td>${cpus(node.cpus_allocated, node.cpus)}</td>
              <td>${memory(node.memory_allocated_mib, node.memory_mib)}</td>
            </tr>`;
        }).join("")}</tbody>
      </table>
    </div>`;
}

async function refreshComputeStatus() {
  if (checkingCompute) return;
  checkingCompute = true;
  clearTimeout(computeTimer);
  const resources = computeDialog.open;
  try {
    const info = await api("/api/compute/status" + (resources ? "?resources=1" : ""));
    showComputeStatus(info);
    if (resources && computeDialog.open) showComputeResources(info);
  } catch {
    showComputeStatus({ scheduler: state.catalog.scheduler, compute_status: "unavailable" });
    if (resources && computeDialog.open) showComputeResources({ scheduler_ready: false });
  } finally {
    checkingCompute = false;
    computeTimer = setTimeout(refreshComputeStatus, computeDialog.open && !resources ? 0 : 10000);
  }
}

$("#compute-details").onclick = () => {
  $("#compute-content").innerHTML = '<div class="empty" role="status">Loading Slurm resources…</div>';
  computeDialog.showModal();
  refreshComputeStatus();
};

(async () => {
  try {
    if (location.hash === "#replay") showReplayLoading();
    state.catalog = await api("/api/catalog");
    const { datasets, default_dataset } = state.catalog;
    const active = datasets.filter(d => !d.archived && !d.hidden);
    // Explicit links may still open historical recordings on archived datasets.
    const initial = datasets.find(d => d.id === deepLink.get("dataset"))
      ?? active.find(d => d.id === default_dataset)
      ?? active.find(d => d.id === "minnie")
      ?? active[0] ?? datasets[0];
    if (!initial) throw Error("No datasets are registered.");
    state.dataset = initial.id;
    state.selected[initial.id] = deepLink.get("cell");
    fillDatasetPicker();
    showComputeStatus(state.catalog);
    if (state.catalog.scheduler === "slurm") computeTimer = setTimeout(refreshComputeStatus, 10000);
    $("#dataset").onchange = () => {
      state.dataset = $("#dataset").value;
      state.activeJob = runHistory.get(state.dataset)?.selected;
      state.detail = null;
      state.search = "";
      state.kind = "";
      state.cellTableTop = 0;
      centerMap();
      state.time = 0;
      render();
    };
    window.addEventListener("hashchange", render);
    await render();
  } catch (error) {
    page.innerHTML = panel(
      "Workspace unavailable",
      `<div class="empty">${esc(error.message)}</div>`,
    );
  }
})();
