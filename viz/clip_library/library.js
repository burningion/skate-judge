import {showImu} from "./imu.js";

const $ = id => document.getElementById(id);
const player = $("player");
const filters = {session_id: "All sessions", outcome: "All outcomes", trick: "All tricks"};
const pageSize = 8;
let rows = [], page = 0, selected = null, detail = null, seed = null;
let searchRequest, detailRequest, inputTimer;

function named(value) {
  return value ? value.charAt(0).toUpperCase() + value.slice(1) : "";
}
function title(row) {
  return named(row.trick || row.activity || (row.outcome === "background" ? "Background" : "Unspecified trick"));
}
function timecode(seconds) {
  if (!Number.isFinite(seconds)) return "—";
  const tenths = Math.round(seconds * 10);
  return Math.floor(tenths / 600) + ":" + String(Math.floor(tenths / 10) % 60).padStart(2, "0") + "." + tenths % 10;
}
function badge(element, outcome) {
  element.className = "badge";
  element.dataset.outcome = outcome || "";
  element.textContent = named(outcome) || "Unspecified";
}
function message(id, value) {
  $(id).textContent = value;
  $(id).hidden = !value;
}
async function api(path, params = {}, signal) {
  const response = await fetch(path + "?" + new URLSearchParams(params), {signal});
  if (!response.ok) {
    const info = await response.json().catch(() => ({}));
    throw new Error(info.error || "Dataset request failed (" + response.status + ").");
  }
  return response.json();
}
function fillOptions(select, choices, emptyLabel) {
  const previous = select.value;
  const options = emptyLabel ? [new Option(emptyLabel, "")] : [];
  for (const item of choices) options.push(new Option(item, item));
  select.replaceChildren(...options);
  if (choices.includes(previous)) select.value = previous;
}

function renderRows() {
  const start = page * pageSize;
  const buttons = rows.slice(start, start + pageSize).map(row => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "result";
    button.setAttribute("aria-current", String(row.example_id === selected?.example_id));
    const name = document.createElement("strong"), outcome = document.createElement("span");
    const session = document.createElement("small"), startTime = document.createElement("span");
    name.textContent = title(row);
    badge(outcome, row.outcome);
    session.textContent = row.session_id;
    startTime.className = "row-time";
    startTime.textContent = timecode(row.video_start_s);
    button.append(name, outcome, session, startTime);
    button.addEventListener("click", () => {
      selectRow(row);
      if (window.matchMedia("(max-width: 690px)").matches) {
        document.querySelector(".screen").scrollIntoView({block: "nearest"});
      }
    });
    return button;
  });
  $("results").replaceChildren(...buttons);
  $("pager").hidden = rows.length <= pageSize;
  $("page-label").textContent = (start + 1) + "–" + Math.min(start + pageSize, rows.length) + " of " + rows.length;
  $("prev").disabled = !page;
  $("next").disabled = start + pageSize >= rows.length;
}

function stopPlayer(status) {
  player.pause();
  player.removeAttribute("src");
  player.load();
  player.hidden = true;
  $("jump").disabled = true;
  $("speed").disabled = true;
  $("retry-video").hidden = true;
  message("player-state", status);
}
function loadPlayer() {
  if (!detail?.media) return;
  $("retry-video").hidden = true;
  message("player-state", "Loading video…");
  player.hidden = false;
  player.src = detail.media.url;
  player.load();
}
player.addEventListener("loadeddata", () => {
  if (!detail?.media || player.readyState < 2) return;
  message("player-state", "");
  $("retry-video").hidden = true;
  player.hidden = false;
  $("jump").disabled = false;
  $("speed").disabled = false;
  player.playbackRate = Number($("speed").value);
});
player.addEventListener("error", () => {
  if (!detail?.media || !player.error) return;
  player.hidden = true;
  $("jump").disabled = true;
  $("speed").disabled = true;
  message("player-state", "Couldn’t play this clip.");
  $("retry-video").hidden = false;
});
$("retry-video").onclick = loadPlayer;
$("speed").onchange = () => { player.playbackRate = Number($("speed").value); };
$("jump").onclick = () => { if (detail?.media) player.currentTime = detail.media.label_start_in_clip_s; };

function clearSelection(status) {
  detailRequest?.abort();
  detail = selected = null;
  stopPlayer(status);
  $("clip-card").hidden = true;
  showImu(null);
}
async function selectRow(row) {
  clearSelection("Loading clip…");
  selected = row;
  detailRequest = new AbortController();
  const {signal} = detailRequest;
  $("clip-card").hidden = false;
  $("signal").hidden = false;
  $("samples").textContent = "Loading samples…";
  $("clip-title").textContent = title(row);
  badge($("clip-outcome"), row.outcome);
  const location = row.session_id + "  /  " + timecode(row.video_start_s) + "–" + timecode(row.video_end_s) + " in source";
  $("clip-location").textContent = location;
  message("clip-note", "");
  // Preserve focus on the selected result for keyboard navigation.
  for (const [i, button] of [...$("results").children].entries()) {
    button.setAttribute("aria-current", String(rows[page * pageSize + i]?.example_id === row.example_id));
  }
  try {
    const data = await api("/api/clip", {snapshot: $("snapshot").value, id: row.example_id}, signal);
    if (signal.aborted) return;
    detail = data;
    message("clip-note", data.note || "");
    if (data.media) {
      $("clip-location").textContent = location + "  /  " + data.media.duration_s.toFixed(2) + " s clip";
      loadPlayer();
    } else {
      stopPlayer("No exported video for this window.");
    }
    showImu(data, row.example_id);
  } catch (error) {
    if (!signal.aborted) {
      $("samples").textContent = "Samples unavailable";
      stopPlayer(error.message);
    }
  }
}

function setSeed(row) {
  seed = row;
  $("mode").hidden = !row;
  $("mode-label").textContent = row ? "Similar to " + title(row) + " · " + row.session_id + " · " + timecode(row.video_start_s) : "";
}
async function search() {
  clearTimeout(inputTimer);
  searchRequest?.abort();
  searchRequest = new AbortController();
  const {signal} = searchRequest;
  const params = {snapshot: $("snapshot").value};
  for (const key of Object.keys(filters)) if ($(key).value) params[key] = $(key).value;
  if (seed) params.like = seed.example_id;
  else if ($("query").value.trim()) params.q = $("query").value.trim();
  $("count").textContent = "Searching…";
  try {
    const data = await api("/api/search", params, signal);
    if (signal.aborted) return;
    rows = data.rows;
    for (const [key, label] of Object.entries(filters)) {
      fillOptions($(key), key === "session_id" ? data.facets[key].slice().reverse() : data.facets[key], label);
    }
    page = 0;
    $("count").textContent = rows.length + (rows.length === 1 ? " window" : " windows");
    message("list-message", rows.length ? "" : "No matches. Try another label or change the filters.");
    renderRows();
    if (!rows.length) clearSelection("No clip selected.");
    else if (!rows.slice(0, pageSize).some(r => r.example_id === selected?.example_id)) selectRow(rows[0]);
  } catch (error) {
    if (signal.aborted) return;
    rows = []; page = 0; renderRows();
    $("count").textContent = "Search failed";
    message("list-message", error.message);
    clearSelection("No clip selected.");
  }
}
$("search").onsubmit = event => { event.preventDefault(); search(); };
$("query").oninput = () => {
  setSeed(null);
  searchRequest?.abort();
  clearTimeout(inputTimer);
  inputTimer = setTimeout(search, 220);
};
for (const key of Object.keys(filters)) $(key).onchange = search;
$("similar").onclick = () => { if (selected) { setSeed(selected); $("query").value = ""; search(); } };
$("clear-similar").onclick = () => { setSeed(null); search(); };
$("snapshot").onchange = () => {
  clearSelection("Opening snapshot…");
  setSeed(null);
  for (const key of Object.keys(filters)) $(key).value = "";
  $("query").value = "";
  rows = []; page = 0; renderRows();
  search();
};
for (const [id, step] of [["prev", -1], ["next", 1]]) {
  $(id).onclick = () => { page += step; renderRows(); selectRow(rows[page * pageSize]); };
}
try {
  const config = await api("/api/library");
  fillOptions($("snapshot"), config.snapshots);
  $("snapshot").value = config.selected;
  $("snapshot").disabled = false;
  $("source").textContent = config.source;
  await search();
} catch (error) {
  $("count").textContent = "Unavailable";
  message("list-message", error.message);
  message("player-state", "Couldn’t open the library. Reload to try again.");
}
