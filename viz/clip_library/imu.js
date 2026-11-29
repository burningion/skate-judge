const $ = id => document.getElementById(id);
const player = $("player");
const fields = ["relative_s", "t_s", "ax", "ay", "az", "gx", "gy", "gz"];
const plots = [
  {canvas: $("trace"), scale: $("accel-scale"), axes: ["ax", "ay", "az"]},
  {canvas: $("gyro-trace"), scale: $("gyro-scale"), axes: ["gx", "gy", "gz"]},
];
const pageSize = 10;
let clip = null, filename = "", first = 0;

function drawPlot({canvas, scale, axes}) {
  if (!clip?.samples?.length || !canvas.clientWidth) return;
  const width = canvas.clientWidth, height = canvas.clientHeight;
  const ratio = window.devicePixelRatio || 1;
  canvas.width = Math.round(width * ratio);
  canvas.height = Math.round(height * ratio);
  const ctx = canvas.getContext("2d");
  ctx.scale(ratio, ratio);
  let max = 0;
  for (const s of clip.samples) {
    for (const axis of axes) max = Math.max(max, Math.abs(s[axis]));
  }
  const step = 10 ** Math.floor(Math.log10(max || 1));
  const bound = Number(((Math.ceil(max / step) || 1) * step).toPrecision(2));
  scale.replaceChildren(...["+" + bound, "0", "−" + bound].map(label => {
    const tick = document.createElement("span");
    tick.textContent = label;
    return tick;
  }));
  ctx.strokeStyle = "#d9dacf";
  ctx.lineWidth = 1;
  for (const y of [2, height / 2, height - 2]) {
    ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(width, y); ctx.stroke();
  }
  const colors = getComputedStyle(canvas);
  for (const axis of axes) {
    ctx.strokeStyle = colors.getPropertyValue("--axis-" + axis[1]).trim();
    ctx.lineWidth = 1.4;
    ctx.beginPath();
    clip.samples.forEach((s, i) => {
      const x = width * s.relative_s / clip.window_duration_s;
      const y = height / 2 - s[axis] / bound * (height / 2 - 2);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.stroke();
  }
}
const resize = new ResizeObserver(() => plots.forEach(drawPlot));
for (const {canvas} of plots) resize.observe(canvas);

function updatePlayhead() {
  const media = clip?.media;
  const time = player.currentTime;
  const inside = media && !player.hidden && player.readyState >= 1 &&
    time >= media.label_start_in_clip_s && time < media.label_end_in_clip_s;
  for (const head of document.querySelectorAll(".playhead")) {
    head.hidden = !inside;
    if (inside) {
      // Clip bounds and sensor-label bounds are related by the saved linear clock mapping.
      const fraction = (time - media.label_start_in_clip_s) / (media.label_end_in_clip_s - media.label_start_in_clip_s);
      head.style.left = (100 * fraction) + "%";
    }
  }
}
for (const event of ["timeupdate", "seeking", "seeked", "loadeddata", "emptied", "error"]) {
  player.addEventListener(event, updatePlayhead);
}

function renderPage() {
  const samples = clip.samples;
  const page = samples.slice(first, first + pageSize);
  $("sample-rows").replaceChildren(...page.map(sample => {
    const row = document.createElement("tr");
    for (const key of fields) {
      const cell = row.insertCell();
      cell.textContent = sample[key].toFixed(key === "t_s" || key === "relative_s" ? 6 : 4);
      cell.title = String(sample[key]);
    }
    return row;
  }));
  $("sample-range").textContent = (first + 1) + "–" + (first + page.length) + " of " + samples.length;
  $("sample-prev").disabled = first === 0;
  $("sample-next").disabled = first + pageSize >= samples.length;
}
$("sample-prev").onclick = () => { first -= pageSize; renderPage(); };
$("sample-next").onclick = () => { first += pageSize; renderPage(); };
$("sample-csv").onclick = () => {
  const lines = [fields.join(","), ...clip.samples.map(s => fields.map(f => s[f]).join(","))];
  const url = URL.createObjectURL(new Blob([lines.join("\n") + "\n"], {type: "text/csv;charset=utf-8"}));
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
};

export function showImu(data, exampleId) {
  clip = data;
  first = 0;
  $("signal").hidden = !data;
  const count = data?.samples?.length || 0;
  $("imu-data").hidden = !count;
  $("samples").textContent = count ? count.toLocaleString() + " samples" : "No recorded samples";
  if (!count) {
    $("sample-rows").replaceChildren();
    return;
  }
  filename = (exampleId + "-imu.csv").replace(/[^a-zA-Z0-9._-]/g, "-");
  const peak = data.signal?.points.reduce((m, point) => Math.max(m, point[1]), 0);
  $("peak").textContent = peak == null ? "" : peak.toFixed(1) + " g peak magnitude";
  $("window").textContent = data.window_duration_s.toFixed(3) + " s";
  renderPage();
  plots.forEach(drawPlot);
  updatePlayhead();
}
