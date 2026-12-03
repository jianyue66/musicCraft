const byId = (id) => document.getElementById(id);
const styles = { pop: "流行", lofi: "Lo-fi", jazz: "爵士", rock: "摇滚", ambient: "氛围", cinematic: "电影配乐" };
const instruments = {
  piano: { name: "钢琴", wave: "triangle", attack: .01 },
  bass: { name: "贝斯", wave: "sine", attack: .01 },
  melody: { name: "弦乐合奏", wave: "triangle", attack: .04 },
  drums: { name: "鼓组" },
  electric_piano: { name: "电钢琴", wave: "sine", harmonics: [1, .22, .15, .06], attack: .006, decay: .34 },
  nylon_guitar: { name: "尼龙弦吉他", wave: "triangle", harmonics: [1, .64, .33, .18, .08], attack: .003, decay: .16 },
  violin: { name: "小提琴", wave: "sawtooth", attack: .06, cutoff: 3200, vibrato: 12 },
  cello: { name: "大提琴", wave: "sawtooth", attack: .08, cutoff: 1050, vibrato: 7 },
  flute: { name: "长笛", wave: "sine", harmonics: [1, .09, .18], attack: .05, vibrato: 6 },
  pad: { name: "合成器 Pad", wave: "triangle", harmonics: [1, .37, .1, .12], attack: .22, cutoff: 1500 },
};
const instrumentByTrack = (track) => track?.instrument ?? track?.role ?? "piano";
const getSelectedTrack = () => current?.score.tracks.find((track) => track.role === current.trackRole);
const pixelsPerQuarter = 60;
let projectId;
let current;
let project;
let playback;
let playheadTick = 0;
let timelineDrag;
let projectLoad = 0;
let conversationLoad = 0;
let sessions = [];
let sessionId;
let conversationReady = false;
const selectedSessions = new Map();
const drafts = new Map();
const pendingProjects = new Set();
const remoteDefaults = {
  deepseek: { base_url: "https://api.deepseek.com", model: "deepseek-flash" },
  glm: { base_url: "https://open.bigmodel.cn/api/paas/v4", model: "glm-4-flash-250414" },
  openai: { base_url: "https://api.openai.com/v1", model: "gpt-4o-mini" },
};
let remoteConfig;
let remoteSettingsRequest;

async function request(path, options = {}) {
  const response = await fetch(path, options);
  const body = await response.json();
  if (!response.ok) throw new Error(body.error || "请求失败。");
  return body;
}
function post(path, body) { return request(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }); }
function message(role, content) { const item = document.createElement("div"); item.className = `message ${role}`; item.textContent = content; return item; }
function scrollConversation() {
  const messages = byId("messages");
  messages.scrollTop = messages.scrollHeight;
}
function listItem(text) { const item = document.createElement("li"); item.textContent = text; return item; }
function midiFilename(version) {
  const title = (project?.title || "未命名 MIDI 项目").trim().replace(/[\\/:*?"<>|\u0000-\u001f]/g, "_").replace(/\s+/g, " ") || "未命名 MIDI 项目";
  return `${title}-版本${version}.mid`;
}

async function loadProjects(selected) {
  const { projects } = await request("/api/projects");
  const list = byId("project-list");
  list.replaceChildren(...projects.map((item) => {
    const button = document.createElement("button"); button.className = `project-item ${item.id === selected ? "active" : ""}`;
    button.textContent = item.title; button.title = item.title;
    button.onclick = () => {
      selectTab("editor");
      openProject(item.id).catch((error) => { byId("status").textContent = error.message; });
    };
    return button;
  }));
  if (projects.length) {
    await openProject(selected || projects[0].id);
  } else {
    renderConversation([], "请先在左侧新建一个 MIDI 项目。");
  }
}
async function createProject() {
  const title = window.prompt("项目名称", "我的 MIDI 项目");
  if (title === null) return;
  const result = await post("/api/projects", { title }); await loadProjects(result.project.id);
}
async function openProject(id, { preserveDraft = false } = {}) {
  const load = ++projectLoad;
  const sameProject = projectId === id;
  if (!sameProject) {
    projectId = id;
    sessionId = undefined;
    sessions = [];
    conversationReady = false;
    ++conversationLoad;
    byId("prompt").value = "";
    byId("chat-status").textContent = "";
    renderSessions();
    renderConversation([], "正在读取项目…");
    clearEditor();
  }
  const detail = await request(`/api/projects/${encodeURIComponent(id)}`);
  if (load !== projectLoad) return;
  if (!Array.isArray(detail.sessions)) {
    throw new Error("项目接口缺少会话数据，请重启 musicCraft 服务后刷新页面。");
  }
  project = detail.project;
  byId("project-title").textContent = project.title;
  sessions = detail.sessions;
  const selected = selectedSessions.get(id);
  sessionId = sessions.find((session) => session.id === selected)?.id ?? sessions[0]?.id;
  renderSessions();
  byId("versions").replaceChildren(...[...detail.versions].reverse().map(versionRow));
  if (!(preserveDraft && sameProject && current?.dirty)) {
    if (detail.versions.length) showVersion(detail.versions.at(-1));
    else clearEditor();
  }
  renderDetails(detail);
  if (byId("tab-settings").hidden) selectTab("editor");
  if (sessionId) await openSession(sessionId);
}

function renderSessions() {
  const select = byId("chat-session");
  select.replaceChildren(...sessions.map((session) => new Option(session.title, session.id)));
  select.value = sessionId ?? "";
  select.disabled = !sessions.length;
  byId("new-session").disabled = !project || project.id !== projectId;
  byId("rename-session").disabled = !sessionId;
  updateChatControls();
}

function updateChatControls() {
  byId("generate").disabled = !conversationReady || pendingProjects.has(projectId);
}

function renderConversation(turns, emptyText = "描述一段音乐，或告诉助手要怎么修改当前版本。") {
  const messages = byId("messages");
  messages.replaceChildren(...turns.map((turn) => {
    let content = turn.content;
    if (turn.role === "assistant") {
      try {
        const reply = JSON.parse(content);
        if (Number.isInteger(reply?.version)) content = `已生成版本 ${reply.version}`;
        else if (reply?.tempo !== undefined) content = "已生成一个版本";
      } catch {
        // Clarifying questions are stored as plain text.
      }
    }
    return message(turn.role, content);
  }));
  if (!turns.length) {
    const hint = document.createElement("p");
    hint.className = "empty";
    hint.textContent = emptyText;
    messages.append(hint);
  }
  scrollConversation();
}

async function openSession(id) {
  const owner = projectId;
  const load = ++conversationLoad;
  sessionId = id;
  selectedSessions.set(owner, id);
  conversationReady = false;
  byId("chat-session").value = id;
  byId("prompt").value = drafts.get(id) ?? "";
  byId("chat-status").textContent = pendingProjects.has(owner) ? "助手正在处理项目中的请求…" : "";
  renderConversation([], "正在读取会话…");
  updateChatControls();
  try {
    const detail = await request(`/api/projects/${owner}/sessions/${id}`);
    if (load !== conversationLoad) return;
    renderConversation(detail.turns);
    conversationReady = true;
  } catch (error) {
    if (load === conversationLoad) renderConversation([], `读取会话失败：${error.message}`);
  } finally {
    if (load === conversationLoad) updateChatControls();
  }
}
function showRemoteModelConfig(config) {
  remoteConfig = config;
  byId("remote-provider").value = config.provider;
  byId("remote-base-url").value = config.base_url || remoteDefaults[config.provider].base_url;
  byId("remote-model").value = config.model;
  byId("remote-timeout").value = config.timeout;
  byId("remote-max-tokens").value = config.max_tokens;
  byId("remote-context-limit").value = config.context_limit;
  byId("remote-api-key").value = "";
  byId("remote-connection-status").textContent = config.api_key_configured ? "已配置" : "未配置";
  byId("remote-connection-status").parentElement.classList.toggle("configured", config.api_key_configured);
  updateRemoteKeyHint();
}
function loadRemoteModelSettings() {
  if (remoteConfig) return;
  if (!remoteSettingsRequest) {
    byId("settings-status").textContent = "正在读取配置…";
    remoteSettingsRequest = request("/api/settings/remote-model").then((config) => {
      showRemoteModelConfig(config);
      byId("save-remote-model").disabled = false;
      byId("settings-status").textContent = "";
    }).catch((error) => {
      byId("settings-status").textContent = `读取失败：${error.message}`;
    }).finally(() => { remoteSettingsRequest = null; });
  }
  return remoteSettingsRequest;
}
function updateRemoteKeyHint() {
  const key = byId("remote-api-key");
  const providerChanged = byId("remote-provider").value !== remoteConfig?.provider;
  const baseUrl = byId("remote-base-url").value.trim().replace(/\/+$/, "").replace(/\/chat\/completions$/, "");
  const endpointChanged = baseUrl !== remoteConfig?.base_url;
  key.required = !remoteConfig?.api_key_configured || providerChanged || endpointChanged;
  const hint = byId("remote-key-status");
  if (!remoteConfig?.api_key_configured) hint.textContent = "请输入对应服务商的 API Key。";
  else if (key.required) hint.textContent = "更改 API 格式或 Base URL 时，请重新输入 API Key。";
  else hint.textContent = "已配置，留空保留原密钥。";
}
function applyRemoteDefaults() {
  const defaults = remoteDefaults[byId("remote-provider").value];
  const base = byId("remote-base-url");
  const model = byId("remote-model");
  if (!base.value || Object.values(remoteDefaults).some((item) => item.base_url === base.value)) base.value = defaults.base_url;
  if (!model.value || Object.values(remoteDefaults).some((item) => item.model === model.value)) model.value = defaults.model;
  updateRemoteKeyHint();
}
function versionRow(version) {
  const item = document.createElement("div"); item.className = "version";
  const title = document.createElement("div"); title.className = "version-request"; title.textContent = `版本 ${version.version_no} · ${version.request}`;
  const view = document.createElement("button"); view.className = "secondary"; view.textContent = "打开"; view.onclick = () => { selectTab("editor"); showVersion(version); };
  const download = document.createElement("a"); download.className = "secondary"; download.textContent = "下载"; download.href = `/api/projects/${projectId}/versions/${version.version_no}/midi`; download.download = midiFilename(version.version_no);
  item.append(title, view, download); return item;
}
function renderDetails(detail) {
  byId("detail-title-value").textContent = detail.project.title; byId("detail-created").textContent = new Date(detail.project.created_at).toLocaleString(); byId("detail-updated").textContent = new Date(detail.project.updated_at).toLocaleString(); byId("detail-versions").textContent = detail.versions.length;
  byId("detail-title").value = detail.project.title;
}
function clearEditor() {
  current = null;
  stopPlayback();
  resetTimeline();
  for (const id of ["track-list", "notes-layer", "piano-labels", "bar-marks", "grid-lines"]) byId(id).replaceChildren();
  byId("download").removeAttribute("href");
  resetNoteSelection();
  byId("save-project").hidden = true;
  renderMusicProperties();
  renderTrackControls();
}
function showVersion(version) {
  stopPlayback();
  resetNoteSelection();
  current = { plan: structuredClone(version.plan), score: structuredClone(version.score), version: version.version_no, dirty: false, trackRole: version.score.tracks[0]?.role };
  resetTimeline();
  byId("download").href = `/api/projects/${projectId}/versions/${version.version_no}/midi`; byId("download").download = midiFilename(version.version_no); renderScore();
  revealTrack();
}
function renderScore() {
  if (!current) return;
  current.trackRole = current.trackRole || current.score.tracks[0]?.role;
  byId("track-list").replaceChildren(...current.score.tracks.map((track) => {
    const button = document.createElement("button");
    button.className = `track-button ${track.role === current.trackRole ? "active" : ""}`;
    const swatch = document.createElement("span");
    swatch.className = `track-swatch ${instrumentByTrack(track)}`;
    const name = document.createElement("span");
    name.textContent = track.instrument ? instruments[track.instrument]?.name ?? track.name : track.name;
    const count = document.createElement("small");
    count.textContent = track.notes.length;
    button.append(swatch, name, count);
    button.onclick = () => {
      if (current.trackRole === track.role) return;
      current.trackRole = track.role;
      resetNoteSelection();
      renderScore();
      revealTrack();
    };
    return button;
  }));
  renderPianoFor(current.plan);
  renderNotes();
  byId("save-project").hidden = !current.dirty;
  byId("status").textContent = current.dirty ? "有未保存的手动修改" : `版本 ${current.version}`;
  renderMusicProperties();
  renderTrackControls();
}

function renderTrackControls() {
  const track = getSelectedTrack();
  const select = byId("track-instrument");
  const choices = Object.keys(instruments);
  const isPitched = track && track.role !== "drums";
  const options = (ids) => ids.map((id) => new Option(instruments[id].name, id));
  select.replaceChildren(...options(isPitched ? choices.filter((id) => id !== "drums") : track ? ["drums"] : []));
  if (track) select.value = instrumentByTrack(track);
  select.disabled = !isPitched;

  const addSelect = byId("new-track-instrument");
  const previousChoice = addSelect.value;
  const available = current ? choices.filter((id) => !current.score.tracks.some((item) => item.role === id)) : [];
  addSelect.replaceChildren(...options(available));
  if (available.includes(previousChoice)) addSelect.value = previousChoice;
  addSelect.disabled = byId("add-track").disabled = !available.length;
}

function markScoreDirty() {
  current.dirty = true;
  byId("save-project").hidden = false;
  byId("status").textContent = "有未保存的手动修改";
}

byId("track-instrument").onchange = (event) => {
  const track = getSelectedTrack();
  if (!track || track.role === "drums") return;
  const instrument = event.target.value;
  if (instrument === instrumentByTrack(track)) return;
  stopPlayback();
  if (instrument === track.role) delete track.instrument;
  else track.instrument = instrument;
  markScoreDirty();
  renderScore();
  resetNoteSelection();
};

byId("add-track-form").onsubmit = (event) => {
  event.preventDefault();
  const role = byId("new-track-instrument").value;
  if (!current || !Object.hasOwn(instruments, role) || current.score.tracks.some((track) => track.role === role)) return;
  stopPlayback();
  current.score.tracks.push({ role, name: instruments[role].name, notes: [] });
  if (!current.plan.tracks.includes(role)) current.plan.tracks.push(role);
  current.trackRole = role;
  resetNoteSelection();
  markScoreDirty();
  renderScore();
};
function renderMusicProperties(error = "") {
  const plan = current?.plan;
  for (const [field, value] of Object.entries({ tempo: plan?.tempo, bars: plan?.bars, meter: plan?.meter.join("/") })) {
    const input = byId(`music-${field}`);
    input.disabled = !plan;
    input.value = value ?? "";
  }
  byId("music-status").textContent = error;
  byId("music-status").hidden = !error;
}

function ticksPerBar(meter, ppq) {
  return meter[0] * ppq * 4 / meter[1];
}

function revealTrack() {
  const notes = current.score.tracks.find((track) => track.role === current.trackRole)?.notes;
  if (!notes?.length) return;
  const highest = Math.max(...notes.map((note) => note.pitch));
  const key = byId("piano-labels").querySelector(`[data-pitch="${highest}"]`);
  if (key) byId("piano-roll-wrap").scrollTop = Math.max(0, key.offsetTop - key.offsetHeight);
}

function updateMusicProperty(field, input) {
  if (!current) return;
  if (!input.checkValidity() || !input.value) {
    renderMusicProperties(field === "tempo" ? "速度请输入 40–220 的整数。" : "小节数请输入 1–32 的整数。");
    return;
  }
  const value = field === "meter" ? input.value.split("/").map(Number) : input.valueAsNumber;
  const plan = { ...current.plan, [field]: value };
  if (field !== "tempo") {
    const length = ticksPerBar(plan.meter, current.score.ppq) * plan.bars;
    if (current.score.tracks.some((track) => track.notes.some((note) => note.tick + note.duration > length))) {
      renderMusicProperties("新长度放不下现有音符。请增加小节数，或先移动、缩短超出的音符。");
      return;
    }
    current.score.length_ticks = length;
  }
  stopPlayback();
  current.plan = plan;
  current.dirty = true;
  if (field !== "tempo") renderPianoFor(plan);
  byId("save-project").hidden = false;
  byId("status").textContent = "有未保存的手动修改";
  renderMusicProperties();
}
function renderPianoFor(plan) {
  const labels = byId("piano-labels"); labels.replaceChildren();
  // Include the full MIDI range so manually edited pitches remain visible.
  for (let pitch = 127; pitch >= 0; pitch--) {
    const key = document.createElement("button");
    key.type = "button";
    key.className = "piano-key";
    key.classList.toggle("black", [1, 3, 6, 8, 10].includes(pitch % 12));
    key.dataset.pitch = pitch;
    key.textContent = pitch % 12 === 0 ? `C${Math.floor(pitch / 12) - 1}` : "";
    key.title = `试听音符 ${pitch}`;
    key.onclick = () => previewPitch(pitch);
    labels.append(key);
  }
  const barTicks = ticksPerBar(plan.meter, current.score.ppq);
  const width = current.score.length_ticks / current.score.ppq * pixelsPerQuarter;
  byId("piano-roll").style.width = `${width + 1}px`;
  byId("piano-roll").style.height = "calc(128 * var(--pitch-row))";
  const ruler = byId("bar-ruler");
  ruler.style.width = `${width + 1}px`;
  ruler.setAttribute("aria-valuemax", current.score.length_ticks);
  const marks = byId("bar-marks");
  marks.replaceChildren();
  for (let tick = 0, bar = 1; tick < current.score.length_ticks; tick += barTicks, bar++) {
    const mark = document.createElement("span");
    mark.style.left = `${tick / current.score.ppq * pixelsPerQuarter}px`;
    mark.textContent = bar;
    marks.append(mark);
  }
  renderGrid(barTicks, plan.meter[1] === 8 ? current.score.ppq * 1.5 : current.score.ppq);
  setPlayhead(playheadTick);
}
function renderGrid(barTicks, beatTicks) {
  const grid = byId("grid-lines");
  grid.replaceChildren();
  const eighthTicks = current.score.ppq / 2;
  for (let tick = 0; tick <= current.score.length_ticks; tick += eighthTicks) {
    const line = document.createElement("span");
    line.className = "grid-line";
    if (tick % barTicks === 0) line.classList.add("bar");
    else if (tick % beatTicks === 0) line.classList.add("beat");
    line.style.left = `${tick / current.score.ppq * pixelsPerQuarter}px`;
    grid.append(line);
  }
}
function previewPitch(pitch) {
  const Audio = window.AudioContext || window.webkitAudioContext;
  if (!Audio) return;
  const context = new Audio();
  const instrument = instrumentByTrack(getSelectedTrack());
  const noise = instrument === "drums" ? drumNoise(context) : null;
  const source = scheduleNote(context, context.destination, instrument, { pitch, velocity: 95 }, context.currentTime + .01, .52, noise);
  source.addEventListener("ended", () => context.close().catch(() => {}), { once: true });
}

byId("piano-roll").ondblclick = (event) => {
  const track = getSelectedTrack();
  if (!track || event.target.closest(".note")) return;
  const { ppq, length_ticks: length } = current.score;
  const step = ppq / 2;
  const rect = byId("piano-roll").getBoundingClientRect();
  const rowHeight = byId("piano-labels").firstElementChild.offsetHeight;
  const rawTick = (event.clientX - rect.left) / pixelsPerQuarter * ppq;
  if (rawTick < 0 || rawTick >= length) return;
  const tick = Math.min(Math.round(rawTick / step), Math.ceil(length / step) - 1) * step;
  const pitch = Math.max(0, Math.min(127, 127 - Math.floor((event.clientY - rect.top) / rowHeight)));
  const ids = new Set(track.notes.map((note) => note.id));
  let index = track.notes.length + 1;
  while (ids.has(`${track.role}-${index}`)) index++;
  const note = { id: `${track.role}-${index}`, pitch, tick, duration: Math.min(step, length - tick), velocity: 80 };
  track.notes.push(note);
  markScoreDirty();
  renderScore();
  const element = byId("notes-layer").lastElementChild;
  inspectNote(track, note, element);
};
function renderNotes() {
  const role = current.trackRole || current.score.tracks[0]?.role; current.trackRole = role; const track = current.score.tracks.find((item) => item.role === role); const layer = byId("notes-layer"); layer.replaceChildren(); if (!track) return;
  for (const note of track.notes) { const element = document.createElement("div"); element.className = "note"; element.dataset.id = note.id; element.style.left = `${note.tick / current.score.ppq * pixelsPerQuarter}px`; positionPitch(element, note.pitch); element.style.width = `${Math.max(8, note.duration / current.score.ppq * pixelsPerQuarter)}px`; element.title = `${note.id} · 音高 ${note.pitch}`; element.onclick = (event) => { event.stopPropagation(); inspectNote(track, note, element); }; attachNoteDrag(element, track, note); attachResizeHandle(element, track, note, "left"); attachResizeHandle(element, track, note, "right"); layer.append(element); }
}
function positionPitch(element, pitch) {
  element.style.top = `calc(${127 - pitch} * var(--pitch-row) + 3px)`;
}

function resetNoteSelection() {
  byId("note-inspector").textContent = "未选中音符 · 双击空白处添加音符，拖动时吸附八分音符网格。";
  for (const input of document.querySelectorAll("[data-note-field]")) {
    input.disabled = true;
    input.value = "";
    input.onchange = null;
  }
}
function setNoteProperties(track, note) {
  document.querySelectorAll("[data-note-field]").forEach((input) => {
    input.disabled = false;
    input.value = note[input.dataset.noteField];
    input.onchange = () => {
      const field = input.dataset.noteField;
      const value = Number(input.value);
      if (!Number.isFinite(value)) return;
      note[field] = field === "tick" ? Math.max(0, Math.min(current.score.length_ticks - note.duration, Math.round(value))) : Math.round(value);
      if (field === "pitch") note.pitch = Math.max(0, Math.min(127, note.pitch));
      if (field === "duration") note.duration = Math.max(1, Math.min(current.score.length_ticks - note.tick, note.duration));
      if (field === "velocity") note.velocity = Math.max(1, Math.min(127, note.velocity));
      current.dirty = true;
      renderScore();
      setNoteProperties(track, note);
      byId("status").textContent = "有未保存的手动修改";
    };
  });
}
function syncNoteProperties(note) { document.querySelectorAll("[data-note-field]").forEach((input) => { input.value = note[input.dataset.noteField]; }); }
function attachNoteDrag(element, track, note) {
  element.onpointerdown = (event) => startNoteGesture(event, element, track, note);
}

function attachResizeHandle(element, track, note, side) {
  const handle = document.createElement("span");
  handle.className = `note-resize ${side}`;
  handle.title = side === "left" ? "调整开始位置" : "调整结束位置";
  handle.onpointerdown = (event) => {
    event.stopPropagation();
    startNoteGesture(event, element, track, note, side);
  };
  element.append(handle);
}

function startNoteGesture(event, element, track, note, side) {
  if (event.button !== 0 || !event.isPrimary) return;
  event.preventDefault();
  inspectNote(track, note, element);
  element.setPointerCapture(event.pointerId);

  const { tick, pitch, duration } = note;
  const { ppq, length_ticks: length } = current.score;
  const step = ppq / 2;
  const rowHeight = byId("piano-labels").firstElementChild.offsetHeight;
  const roll = byId("piano-roll");
  const origin = roll.getBoundingClientRect();
  const startX = event.clientX - origin.left;
  const startY = event.clientY - origin.top;
  const snap = (target, min, max, fallback) => {
    const first = Math.ceil(min / step);
    const last = Math.floor(max / step);
    if (first > last) return fallback;
    return Math.max(first, Math.min(last, Math.round(target / step))) * step;
  };

  const move = (pointer) => {
    if (pointer.pointerId !== event.pointerId) return;
    const rect = roll.getBoundingClientRect();
    const dx = pointer.clientX - rect.left - startX;
    const dy = pointer.clientY - rect.top - startY;
    const delta = dx / pixelsPerQuarter * ppq;
    const end = tick + duration;
    // Short generated notes can be extended without imposing an eighth-note minimum.
    if (side === "left") {
      note.tick = dx ? snap(tick + delta, 0, end - 1, tick) : tick;
      note.duration = end - note.tick;
    } else if (side === "right") {
      note.duration = dx ? snap(end + delta, tick + 1, length, end) - tick : duration;
    } else {
      note.tick = dx ? snap(tick + delta, 0, length - duration, tick) : tick;
      note.pitch = Math.max(0, Math.min(127, pitch - Math.round(dy / rowHeight)));
    }
    element.style.left = `${note.tick / ppq * pixelsPerQuarter}px`;
    element.style.width = `${Math.max(8, note.duration / ppq * pixelsPerQuarter)}px`;
    positionPitch(element, note.pitch);
    syncNoteProperties(note);
    if (note.tick !== tick || note.pitch !== pitch || note.duration !== duration) {
      current.dirty = true;
      byId("save-project").hidden = false;
      byId("status").textContent = "有未保存的手动修改";
    }
  };
  const finish = () => element.removeEventListener("pointermove", move);
  element.addEventListener("pointermove", move);
  element.addEventListener("lostpointercapture", finish, { once: true });
}
function inspectNote(track, note, element) {
  document.querySelectorAll(".note.selected").forEach((item) => item.classList.remove("selected")); element.classList.add("selected");
  const inspector = byId("note-inspector"); inspector.replaceChildren(); const label = document.createElement("strong"); label.textContent = note.id;
  setNoteProperties(track, note);
  const remove = document.createElement("button"); remove.className = "secondary"; remove.textContent = "删除"; remove.onclick = () => { track.notes = track.notes.filter((item) => item !== note); current.dirty = true; resetNoteSelection(); renderScore(); inspector.textContent = "音符已删除，保存后生效"; }; inspector.append(label, remove);
}
function selectTab(name) {
  document.querySelectorAll(".tab").forEach((tab) => tab.classList.toggle("active", tab.dataset.tab === name));
  document.querySelectorAll(".tab-panel").forEach((panel) => { panel.hidden = panel.id !== `tab-${name}`; });
  byId("remote-model-settings").setAttribute("aria-expanded", String(name === "settings"));
}

byId("collapse-sidebar").onclick = () => byId("app-shell").classList.add("collapsed"); byId("expand-sidebar").onclick = () => byId("app-shell").classList.remove("collapsed"); byId("new-project").onclick = () => createProject().catch((error) => byId("status").textContent = error.message);
document.querySelectorAll(".tab").forEach((tab) => tab.onclick = () => selectTab(tab.dataset.tab));
byId("edit-details").onclick = () => { byId("details-form").hidden = !byId("details-form").hidden; };
byId("details-form").onsubmit = async (event) => { event.preventDefault(); try { const result = await request(`/api/projects/${projectId}`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ title: byId("detail-title").value }) }); project = result.project; byId("project-title").textContent = project.title; byId("detail-title-value").textContent = project.title; byId("details-form").hidden = true; await loadProjects(projectId); } catch (error) { byId("status").textContent = error.message; } };
byId("remote-model-settings").onclick = () => { selectTab("settings"); loadRemoteModelSettings(); };
byId("remote-provider").onchange = applyRemoteDefaults;
byId("remote-base-url").oninput = updateRemoteKeyHint;
byId("remote-model-form").onsubmit = async (event) => {
  event.preventDefault();
  const button = byId("save-remote-model");
  if (button.disabled) return;
  button.disabled = true;
  const status = byId("settings-status");
  status.textContent = "正在保存…";
  try {
    const config = await request("/api/settings/remote-model", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        provider: byId("remote-provider").value,
        base_url: byId("remote-base-url").value,
        model: byId("remote-model").value,
        api_key: byId("remote-api-key").value,
        timeout: byId("remote-timeout").valueAsNumber,
        max_tokens: byId("remote-max-tokens").valueAsNumber,
        context_limit: byId("remote-context-limit").valueAsNumber,
      }),
    });
    showRemoteModelConfig(config);
    status.textContent = "配置已保存";
  } catch (error) {
    status.textContent = `保存失败：${error.message}`;
  } finally {
    button.disabled = false;
  }
};
byId("save-project").onclick = async () => { if (!current || !current.dirty) return; byId("save-project").disabled = true; try { const result = await post(`/api/projects/${projectId}/manual`, { plan: current.plan, score: current.score }); current = { plan: result.plan, score: result.score, version: result.version, dirty: false }; await openProject(projectId); byId("status").textContent = `已保存版本 ${result.version}`; } catch (error) { byId("status").textContent = `保存失败：${error.message}`; } finally { byId("save-project").disabled = false; } };
byId("chat-session").onchange = (event) => openSession(event.target.value);
byId("new-session").onclick = async () => {
  const id = projectId;
  const title = window.prompt("新会话名称（留空自动命名）", "");
  if (title === null) return;
  try {
    const { session } = await post(`/api/projects/${id}/sessions`, { title });
    if (projectId !== id) return;
    sessions.push(session);
    await openSession(session.id);
    renderSessions();
    byId("prompt").focus();
  } catch (error) {
    if (projectId === id) byId("chat-status").textContent = error.message;
  }
};
byId("rename-session").onclick = async () => {
  const id = projectId;
  const selected = sessions.find((session) => session.id === sessionId);
  if (!selected) return;
  const title = window.prompt("会话名称", selected.title);
  if (title === null) return;
  try {
    const { session } = await request(`/api/projects/${id}/sessions/${selected.id}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title }),
    });
    if (projectId !== id) return;
    sessions = sessions.map((item) => item.id === session.id ? session : item);
    renderSessions();
  } catch (error) {
    if (projectId === id && sessionId === selected.id) byId("chat-status").textContent = error.message;
  }
};
byId("prompt").oninput = (event) => {
  if (sessionId) drafts.set(sessionId, event.target.value);
};
byId("prompt").onkeydown = (event) => {
  if (event.key !== "Enter" || event.shiftKey || event.isComposing || event.keyCode === 229) return;
  event.preventDefault();
  if (!event.repeat && !byId("generate").disabled && event.target.value.trim()) {
    byId("composer").requestSubmit();
  }
};
byId("composer").onsubmit = async (event) => {
  event.preventDefault();
  const button = byId("generate");
  const prompt = byId("prompt");
  const status = byId("chat-status");
  const id = projectId;
  const selected = sessionId;
  const text = prompt.value.trim();
  if (button.disabled || !id || !selected || !text) return;
  if (current?.dirty) {
    status.textContent = "请先保存 MIDI 修改，再继续对话。";
    return;
  }
  pendingProjects.add(id);
  updateChatControls();
  status.textContent = "助手正在处理…";
  try {
    const result = await post(`/api/projects/${id}/messages`, { text, session_id: selected });
    if (drafts.get(selected)?.trim() === text) drafts.delete(selected);
    if (projectId !== id) return;
    if (sessionId === selected && prompt.value.trim() === text) prompt.value = "";
    if (result.type === "question") {
      if (sessionId === selected) await openSession(selected);
    } else {
      await openProject(id, { preserveDraft: true });
    }
    if (projectId === id && sessionId === selected) {
      status.textContent = result.type === "question" ? "等待你的确认" : `已生成版本 ${result.version}`;
    }
  } catch (error) {
    if (projectId === id && sessionId === selected) status.textContent = `生成失败：${error.message}`;
  } finally {
    pendingProjects.delete(id);
    if (projectId === id) {
      if (status.textContent === "助手正在处理项目中的请求…") status.textContent = "";
      updateChatControls();
    }
  }
};

function resetTimeline() {
  timelineDrag = null;
  const wrap = byId("piano-roll-wrap");
  const ruler = byId("bar-ruler");
  wrap.classList.toggle("has-score", !!current);
  wrap.scrollLeft = 0;
  ruler.tabIndex = current ? 0 : -1;
  ruler.setAttribute("aria-disabled", String(!current));
  ruler.setAttribute("aria-valuemax", current?.score.length_ticks ?? 0);
  byId("play").disabled = !current;
  setPlayhead(0);
}

function setPlayhead(tick) {
  playheadTick = Math.max(0, Math.min(tick, current?.score.length_ticks ?? 0));
  const x = playheadTick / (current?.score.ppq ?? 1) * pixelsPerQuarter;
  byId("piano-roll-wrap").style.setProperty("--playhead-x", `${x}px`);
  byId("bar-ruler").setAttribute("aria-valuenow", Math.round(playheadTick));
}

function revealPlayhead() {
  const wrap = byId("piano-roll-wrap");
  const keyboard = byId("piano-labels").offsetWidth;
  const x = playheadTick / current.score.ppq * pixelsPerQuarter;
  const visibleWidth = wrap.clientWidth - keyboard;
  if (visibleWidth <= 0) return;
  if (x < wrap.scrollLeft) wrap.scrollLeft = x;
  else if (x >= wrap.scrollLeft + visibleWidth - 1) wrap.scrollLeft = x;
}

function seekFromPointer(event) {
  const x = event.clientX - byId("bar-ruler").getBoundingClientRect().left;
  setPlayhead(Math.round(x / pixelsPerQuarter * current.score.ppq));
}

const ruler = byId("bar-ruler");
ruler.onpointerdown = (event) => {
  if (!current || !event.isPrimary || event.button !== 0) return;
  ruler.focus({ preventScroll: true });
  ruler.setPointerCapture(event.pointerId);
  timelineDrag = { pointerId: event.pointerId, resume: !!playback };
  stopPlayback();
  seekFromPointer(event);
};
ruler.onpointermove = (event) => {
  if (timelineDrag?.pointerId === event.pointerId) seekFromPointer(event);
};
ruler.onpointerup = (event) => {
  if (timelineDrag?.pointerId !== event.pointerId) return;
  seekFromPointer(event);
  const { resume } = timelineDrag;
  timelineDrag = null;
  if (resume) startPlayback();
};
ruler.onlostpointercapture = (event) => {
  if (timelineDrag?.pointerId === event.pointerId) timelineDrag = null;
};
ruler.onkeydown = (event) => {
  if (!current || timelineDrag) return;
  const step = current.score.ppq / 2;
  const positions = {
    ArrowLeft: playheadTick - step, ArrowDown: playheadTick - step,
    ArrowRight: playheadTick + step, ArrowUp: playheadTick + step,
    Home: 0, End: current.score.length_ticks,
  };
  const tick = positions[event.key];
  if (typeof tick !== "number") return;
  event.preventDefault();
  const resume = !!playback;
  stopPlayback();
  setPlayhead(Math.round(tick));
  revealPlayhead();
  if (resume) startPlayback();
};

function playbackTick(state) {
  const elapsed = Math.max(0, state.context.currentTime - state.startTime);
  return state.startTick + elapsed / state.secondsPerTick;
}

function stopPlayback(text = "") {
  if (playback) {
    const state = playback;
    playback = null;
    cancelAnimationFrame(state.frame);
    if (state.startTime !== undefined) setPlayhead(playbackTick(state));
    state.context.close().catch(() => {});
  }
  byId("play").disabled = !current;
  byId("stop").disabled = true;
  byId("playback-status").textContent = text;
}

function drumNoise(context) {
  const buffer = context.createBuffer(1, context.sampleRate / 2, context.sampleRate);
  const samples = buffer.getChannelData(0);
  for (let i = 0; i < samples.length; i++) samples[i] = Math.random() * 2 - 1;
  return buffer;
}

const waveCache = new WeakMap();

function scheduleNote(context, output, instrument, note, start, duration, noise) {
  const sound = instruments[instrument] ?? instruments.piano;
  const gain = context.createGain();
  const drum = instrument === "drums";
  const useNoise = drum && note.pitch !== 36;
  const source = useNoise ? context.createBufferSource() : context.createOscillator();
  const end = start + duration;
  if (useNoise) {
    source.buffer = noise;
  } else {
    source.type = drum ? "sine" : sound.wave;
    if (sound.harmonics) {
      if (!waveCache.has(context)) waveCache.set(context, new Map());
      const waves = waveCache.get(context);
      if (!waves.has(instrument)) {
        const harmonics = Float32Array.of(0, ...sound.harmonics);
        waves.set(instrument, context.createPeriodicWave(new Float32Array(harmonics.length), harmonics));
      }
      source.setPeriodicWave(waves.get(instrument));
    }
    source.frequency.value = drum ? 145 : 440 * 2 ** ((note.pitch - 69) / 12);
    if (sound.vibrato) {
      const vibrato = context.createOscillator();
      const depth = context.createGain();
      vibrato.frequency.value = 5;
      depth.gain.value = sound.vibrato;
      vibrato.connect(depth).connect(source.detune);
      vibrato.start(start);
      vibrato.stop(end);
    }
  }
  if (sound.cutoff) {
    const filter = context.createBiquadFilter();
    filter.frequency.value = sound.cutoff;
    source.connect(filter).connect(gain);
  } else {
    source.connect(gain);
  }
  gain.connect(output);
  const peak = note.velocity / 800;
  const attack = Math.min(sound.attack ?? .01, duration / 2);
  gain.gain.setValueAtTime(.001, start);
  gain.gain.exponentialRampToValueAtTime(peak, start + attack);
  if (sound.decay && start + attack + sound.decay < end) {
    gain.gain.exponentialRampToValueAtTime(Math.max(.001, peak * .12), start + attack + sound.decay);
  }
  gain.gain.exponentialRampToValueAtTime(.001, end);
  source.start(start);
  source.stop(end);
  return source;
}

async function startPlayback() {
  if (!current || playback || timelineDrag) return;
  const status = byId("playback-status");
  const { plan, score } = current;
  const startTick = playheadTick;
  if (startTick >= score.length_ticks) {
    status.textContent = "已到曲尾，请在时间轴上选择试听位置";
    return;
  }
  const Audio = window.AudioContext || window.webkitAudioContext;
  if (!Audio) {
    status.textContent = "当前浏览器不支持试听";
    return;
  }
  let state;
  try {
    const context = new Audio();
    const secondsPerTick = 60 / plan.tempo / score.ppq;
    state = playback = { context, startTick, secondsPerTick };
    byId("play").disabled = true;
    byId("stop").disabled = false;
    status.textContent = "正在准备试听…";
    await context.resume();
    if (playback !== state) return;

    const master = context.createGain();
    master.connect(context.destination);
    const noise = score.tracks.some((track) => track.role === "drums") ? drumNoise(context) : null;
    const startTime = state.startTime = context.currentTime + .08;
    for (const track of score.tracks) {
      for (const note of track.notes) {
        const endTick = note.tick + note.duration;
        if (endTick <= startTick) continue;
        const noteStart = Math.max(note.tick, startTick);
        scheduleNote(context, master, instrumentByTrack(track), note,
          startTime + (noteStart - startTick) * secondsPerTick,
          (endTick - noteStart) * secondsPerTick, noise);
      }
    }
    status.textContent = "正在试听";
    const animate = () => {
      if (playback !== state) return;
      const tick = playbackTick(state);
      if (tick >= score.length_ticks) {
        stopPlayback("试听结束");
        setPlayhead(startTick);
        revealPlayhead();
        return;
      }
      setPlayhead(tick);
      revealPlayhead();
      state.frame = requestAnimationFrame(animate);
    };
    animate();
  } catch {
    if (playback === state || !state) stopPlayback("无法开始试听");
  }
}

byId("play").onclick = startPlayback;
byId("stop").onclick = () => stopPlayback("已停止");

document.addEventListener("keydown", (event) => {
  if (event.key !== " " || event.defaultPrevented || event.isComposing || event.keyCode === 229) return;
  if (event.ctrlKey || event.altKey || event.metaKey || event.shiftKey) return;
  if (!current || timelineDrag || byId("tab-editor").hidden) return;

  const target = event.target;
  if (target instanceof HTMLElement) {
    if (target.isContentEditable || target.closest("input, textarea, select")) return;
    const button = target.closest("button");
    if (button && !button.matches("#play, #stop") && button.matches(":focus-visible")) return;
  }

  event.preventDefault();
  if (event.repeat) return;
  if (playback) stopPlayback("已停止");
  else startPlayback();
});

for (const field of ["tempo", "bars", "meter"]) {
  byId(`music-${field}`).onchange = (event) => updateMusicProperty(field, event.target);
}
loadRemoteModelSettings();
loadProjects().catch((error) => byId("status").textContent = error.message);
