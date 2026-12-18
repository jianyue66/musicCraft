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
const isVocalTrack = (track) => instrumentByTrack(track) === "vocal";
const getSelectedTrack = () => current?.score.tracks.find((track) => track.role === current.trackRole);
const maxPitchedTracks = 15;
let voiceBanks = [];
const basePixelsPerQuarter = 60;
const basePitchRow = 22;
let zoom = 1;
let pixelsPerQuarter = basePixelsPerQuarter;
let projectId;
let current;
let project;
let playback;
let playheadTick = 0;
let timelineDrag;
let projectLoad = 0;
let versionLoad = 0;
let conversationLoad = 0;
let sessions = [];
let sessionId;
let conversationReady = false;
let deletingProject = false;
let savingScore = false;
let timelineMode = "point";
let selectedRange;
let rangeAnchor;
let rangeCursor;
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

function confirmDiscardEdits() {
  return !current?.dirty || window.confirm("当前乐谱有未保存的修改。放弃修改并继续？");
}

function warnUnsavedEdits(event) {
  event.preventDefault();
  event.returnValue = true;
}

async function request(path, options = {}) {
  const response = await fetch(path, options);
  let body;
  try {
    body = await response.json();
  } catch (error) {
    if (options.method === "DELETE" && response.status === 501) {
      throw new Error("当前服务不支持删除项目，请重启 musicCraft 服务后刷新页面。");
    }
    if (response.ok) throw error;
    throw new Error(`请求失败（HTTP ${response.status}）。`);
  }
  if (!response.ok) {
    const error = new Error(body?.error || `请求失败（HTTP ${response.status}）。`);
    if (response.status === 409) error.latestVersion = body?.latest_version;
    throw error;
  }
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

async function loadProjects(selected, options) {
  const { projects } = await request("/api/projects");
  const list = byId("project-list");
  list.replaceChildren(...projects.map((item) => {
    const button = document.createElement("button");
    button.className = "project-item";
    button.dataset.projectId = item.id;
    button.textContent = item.title; button.title = item.title;
    button.onclick = () => {
      openProject(item.id).catch((error) => { byId("status").textContent = error.message; });
    };
    return button;
  }));
  const next = projects.find((item) => item.id === (selected ?? projectId)) ?? projects[0];
  await openProject(next?.id, options);
}
async function createProject() {
  const title = window.prompt("项目名称", "我的 MIDI 项目");
  if (title === null || !confirmDiscardEdits()) return;
  const discard = { draft: current, revision: current?.editRevision };
  const result = await post("/api/projects", { title });
  await loadProjects(result.project.id, { discard });
}
async function importMidi(file) {
  const discard = { draft: current, revision: current?.editRevision };
  const title = file.name.replace(/\.midi?$/i, "").trim().slice(0, 100);
  const params = new URLSearchParams({ title });
  const { project: imported } = await request(`/api/projects/import-midi?${params}`, {
    method: "POST", headers: { "Content-Type": "audio/midi" }, body: file,
  });
  await loadProjects(imported.id, { discard });
  if (projectId === imported.id) {
    selectTab("editor");
    byId("status").textContent = "已导入 MIDI · 版本 1";
  }
}
async function openProject(id, { preserveDraft = false, discard } = {}) {
  const sameProject = projectId === id;
  const revision = current?.editRevision;
  const discardConfirmed = discard?.draft === current && discard?.revision === revision;
  if (!(preserveDraft && sameProject) && !discardConfirmed && !confirmDiscardEdits()) return;
  const load = ++projectLoad;
  const versionRequest = ++versionLoad;
  byId("project-list").querySelectorAll(".project-item").forEach((button) => {
    button.classList.toggle("active", button.dataset.projectId === id);
  });
  if (!sameProject || !id) {
    projectId = id;
    project = undefined;
    sessionId = undefined;
    sessions = [];
    conversationReady = false;
    ++conversationLoad;
    byId("prompt").value = "";
    byId("chat-status").textContent = "";
    byId("status").textContent = "";
    byId("project-title").textContent = id ? "正在读取项目…" : "选择一个项目";
    byId("versions").replaceChildren();
    byId("details-form").hidden = true;
    renderDetails();
    renderSessions();
    renderConversation([], id ? "正在读取项目…" : "请先在左侧新建项目或导入 MIDI。");
    clearEditor();
  }
  if (!id) return;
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
  if (versionRequest === versionLoad && !(sameProject && current?.dirty && (preserveDraft || current.editRevision !== revision))) {
    try {
      if (detail.latest_version) showVersion(detail.latest_version);
      else clearEditor();
    } catch (error) {
      byId("status").textContent = error.message;
    }
  }
  renderDetails(detail);
  if (!byId("project-tabs").hidden) selectTab("editor");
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
  byId("remote-max-tokens").disabled = config.max_tokens_locked;
  byId("remote-max-tokens-hint").textContent = config.max_tokens_locked
    ? "此值由环境变量 DEEPSEEK_MAX_TOKENS 设置。" : "限制模型单次生成的最大输出长度。";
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
  const view = document.createElement("button"); view.className = "secondary"; view.textContent = "打开";
  view.onclick = async () => {
    const id = projectId;
    const load = ++versionLoad;
    try {
      const saved = await request(`/api/projects/${id}/versions/${version.version_no}`);
      if (load !== versionLoad || !confirmDiscardEdits()) return;
      selectTab("editor");
      showVersion(saved);
    } catch (error) {
      if (load === versionLoad) byId("status").textContent = error.message;
    }
  };
  item.append(title, view); return item;
}
function renderDetails(detail) {
  byId("detail-title-value").textContent = detail?.project.title ?? "—";
  byId("detail-created").textContent = detail ? new Date(detail.project.created_at).toLocaleString() : "—";
  byId("detail-updated").textContent = detail ? new Date(detail.project.updated_at).toLocaleString() : "—";
  byId("detail-versions").textContent = detail?.versions.length ?? 0;
  byId("detail-title").value = detail?.project.title ?? "";
  byId("edit-details").disabled = !detail;
  byId("delete-project").disabled = !detail || deletingProject;
}
function clearEditor() {
  current = null;
  zoom = 1;
  pixelsPerQuarter = basePixelsPerQuarter;
  clearTrackDrag();
  stopPlayback();
  resetTimeline();
  for (const id of ["track-list", "notes-layer", "piano-labels", "bar-marks", "grid-lines"]) byId(id).replaceChildren();
  byId("download").removeAttribute("href");
  byId("download").setAttribute("aria-disabled", "true");
  resetNoteSelection();
  updateSaveButton();
  if (project) renderTrackPlaceholder("点击上方「新增」开始编辑。");
  renderMusicProperties();
  renderTrackControls();
}
function showVersion(version) {
  if (version.score.ppq !== 480 || version.score.length_ticks !== ticksPerBar(version.plan.meter, 480) * version.plan.bars) {
    throw new Error("此版本的乐谱刻度或长度无效，请打开其他版本。");
  }
  stopPlayback();
  resetNoteSelection();
  current = { plan: structuredClone(version.plan), score: structuredClone(version.score), version: version.version_no, dirty: false, trackRole: version.score.tracks[0]?.role };
  resetTimeline();
  setDownloadVersion(version.version_no, version.score);
  renderScore();
  revealTrack();
}

function setDownloadVersion(version, score) {
  const download = byId("download");
  download.href = `/api/projects/${projectId}/versions/${version}/midi`;
  download.download = midiFilename(version);
  download.removeAttribute("aria-disabled");
  const overlaps = score.tracks.some((track) => {
    const ends = new Map();
    return [...track.notes].sort((a, b) => a.tick - b.tick).some((note) => {
      if (note.tick < (ends.get(note.pitch) ?? 0)) return true;
      ends.set(note.pitch, note.tick + note.duration);
      return false;
    });
  });
  download.onclick = overlaps ? (event) => {
    if (!window.confirm("此版本有同轨、同音高的重叠音符。MIDI 不能可靠保留各自的时长。仍要下载吗？")) event.preventDefault();
  } : null;
}
function renderScore() {
  if (!current) return;
  if (!getSelectedTrack()) current.trackRole = current.score.tracks[0]?.role;
  renderTrackCards();
  renderPianoFor(current.plan);
  renderNotes();
  updateSaveButton();
  byId("status").textContent = current.dirty ? "有未保存的手动修改" : `版本 ${current.version}`;
  renderMusicProperties();
  renderTrackControls();
}

const trackList = byId("track-list");
let trackDrag;

function moveTrack(track, index) {
  const tracks = current.score.tracks;
  const from = tracks.indexOf(track);
  if (from < 0 || index < 0 || index >= tracks.length || index === from) return;
  tracks.splice(from, 1);
  tracks.splice(index, 0, track);
  current.plan.tracks = tracks.map((item) => item.role);
  markScoreDirty();
  renderTrackCards();
  return trackList.children[index];
}

function clearTrackDrag() {
  const drag = trackDrag;
  trackDrag = undefined;
  if (!drag) return;
  drag.source.classList.remove("dragging");
  drag.target?.removeAttribute("data-drop-side");
  if (drag.source.hasPointerCapture(drag.pointerId)) drag.source.releasePointerCapture(drag.pointerId);
}

function trackDropPlacement(event) {
  const card = document.elementFromPoint(event.clientX, event.clientY)?.closest(".track-card");
  if (card?.parentElement !== trackList) return;
  const index = Array.from(trackList.children).indexOf(card);
  const bounds = card.getBoundingClientRect();
  const horizontal = getComputedStyle(trackList).flexDirection === "row";
  const after = horizontal ? event.clientX >= bounds.left + bounds.width / 2
    : event.clientY >= bounds.top + bounds.height / 2;
  const slot = index + Number(after);
  return { card, after, index: slot - Number(trackDrag.index < slot) };
}

document.addEventListener("pointermove", (event) => {
  const drag = trackDrag;
  if (!drag || event.pointerId !== drag.pointerId) return;
  if (!drag.active) {
    if (Math.hypot(event.clientX - drag.x, event.clientY - drag.y) < 5) return;
    drag.active = true;
    drag.source.setPointerCapture(event.pointerId);
    drag.source.classList.add("dragging");
  }
  const placement = trackDropPlacement(event);
  drag.target?.removeAttribute("data-drop-side");
  drag.target = placement?.card;
  if (placement && placement.index !== drag.index) {
    drag.target.dataset.dropSide = placement.after ? "after" : "before";
  }
});
document.addEventListener("pointerup", (event) => {
  const drag = trackDrag;
  if (!drag || event.pointerId !== drag.pointerId) return;
  const placement = drag.active ? trackDropPlacement(event) : undefined;
  if (drag.active) drag.source.dataset.suppressClick = "true";
  clearTrackDrag();
  if (placement) moveTrack(drag.track, placement.index);
});
document.addEventListener("pointercancel", (event) => {
  if (trackDrag?.pointerId === event.pointerId) clearTrackDrag();
});
window.addEventListener("blur", clearTrackDrag);

function renderTrackCards() {
  clearTrackDrag();
  const tracks = current.score.tracks;
  const drumTrack = tracks.find((track) => instrumentByTrack(track) === "drums");
  const pitchedCount = tracks.length - Number(!!drumTrack);
  const cards = tracks.map((track, index) => {
    const card = document.createElement("div");
    const active = track.role === current.trackRole;
    card.className = active ? "track-card active" : "track-card";
    const button = document.createElement("button");
    button.type = "button";
    button.className = "track-button";
    button.setAttribute("aria-pressed", String(active));
    button.title = track.name;
    if (tracks.length > 1) button.classList.add("track-drag-handle");
    button.onpointerdown = (event) => {
      if (!event.isPrimary || event.button !== 0 || tracks.length < 2 || trackDrag) return;
      trackDrag = { track, index, source: card, pointerId: event.pointerId, x: event.clientX, y: event.clientY };
    };
    card.onlostpointercapture = (event) => {
      if (trackDrag?.source === card && trackDrag.pointerId === event.pointerId) clearTrackDrag();
    };
    const instrument = instrumentByTrack(track);
    const swatch = document.createElement("span");
    swatch.className = `track-swatch ${instrument}`;
    const name = document.createElement("span");
    name.className = "track-name";
    name.textContent = track.name;
    const count = document.createElement("small");
    count.textContent = `${track.notes.length} 音符`;
    button.append(swatch, name, count);
    button.onclick = () => {
      if (current.trackRole === track.role) return;
      current.trackRole = track.role;
      resetNoteSelection();
      renderScore();
      revealTrack();
      byId("track-list").children[index].querySelector(".track-button").focus({ preventScroll: true });
    };

    const nameField = document.createElement("label");
    nameField.textContent = "名称";
    const nameInput = document.createElement("input");
    nameInput.type = "text";
    nameInput.maxLength = 100;
    nameInput.value = track.name;
    nameInput.onchange = () => {
      const value = nameInput.value.replace(/[\u0000-\u001f\u007f]/g, " ").trim();
      if (value && value !== track.name) {
        track.name = value;
        name.textContent = value;
        button.title = value;
        markScoreDirty();
      }
      nameInput.value = track.name;
    };
    nameInput.onkeydown = (event) => {
      if (event.isComposing) return;
      if (event.key === "Escape") nameInput.value = track.name;
      if (["Enter", "Escape"].includes(event.key)) {
        event.preventDefault();
        nameInput.blur();
      }
    };
    nameField.append(nameInput);

    const muteButton = document.createElement("button");
    muteButton.type = "button";
    muteButton.className = "track-mute";
    muteButton.textContent = track.muted ? "取消静音" : "静音";
    muteButton.title = track.muted ? "取消静音" : "试听时静音此轨道";
    muteButton.setAttribute("aria-pressed", String(!!track.muted));
    muteButton.onclick = (event) => {
      event.stopPropagation();
      stopPlayback();
      track.muted = !track.muted;
      markScoreDirty();
      renderScore();
      trackList.children[index].querySelector(".track-mute").focus({ preventScroll: true });
    };
    const toolbar = document.createElement("div");
    toolbar.className = "track-card-toolbar";
    toolbar.setAttribute("role", "group");
    toolbar.setAttribute("aria-label", "音轨卡片工具栏");
    toolbar.append(muteButton);
    for (const [offset, label, icon, direction] of [[-1, "上移", "↑", "up"], [1, "下移", "↓", "down"]]) {
      const moveButton = document.createElement("button");
      const selector = `.track-move-${direction}`;
      moveButton.type = "button";
      moveButton.className = `track-move-${direction}`;
      moveButton.textContent = icon;
      moveButton.title = label;
      moveButton.setAttribute("aria-label", label);
      moveButton.disabled = index + offset < 0 || index + offset >= tracks.length;
      moveButton.onclick = () => {
        const moved = moveTrack(track, index + offset);
        if (!moved) return;
        const next = moved.querySelector(selector);
        (next.disabled ? moved.querySelector(".track-button") : next).focus({ preventScroll: true });
        moved.scrollIntoView({ block: "nearest", inline: "nearest" });
      };
      toolbar.append(moveButton);
    }

    const instrumentField = document.createElement("label");
    instrumentField.textContent = "乐器";
    const select = document.createElement("select");
    for (const [id, sound] of Object.entries(instruments)) {
      const option = new Option(sound.name, id);
      if (id !== instrument) {
        option.disabled = id === "drums" ? !!drumTrack : instrument === "drums" && pitchedCount >= maxPitchedTracks;
      }
      select.add(option);
    }
    const vocalOption = new Option("人声", "vocal");
    vocalOption.disabled = instrument === "drums" && pitchedCount >= maxPitchedTracks;
    select.add(vocalOption);
    select.value = instrument;
    select.onchange = () => {
      stopPlayback();
      track.instrument = select.value;
      markScoreDirty();
      resetNoteSelection();
      renderScore();
      byId("track-list").children[index].querySelector("select").focus({ preventScroll: true });
    };
    instrumentField.append(select);
    card.append(button, toolbar, nameField, instrumentField);
    if (isVocalTrack(track)) card.append(...voiceTrackFields(track));
    card.addEventListener("pointerdown", () => { delete card.dataset.suppressClick; }, { capture: true });
    card.onclick = (event) => {
      if (card.dataset.suppressClick && event.target === card) {
        delete card.dataset.suppressClick;
        return;
      }
      if (event.target.closest("button, label")) return;
      button.click();
    };
    return card;
  });
  trackList.replaceChildren(...cards);
  if (!cards.length) renderTrackPlaceholder("没有轨道，点击上方「新增」。");
}

function renderTrackControls() {
  const full = current?.score.tracks.length >= maxPitchedTracks + 1;
  byId("add-track").disabled = !project || full;
  byId("add-track").title = full ? "最多 15 条旋律轨道和 1 条鼓组轨道" : "新增一条空轨道";
  byId("remove-track").disabled = !getSelectedTrack();
  byId("play").disabled = !!playback || !hasPlayableNotes();
}

function renderTrackPlaceholder(text) {
  const hint = document.createElement("p");
  hint.className = "track-placeholder";
  hint.textContent = text;
  byId("track-list").replaceChildren(hint);
}

function updateSaveButton() {
  byId("save-project").disabled = !current?.dirty || savingScore || deletingProject;
  if (current?.dirty) window.addEventListener("beforeunload", warnUnsavedEdits);
  else window.removeEventListener("beforeunload", warnUnsavedEdits);
}

function markScoreDirty() {
  current.dirty = true;
  current.editRevision = (current.editRevision ?? 0) + 1;
  updateSaveButton();
  byId("status").textContent = "有未保存的手动修改";
}

function addTrack() {
  if (byId("add-track").disabled) return;
  if (!current) {
    current = {
      plan: { tempo: 90, key: "C", mode: "major", meter: [4, 4], bars: 8, style: "pop", tracks: [], warnings: [] },
      score: { ppq: 480, length_ticks: 8 * 4 * 480, tracks: [] },
    };
    resetTimeline();
  }
  stopPlayback();
  const tracks = current.score.tracks;
  let number = 1;
  while (tracks.some((track) => track.role === `track-${number}` || track.name === `轨道 ${number}`)) number++;
  const role = `track-${number}`;
  const pitchedCount = tracks.filter((track) => instrumentByTrack(track) !== "drums").length;
  const instrument = pitchedCount < maxPitchedTracks ? "piano" : "drums";
  const track = { role, name: `轨道 ${number}`, instrument, muted: false, notes: [] };
  tracks.unshift(track);
  current.plan.tracks = tracks.map((track) => track.role);
  current.trackRole = role;
  resetNoteSelection();
  markScoreDirty();
  renderScore();
  const card = trackList.firstElementChild;
  card.scrollIntoView({ block: "nearest", inline: "nearest" });
  card.querySelector("input").focus({ preventScroll: true });
}
byId("add-track").onclick = () => addTrack();

byId("remove-track").onclick = () => {
  const track = getSelectedTrack();
  if (!track) return;
  if (track.notes.length && !window.confirm(`删除轨道「${track.name}」及其中的 ${track.notes.length} 个音符？`)) return;
  stopPlayback();
  const tracks = current.score.tracks;
  const index = tracks.indexOf(track);
  tracks.splice(index, 1);
  current.plan.tracks = tracks.map((item) => item.role);
  current.trackRole = (tracks[index] ?? tracks[index - 1])?.role;
  resetNoteSelection();
  markScoreDirty();
  renderScore();
  revealTrack();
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
  const warnings = byId("score-warnings");
  warnings.replaceChildren(...(Array.isArray(plan?.warnings) ? plan.warnings.map(listItem) : []));
  warnings.hidden = !warnings.childElementCount;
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
    clearTimelineRange();
  }
  stopPlayback();
  current.plan = plan;
  if (field !== "tempo") renderPianoFor(plan);
  markScoreDirty();
  renderMusicProperties();
}
function renderPianoFor(plan) {
  const layout = byId("piano-roll-wrap");
  layout.style.setProperty("--pitch-row", `${basePitchRow * zoom}px`);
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
  renderTimelineSelection();
}

byId("piano-roll-wrap").addEventListener("wheel", (event) => {
  if (!event.ctrlKey || !current || !event.deltaY) return;
  event.preventDefault();
  const nextZoom = Math.max(.5, Math.min(3, zoom * (event.deltaY < 0 ? 1.1 : 1 / 1.1)));
  if (nextZoom === zoom) return;
  const wrap = byId("piano-roll-wrap");
  const rect = wrap.getBoundingClientRect();
  const keyboardWidth = byId("piano-labels").offsetWidth;
  const rulerHeight = byId("bar-ruler").offsetHeight;
  const x = Math.max(0, event.clientX - rect.left - wrap.clientLeft - keyboardWidth);
  const y = Math.max(0, event.clientY - rect.top - wrap.clientTop - rulerHeight);
  const anchorX = wrap.scrollLeft + x;
  const anchorY = wrap.scrollTop + y;
  const selected = byId("notes-layer").querySelector(".note.selected")?.dataset.id;
  const ratio = nextZoom / zoom;
  zoom = nextZoom;
  pixelsPerQuarter = basePixelsPerQuarter * zoom;
  renderPianoFor(current.plan);
  renderNotes();
  if (selected !== undefined) {
    [...byId("notes-layer").children].find((element) => element.dataset.id === selected)?.classList.add("selected");
  }
  wrap.scrollLeft = Math.max(0, anchorX * ratio - x);
  wrap.scrollTop = Math.max(0, anchorY * ratio - y);
}, { passive: false });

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
async function previewPitch(pitch) {
  const Audio = window.AudioContext || window.webkitAudioContext;
  if (!Audio) return;
  const context = new Audio();
  const instrument = instrumentByTrack(getSelectedTrack());
  if (instrument === "vocal") {
    const track = getSelectedTrack();
    try {
      await context.resume();
      const manifest = await voiceManifest(track.voice_bank);
      const alias = voiceSampleAlias(manifest, "");
      if (!alias) throw new Error("请先为人声轨选择音源。");
      const sample = await loadVoiceSample(context, manifest, alias);
      const source = scheduleVocal(context, context.destination, track, { pitch, velocity: 95 }, sample, context.currentTime + .05, 0, .5);
      if (!source) throw new Error("此样本的可用区间太短。");
      source.addEventListener("ended", () => context.close().catch(() => {}), { once: true });
    } catch (error) {
      byId("playback-status").textContent = error.message;
      context.close().catch(() => {});
    }
    return;
  }
  const noise = instrument === "drums" ? drumNoise(context) : null;
  const source = scheduleNote(context, context.destination, instrument, { pitch, velocity: 95 }, context.currentTime + .01, .52, noise);
  source.addEventListener("ended", () => context.close().catch(() => {}), { once: true });
}

byId("piano-roll").ondblclick = (event) => {
  const track = getSelectedTrack();
  if (!track || event.target.closest(".note")) return;
  if (track.notes.length >= 4096) {
    byId("status").textContent = "每轨最多支持 4096 个音符。";
    return;
  }
  const { ppq, length_ticks: length } = current.score;
  const step = ppq / 2;
  const rect = byId("piano-roll").getBoundingClientRect();
  const rowHeight = basePitchRow * zoom;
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
  const track = getSelectedTrack();
  const layer = byId("notes-layer");
  layer.replaceChildren();
  if (!track) return;
  for (const note of track.notes) {
    const element = document.createElement("div");
    element.className = "note";
    element.dataset.id = note.id;
    element.style.left = `${note.tick / current.score.ppq * pixelsPerQuarter}px`;
    positionPitch(element, note.pitch);
    element.style.width = `${Math.max(8, note.duration / current.score.ppq * pixelsPerQuarter)}px`;
    element.title = `${note.id} · 音高 ${note.pitch}`;
    if (isVocalTrack(track)) renderVocalNoteLabel(element, note);
    element.onclick = (event) => {
      event.stopPropagation();
      inspectNote(track, note, element);
    };
    attachNoteDrag(element, track, note);
    attachResizeHandle(element, track, note, "left");
    attachResizeHandle(element, track, note, "right");
    layer.append(element);
  }
}
function positionPitch(element, pitch) {
  element.style.top = `calc(${127 - pitch} * var(--pitch-row) + 3px)`;
  element.classList.toggle("vocal-note-at-top", pitch === 127);
}

function resetNoteSelection() {
  clearVocalProperties();
  byId("note-inspector").textContent = "未选中音符 · 双击空白处添加音符，拖动时吸附八分音符网格。";
  for (const input of document.querySelectorAll("[data-note-field]")) {
    input.disabled = true;
    input.value = "";
    input.onchange = null;
  }
}
function setNoteProperties(track, note) {
  const vocal = isVocalTrack(track);
  const noteProperties = byId("note-properties");
  noteProperties.classList.toggle("vocal-note-properties", vocal);
  showVocalProperties(track, note);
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
      markScoreDirty();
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
  const rowHeight = basePitchRow * zoom;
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
      markScoreDirty();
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
  const remove = document.createElement("button"); remove.className = "secondary"; remove.textContent = "删除"; remove.onclick = () => { track.notes = track.notes.filter((item) => item !== note); markScoreDirty(); resetNoteSelection(); renderScore(); inspector.textContent = "音符已删除，保存后生效"; }; inspector.append(label, remove);
}
function selectTab(name) {
  const utilityPages = { settings: "remote-model-settings", voices: "voice-library-settings", rhyme: "rhyme-settings" };
  const pageButton = utilityPages[name] ? byId(utilityPages[name]) : null;
  byId("project-breadcrumb").hidden = !!pageButton;
  byId("page-breadcrumb").hidden = !pageButton;
  byId("page-title").textContent = pageButton?.getAttribute("aria-label") ?? "";
  byId("project-tabs").hidden = !!pageButton;
  byId("status").hidden = !!pageButton;
  document.querySelectorAll(".tab").forEach((tab) => tab.classList.toggle("active", tab.dataset.tab === name));
  document.querySelectorAll(".tab-panel").forEach((panel) => { panel.hidden = panel.id !== `tab-${name}`; });
  for (const id of Object.values(utilityPages)) {
    byId(id).setAttribute("aria-expanded", String(byId(id) === pageButton));
  }
}

byId("collapse-sidebar").onclick = () => byId("app-shell").classList.add("collapsed"); byId("expand-sidebar").onclick = () => byId("app-shell").classList.remove("collapsed"); byId("new-project").onclick = () => createProject().catch((error) => byId("status").textContent = error.message);
byId("import-midi").onclick = () => byId("midi-file").click();
byId("midi-file").onchange = async (event) => {
  const input = event.target;
  const file = input.files[0];
  input.value = "";
  if (!file || !confirmDiscardEdits()) return;
  const button = byId("import-midi");
  const status = byId("status");
  button.disabled = true;
  status.textContent = "正在导入 MIDI…";
  try {
    if (file.size > 1_048_576) throw new Error("MIDI 文件不能超过 1 MiB。");
    await importMidi(file);
  } catch (error) {
    status.textContent = `导入失败：${error.message}`;
  } finally {
    button.disabled = false;
  }
};
document.querySelectorAll(".tab").forEach((tab) => tab.onclick = () => selectTab(tab.dataset.tab));
byId("edit-details").onclick = () => { byId("details-form").hidden = !byId("details-form").hidden; };
byId("details-form").onsubmit = async (event) => {
  event.preventDefault();
  const id = projectId;
  if (!project || deletingProject) return;
  try {
    await request(`/api/projects/${id}`, {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title: byId("detail-title").value }),
    });
    if (projectId !== id || deletingProject) return;
    byId("details-form").hidden = true;
    await loadProjects(id, { preserveDraft: true });
  } catch (error) {
    if (projectId === id) byId("status").textContent = error.message;
  }
};
byId("delete-project").onclick = async () => {
  if (!project || deletingProject) return;
  const { id, title } = project;
  const draftWarning = current?.dirty ? "\n当前未保存的 MIDI 修改也会丢失。" : "";
  if (!window.confirm(`删除项目「${title}」？\n所有 MIDI 版本、会话和聊天记录都会删除，且无法撤销。${draftWarning}`)) return;
  const projectSessions = sessions;

  deletingProject = true;
  updateSaveButton();
  byId("delete-project").disabled = true;
  const status = byId("status");
  status.textContent = "正在删除项目…";
  try {
    await request(`/api/projects/${id}`, { method: "DELETE" });
    for (const session of projectSessions) drafts.delete(session.id);
    if (projectId === id) {
      clearEditor();
      await openProject();
      if (!byId("project-tabs").hidden) selectTab("editor");
    }
    selectedSessions.delete(id);
    byId("project-list").querySelector(`[data-project-id="${CSS.escape(id)}"]`)?.remove();
    try {
      await loadProjects(undefined, { preserveDraft: true });
      status.textContent = `已删除项目「${title}」`;
    } catch (error) {
      status.textContent = `项目已删除，但刷新列表失败：${error.message}`;
    }
  } catch (error) {
    status.textContent = `删除失败：${error.message}`;
  } finally {
    deletingProject = false;
    updateSaveButton();
    byId("delete-project").disabled = !project;
  }
};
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
byId("save-project").onclick = async () => {
  if (!current?.dirty || savingScore || deletingProject) return;
  const id = projectId;
  const draft = current;
  const revision = draft.editRevision;
  const savedScore = structuredClone(draft.score);
  const payload = { plan: structuredClone(draft.plan), score: savedScore, expected_version: draft.version ?? 0 };
  savingScore = true;
  updateSaveButton();
  try {
    const path = `/api/projects/${id}/manual`;
    let result;
    try {
      result = await post(path, payload);
    } catch (error) {
      if (!Number.isInteger(error.latestVersion) || projectId !== id || current !== draft ||
          deletingProject || draft.editRevision !== revision ||
          !window.confirm(`项目最新是版本 ${error.latestVersion}。把当前草稿另存为新的最新版本？这不会合并其他版本的修改。`)) throw error;
      result = await post(path, { ...payload, expected_version: error.latestVersion });
    }
    if (projectId !== id || deletingProject || current !== draft) return;
    current.version = result.version;
    current.dirty = current.editRevision !== revision;
    clearTimelineRange();
    setDownloadVersion(result.version, savedScore);
    updateSaveButton();
    try {
      await openProject(id, { preserveDraft: true });
    } catch (error) {
      if (projectId === id) byId("status").textContent = `已保存版本 ${result.version}，但刷新失败：${error.message}`;
      return;
    }
    if (projectId !== id || deletingProject) return;
    byId("status").textContent = current?.dirty ? "有未保存的手动修改" : `已保存版本 ${result.version}`;
  } catch (error) {
    if (projectId === id) byId("status").textContent = `保存失败：${error.message}`;
  } finally {
    savingScore = false;
    updateSaveButton();
  }
};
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
  if (rangeAnchor !== undefined || (timelineMode === "range" && timelineDrag)) {
    status.textContent = "请先确定选区终点，或清除选区。";
    return;
  }
  if (current?.dirty) {
    status.textContent = "请先保存 MIDI 修改，再继续对话。";
    return;
  }
  pendingProjects.add(id);
  updateChatControls();
  status.textContent = "助手正在处理…";
  try {
    const payload = { text, session_id: selected, version: current?.version ?? 0 };
    if (selectedRange) {
      const [start_tick, end_tick] = selectedRange;
      payload.timeline_range = { start_tick, end_tick, version: current.version };
    }
    const result = await post(`/api/projects/${id}/messages`, payload);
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
  const wrap = byId("piano-roll-wrap");
  const ruler = byId("bar-ruler");
  wrap.classList.toggle("has-score", !!current);
  wrap.scrollLeft = 0;
  ruler.tabIndex = current ? 0 : -1;
  ruler.setAttribute("aria-disabled", String(!current));
  ruler.setAttribute("aria-valuemax", current?.score.length_ticks ?? 0);
  byId("play").disabled = !hasPlayableNotes();
  setPlayhead(0);
  clearTimelineRange();
}

function renderTimelineSelection() {
  const wrap = byId("piano-roll-wrap");
  const rangeMode = timelineMode === "range";
  let highlight = selectedRange;
  if (rangeMode && rangeCursor !== undefined && (!selectedRange || rangeAnchor !== undefined)) {
    const anchor = rangeAnchor ?? rangeCursor;
    highlight = [Math.min(anchor, rangeCursor), Math.max(anchor, rangeCursor)];
  }
  wrap.classList.toggle("has-timeline-selection", !!highlight && !!current);
  if (highlight && current) {
    const scale = pixelsPerQuarter / current.score.ppq;
    wrap.style.setProperty("--range-left", `${highlight[0] * scale}px`);
    wrap.style.setProperty("--range-width", `${Math.max(1, (highlight[1] - highlight[0]) * scale)}px`);
  }
  ruler.classList.toggle("range-mode", rangeMode);
  ruler.title = rangeMode ? "点击两个位置，或拖动选择时间段" : "点击或拖动定位试听起点";
  ruler.setAttribute("aria-label", rangeMode ? "选段位置，按 Enter 确定端点" : "播放位置");
  ruler.setAttribute("aria-valuenow", Math.round(rangeMode ? rangeCursor ?? selectedRange?.[1] ?? playheadTick : playheadTick));
  byId("range-context").hidden = !selectedRange && rangeAnchor === undefined;
  byId("range-context-text").textContent = selectedRange ? `AI 上下文：tick ${selectedRange[0]}–${selectedRange[1]}`
    : rangeAnchor === undefined ? "" : `起点：tick ${rangeAnchor}。请选择终点。`;
}

function clearTimelineRange() {
  const pointerId = timelineDrag?.pointerId;
  timelineDrag = null;
  if (pointerId !== undefined && ruler.hasPointerCapture(pointerId)) ruler.releasePointerCapture(pointerId);
  selectedRange = undefined;
  rangeAnchor = undefined;
  rangeCursor = undefined;
  renderTimelineSelection();
}

for (const mode of ["point", "range"]) {
  byId(`timeline-${mode}`).onclick = () => {
    if (timelineMode === mode) return;
    byId(`timeline-${timelineMode}`).setAttribute("aria-pressed", "false");
    timelineMode = mode;
    byId(`timeline-${timelineMode}`).setAttribute("aria-pressed", "true");
    clearTimelineRange();
  };
}
byId("clear-range").onclick = () => {
  clearTimelineRange();
  byId("prompt").focus();
};

function setPlayhead(tick) {
  playheadTick = Math.max(0, Math.min(tick, current?.score.length_ticks ?? 0));
  const x = playheadTick / (current?.score.ppq ?? 1) * pixelsPerQuarter;
  byId("piano-roll-wrap").style.setProperty("--playhead-x", `${x}px`);
  if (timelineMode === "point") ruler.setAttribute("aria-valuenow", Math.round(playheadTick));
}

function revealPlayhead(tick = playheadTick) {
  const wrap = byId("piano-roll-wrap");
  const keyboard = byId("piano-labels").offsetWidth;
  const x = tick / current.score.ppq * pixelsPerQuarter;
  const visibleWidth = wrap.clientWidth - keyboard;
  if (visibleWidth <= 0) return;
  if (x < wrap.scrollLeft) wrap.scrollLeft = x;
  else if (x >= wrap.scrollLeft + visibleWidth - 1) wrap.scrollLeft = x;
}

function seekFromPointer(event) {
  const x = event.clientX - byId("bar-ruler").getBoundingClientRect().left;
  setPlayhead(Math.round(x / pixelsPerQuarter * current.score.ppq));
}

function rangeTickFromPointer(event) {
  const x = event.clientX - ruler.getBoundingClientRect().left;
  return Math.max(0, Math.min(current.score.length_ticks, Math.round(x / pixelsPerQuarter * current.score.ppq)));
}

function chooseRangeEndpoint(tick) {
  if (rangeAnchor === undefined) {
    selectedRange = undefined;
    rangeAnchor = tick;
    rangeCursor = tick;
  } else if (rangeAnchor !== tick) {
    selectedRange = [Math.min(rangeAnchor, tick), Math.max(rangeAnchor, tick)];
    rangeAnchor = undefined;
    rangeCursor = undefined;
  } else {
    rangeCursor = tick;
  }
  renderTimelineSelection();
}

const ruler = byId("bar-ruler");
ruler.onpointerdown = (event) => {
  if (!current || !event.isPrimary || event.button !== 0) return;
  ruler.focus({ preventScroll: true });
  ruler.setPointerCapture(event.pointerId);
  if (timelineMode === "range") {
    timelineDrag = { pointerId: event.pointerId, start: rangeTickFromPointer(event), x: event.clientX };
    return;
  }
  timelineDrag = { pointerId: event.pointerId, resume: !!playback };
  stopPlayback();
  seekFromPointer(event);
};
ruler.onpointermove = (event) => {
  if (timelineDrag?.pointerId !== event.pointerId) return;
  if (timelineMode === "range") {
    if (rangeAnchor === undefined && Math.abs(event.clientX - timelineDrag.x) >= 4) {
      selectedRange = undefined;
      rangeAnchor = timelineDrag.start;
    }
    if (rangeAnchor === undefined) return;
    rangeCursor = rangeTickFromPointer(event);
    renderTimelineSelection();
  } else seekFromPointer(event);
};
ruler.onpointerup = (event) => {
  if (timelineDrag?.pointerId !== event.pointerId) return;
  if (timelineMode === "range") {
    const tick = rangeTickFromPointer(event);
    if (rangeAnchor === undefined && Math.abs(event.clientX - timelineDrag.x) >= 4) rangeAnchor = timelineDrag.start;
    timelineDrag = null;
    chooseRangeEndpoint(tick);
    return;
  }
  seekFromPointer(event);
  const { resume } = timelineDrag;
  timelineDrag = null;
  if (resume) startPlayback();
};
ruler.onlostpointercapture = (event) => {
  if (timelineDrag?.pointerId !== event.pointerId) return;
  if (timelineMode === "range") clearTimelineRange();
  else timelineDrag = null;
};
ruler.onkeydown = (event) => {
  if (!current || timelineDrag) return;
  if (timelineMode === "range" && event.key === "Escape") {
    clearTimelineRange();
    return;
  }
  if (timelineMode === "range" && event.key === "Enter") {
    event.preventDefault();
    chooseRangeEndpoint(rangeCursor ?? selectedRange?.[1] ?? Math.round(playheadTick));
    return;
  }
  const step = current.score.ppq / 2;
  const position = timelineMode === "range" ? rangeCursor ?? selectedRange?.[1] ?? playheadTick : playheadTick;
  const positions = {
    ArrowLeft: position - step, ArrowDown: position - step,
    ArrowRight: position + step, ArrowUp: position + step,
    Home: 0, End: current.score.length_ticks,
  };
  const tick = positions[event.key];
  if (typeof tick !== "number") return;
  event.preventDefault();
  if (timelineMode === "range") {
    rangeCursor = Math.max(0, Math.min(current.score.length_ticks, Math.round(tick)));
    renderTimelineSelection();
    revealPlayhead(rangeCursor);
    return;
  }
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

function hasPlayableNotes() {
  return current?.score.tracks.some((track) => !track.muted && track.notes.length > 0) ?? false;
}

const trackPanel = byId("track-panel");
const trackDivider = byId("track-divider");
const editorWorkspace = trackDivider.parentElement;
let trackResize;

function trackWidthRange() {
  const style = getComputedStyle(editorWorkspace);
  const width = (property) => parseFloat(style.getPropertyValue(property));
  const min = width("--track-min-width");
  const available = editorWorkspace.clientWidth - width("--assistant-column-width")
    - width("--divider-width") - width("--editor-min-width");
  return { min, max: Math.max(min, Math.min(width("--track-max-width"), available)) };
}

function updateTrackDivider() {
  if (!trackDivider.getClientRects().length) return;
  const { min, max } = trackWidthRange();
  trackDivider.setAttribute("aria-valuemin", min);
  trackDivider.setAttribute("aria-valuemax", max);
  trackDivider.setAttribute("aria-valuenow", trackPanel.offsetWidth);
}

function resizeTrackPanel(width) {
  const { min, max } = trackWidthRange();
  editorWorkspace.style.setProperty("--track-width", `${Math.min(max, Math.max(min, width))}px`);
  updateTrackDivider();
}

trackDivider.onpointerdown = (event) => {
  if (!event.isPrimary || event.button !== 0 || trackResize) return;
  event.preventDefault();
  trackDivider.focus({ preventScroll: true });
  trackDivider.setPointerCapture(event.pointerId);
  trackResize = { pointerId: event.pointerId, x: event.clientX, width: trackPanel.offsetWidth };
  trackDivider.classList.add("dragging");
  editorWorkspace.classList.add("resizing-tracks");
};
trackDivider.onpointermove = (event) => {
  if (trackResize?.pointerId === event.pointerId) {
    resizeTrackPanel(trackResize.width + event.clientX - trackResize.x);
  }
};
trackDivider.onlostpointercapture = () => {
  trackResize = undefined;
  trackDivider.classList.remove("dragging");
  editorWorkspace.classList.remove("resizing-tracks");
};
trackDivider.onkeydown = (event) => {
  const { min, max } = trackWidthRange();
  const width = trackPanel.offsetWidth;
  const sizes = { ArrowLeft: width - 16, ArrowRight: width + 16, Home: min, End: max };
  if (!Object.hasOwn(sizes, event.key)) return;
  event.preventDefault();
  resizeTrackPanel(sizes[event.key]);
};
const trackLayoutObserver = new ResizeObserver(updateTrackDivider);
trackLayoutObserver.observe(editorWorkspace);
trackLayoutObserver.observe(trackPanel);

function stopPlayback(text = "") {
  if (playback) {
    const state = playback;
    playback = null;
    state.controller.abort();
    cancelAnimationFrame(state.frame);
    if (state.startTime !== undefined) setPlayhead(playbackTick(state));
    state.context.close().catch(() => {});
  }
  byId("play").disabled = !hasPlayableNotes();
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
  if (!hasPlayableNotes() || playback || timelineDrag) return;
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
    state = playback = { context, startTick, secondsPerTick, controller: new AbortController() };
    byId("play").disabled = true;
    byId("stop").disabled = false;
    status.textContent = "正在准备试听…";
    await context.resume();
    if (playback !== state) return;

    const master = context.createGain();
    master.connect(context.destination);
    const noise = score.tracks.some((track) => instrumentByTrack(track) === "drums") ? drumNoise(context) : null;
    const vocalSamples = new Map();
    const manifests = new Map();
    let missingAlias;
    for (const track of score.tracks) {
      if (track.muted || !isVocalTrack(track) || !track.notes.some((note) => note.tick + note.duration > startTick)) continue;
      const manifest = await voiceManifest(track.voice_bank);
      if (playback !== state) return;
      if (!manifest) throw new Error(`人声轨「${track.name}」没有可用音源`);
      manifests.set(track.voice_bank, manifest);
      for (const note of track.notes) {
        if (note.tick + note.duration <= startTick) continue;
        const alias = voiceSampleAlias(manifest, note.vocal?.lyric);
        if (alias === null) {
          missingAlias ??= `找不到人声音素「${note.vocal?.lyric || "默认音素"}」（${track.name}）`;
          continue;
        }
        const key = `${track.voice_bank}:${alias}`;
        if (vocalSamples.has(key)) continue;
        const sample = await loadVoiceSample(context, manifest, alias, state.controller.signal);
        if (playback !== state) return;
        vocalSamples.set(key, sample);
      }
    }
    const startTime = state.startTime = context.currentTime + .08;
    for (const track of score.tracks) {
      if (track.muted) continue;
      for (const note of track.notes) {
        const endTick = note.tick + note.duration;
        if (endTick <= startTick) continue;
        const noteStart = Math.max(note.tick, startTick);
        const start = startTime + (noteStart - startTick) * secondsPerTick;
        const duration = (endTick - noteStart) * secondsPerTick;
        if (isVocalTrack(track)) {
          const manifest = manifests.get(track.voice_bank);
          const alias = voiceSampleAlias(manifest, note.vocal?.lyric);
          if (alias === null) continue;
          const sample = vocalSamples.get(`${track.voice_bank}:${alias}`);
          if (sample) scheduleVocal(context, master, track, note, sample, start, (noteStart - note.tick) * secondsPerTick, duration);
        } else {
          scheduleNote(context, master, instrumentByTrack(track), note, start, duration, noise);
        }
      }
    }
    status.textContent = missingAlias ? `正在试听 · ${missingAlias}` : "正在试听";
    const animate = () => {
      if (playback !== state) return;
      const tick = playbackTick(state);
      if (tick >= score.length_ticks) {
        stopPlayback(missingAlias ? `试听结束 · ${missingAlias}` : "试听结束");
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
  if (!hasPlayableNotes() || timelineDrag || byId("tab-editor").hidden) return;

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
