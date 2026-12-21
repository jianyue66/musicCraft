const byId = (id) => document.getElementById(id);
const styles = { pop: "流行", lofi: "Lo-fi", jazz: "爵士", rock: "摇滚", ambient: "氛围", cinematic: "电影配乐" };
const instruments = {
  piano: { id: "piano", name: "钢琴", en_name: "Piano", category: "keys", color: "#b77bf0", pitch_range: [36, 84], synth: { wave: "triangle", attack: .01 } },
};
let instrumentCatalog = [];
let instrumentCategories = [];
let instrumentPrefs = { favorites: [], hidden: [], recent: [] };
let auditionState;
const getInstrumentSpec = (id) => instruments[id] ?? instruments.piano;
const getInstrumentName = (id) => instruments[id]?.name ?? instruments[id]?.zh_name ?? id ?? "钢琴";
const getInstrumentColor = (id) => instruments[id]?.color ?? "#b77bf0";
const getCategorySpec = (catId) => instrumentCategories.find((item) => item.id === catId);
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
let selectedRange;
let loopRangeEnabled = false;
let noteClipboard = null;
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
let latestVersion = 0;
let localMidiConfig;
let localMidiSettingsRequest;
let localMidiHealth;
let infillTrackSelection = new Set();
let infillSelectionKey = "";
let lastProjectTab = "editor";
const MAX_UNDO_STEPS = 80;
let editHistory = { entries: [], index: -1, savedIndex: -1, baseVersion: 0 };

function confirmDiscardEdits() {
  return !current?.dirty || window.confirm("当前乐谱有未保存的修改。放弃修改并继续？");
}

function warnUnsavedEdits(event) {
  event.preventDefault();
  event.returnValue = true;
}

async function request(path, options = {}) {
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new Error("无法连接到本地 musicCraft 服务或连接被中断，请确认服务已启动后重试。");
  }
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
      if (item.id === projectId) {
        selectTab("editor");
        return;
      }
      openProject(item.id, { showEditor: true }).catch((error) => {
        if (byId("status").hidden) selectTab(lastProjectTab);
        byId("status").textContent = error.message;
      });
    };
    return button;
  }));
  const next = projects.find((item) => item.id === (selected ?? projectId)) ?? projects[0];
  await openProject(next?.id, options);
}
function updateNewProjectModeUI() {
  const mode = document.querySelector('input[name="new-project-start"]:checked')?.value || "editor";
  const label = byId("new-project-prompt-label");
  const promptInput = byId("new-project-prompt");
  const submitButton = byId("submit-new-project");
  const hasText = !!promptInput?.value.trim();
  if (mode === "lyrics") {
    if (label) label.textContent = "初始歌词草稿（可选，进入后也可让 AI 写词）";
    if (promptInput) promptInput.placeholder = "例如：\n[主歌]\n夜风吹过旧街口\n\n[副歌]\n如果时间能倒流 -\n\n留空则进入空白词稿创作页。";
    if (submitButton) submitButton.textContent = "创建并进入写歌词";
  } else {
    if (label) label.textContent = "初始创作提示词（可选）";
    if (promptInput) promptInput.placeholder = "例如：做一段 90 BPM、C 小调、4/4 拍、八小节的 Lo-fi，包含钢琴、贝斯、旋律和鼓。留空则创建空白项目。";
    if (submitButton) submitButton.textContent = hasText ? "创建并生成 MIDI" : "创建空白项目";
  }
}

async function createProject() {
  if (!confirmDiscardEdits()) return;
  const dialog = byId("new-project-dialog");
  const titleInput = byId("new-project-title");
  const promptInput = byId("new-project-prompt");
  const submitButton = byId("submit-new-project");
  const hint = byId("new-project-hint");
  const defaultRadio = document.querySelector('input[name="new-project-start"][value="editor"]');
  if (defaultRadio) defaultRadio.checked = true;
  titleInput.value = "我的 MIDI 项目";
  promptInput.value = "";
  submitButton.disabled = false;
  updateNewProjectModeUI();
  const remoteText = remoteConfig?.api_key_configured ? "远程模型已配置" : "远程模型未配置（填写提示词需先配置）";
  const localText = localMidiHealth?.enabled === false
    ? "本地 MIDI-GPT 已关闭（将使用规则编曲）"
    : localMidiHealth?.reachable
      ? `本地 MIDI-GPT 在线（${localMidiHealth.model || "prism_medium"}）`
      : "本地 MIDI-GPT 离线（将自动回退规则编曲）";
  hint.textContent = `${remoteText} · ${localText}`;
  dialog.showModal();
  promptInput.focus();
}
async function importMidi(file) {
  const discard = { draft: current, revision: current?.editRevision };
  const title = file.name.replace(/\.midi?$/i, "").trim().slice(0, 100);
  const params = new URLSearchParams({ title });
  const { project: imported } = await request(`/api/projects/import-midi?${params}`, {
    method: "POST", headers: { "Content-Type": "audio/midi" }, body: file,
  });
  await loadProjects(imported.id, { discard, showEditor: true });
  if (projectId === imported.id) {
    selectTab("editor");
    byId("status").textContent = "已导入 MIDI · 版本 1";
  }
}
async function openProject(id, { preserveDraft = false, discard, showEditor = false, initialTab } = {}) {
  const sameProject = projectId === id;
  const revision = current?.editRevision;
  const discardConfirmed = discard?.draft === current && discard?.revision === revision;
  if (!(preserveDraft && sameProject) && !discardConfirmed && !confirmDiscardEdits()) return;
  if (showEditor && !initialTab) selectTab("editor");
  const load = ++projectLoad;
  const versionRequest = ++versionLoad;
  byId("project-list").querySelectorAll(".project-item").forEach((button) => {
    button.classList.toggle("active", button.dataset.projectId === id);
  });
  if (!sameProject || !id) {
    projectId = id;
    project = undefined;
    latestVersion = 0;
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
    if (typeof loadProjectLyricsDraft === "function") loadProjectLyricsDraft(null);
  }
  if (!id) return;
  const detail = await request(`/api/projects/${encodeURIComponent(id)}`);
  if (load !== projectLoad) return;
  if (!Array.isArray(detail.sessions)) {
    throw new Error("项目接口缺少会话数据，请重启 musicCraft 服务后刷新页面。");
  }
  project = detail.project;
  latestVersion = detail.latest_version?.version_no ?? 0;
  byId("project-title").textContent = project.title;
  sessions = detail.sessions;
  const selected = selectedSessions.get(id);
  sessionId = sessions.find((session) => session.id === selected)?.id ?? sessions[0]?.id;
  renderSessions();
  byId("versions").replaceChildren(...[...detail.versions].reverse().map(versionRow));
  const keepCurrentDraft = sameProject && current && (
    preserveDraft
    || (current.dirty && current.editRevision !== revision)
  );
  if (versionRequest === versionLoad && !keepCurrentDraft) {
    try {
      if (detail.latest_version) showVersion(detail.latest_version);
      else clearEditor();
    } catch (error) {
      byId("status").textContent = error.message;
    }
  }
  if (!keepCurrentDraft && typeof loadProjectLyricsDraft === "function") {
    loadProjectLyricsDraft(detail);
  }
  renderDetails(detail);
  if (initialTab) selectTab(initialTab);
  else if (showEditor || (!sameProject && !byId("project-tabs").hidden)) selectTab("editor");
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
  updateInfillPanel();
  renderChatQuickChips();
}

function renderChatQuickChips() {
  const container = byId("chat-quick-chips");
  if (!container) return;
  const disabled = !conversationReady || pendingProjects.has(projectId);
  const track = getSelectedTrack();
  const hasScore = !!current?.score?.tracks?.length;
  const chips = [];
  if (!hasScore) {
    const hasDraftText = !!(project?.lyrics_draft?.raw_text?.trim() || byId("lyric-draft-textarea")?.value.trim());
    if (hasDraftText) {
      chips.push({ label: "✦ 词生曲写旋律", prompt: "根据我写的歌词草稿，生成一条抒情动听的人声主旋律轨道" });
    }
    chips.push(
      { label: "流行编曲", prompt: "生成一段 8 小节温暖的 C 大调流行编曲，包含钢琴、贝斯、弦乐和轻鼓" },
      { label: "Lo-fi 伴奏", prompt: "生成一段 8 小节 82 BPM 的 Lo-fi 伴奏，电钢琴、低音贝斯和柔和鼓组" },
      { label: "民谣弹唱", prompt: "生成一段 8 小节 G 大调民谣编曲，包含尼龙吉他、贝斯和人声主旋律" },
    );
  } else {
    const inst = track ? instrumentByTrack(track) : null;
    if (track && isVocalTrack(track)) {
      chips.push(
        { label: "✦ 为人声编曲", prompt: "保留当前人声轨不变，围绕它配一套温柔的流行钢琴、贝斯、弦乐和轻鼓编曲" },
        { label: "一键填词", prompt: "给当前人声轨所有乐句自动填一首意境温柔的中文歌词，押中华新韵" },
        { label: "AI 画包络", prompt: "给当前人声轨自动绘制自然连唱音高包络线，体现音程滑音、声调起伏和句尾颤音" },
        { label: "加高三度和声", prompt: "给当前人声轨生成一条柔和的高三度和声轨" },
        { label: "气口与颤音", prompt: "给当前人声轨加上流行唱腔的句首滑音、句尾颤音和乐句换气气口" },
        { label: "适唱音域", prompt: "把当前人声轨调整到适合女声演唱的明亮音域" },
      );
    } else if (track && inst !== "drums") {
      chips.push(
        { label: "和弦转琶音", prompt: "把当前轨道的柱式和弦改成上行八分音符琶音" },
        { label: "吉他扫弦感", prompt: "给当前轨道的和弦加上自然的交替扫弦时间差" },
      );
    }
    chips.push(
      { label: "人性化律动", prompt: "给当前轨道加入轻微的人性化时间与力度微调" },
      { label: "全曲升半音", prompt: "把整首曲子升高两个半音（全曲转调）并保持合理音域" },
      { label: "复制段落", prompt: "把第 1 到 4 小节复制到第 5 小节开始" },
      { label: "扩写 4 小节", prompt: "在结尾顺着当前风格继续扩写 4 小节" },
      { label: "分析编曲", prompt: "帮我分析一下当前乐谱的和声进行、配器平衡和可以优化的地方" },
    );
  }
  container.replaceChildren(...chips.slice(0, 6).map(({ label, prompt }) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "chat-chip";
    btn.textContent = label;
    btn.title = prompt;
    btn.disabled = disabled;
    btn.onclick = () => {
      const input = byId("prompt");
      input.value = prompt;
      if (sessionId) drafts.set(sessionId, prompt);
      byId("chat-chips-details")?.removeAttribute("open");
      input.focus();
      input.setSelectionRange(prompt.length, prompt.length);
    };
    return btn;
  }));
}

function renderConversation(turns, emptyText = "描述一段音乐，或告诉助手要怎么修改当前版本。") {
  const messages = byId("messages");
  messages.replaceChildren(...turns.map((turn) => {
    let content = turn.content;
    if (turn.role === "assistant") {
      try {
        const reply = JSON.parse(content);
        if (Number.isInteger(reply?.version)) {
          content = reply.summary ? `已生成版本 ${reply.version} · ${reply.summary}` : `已生成版本 ${reply.version}`;
        } else if (reply?.applied) {
          content = reply.summary ? `已应用修改（可撤销）· ${reply.summary}` : "已应用 AI 修改（可撤销）";
        } else if (reply?.tempo !== undefined) content = "已生成一个版本";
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
  editHistory = { entries: [], index: -1, savedIndex: -1, baseVersion: 0 };
  zoom = 1;
  pixelsPerQuarter = basePixelsPerQuarter;
  infillSelectionKey = "";
  infillTrackSelection.clear();
  expandedTrackRoles.clear();
  splitTrackRole = null;
  clearTrackDrag();
  stopPlayback();
  resetTimeline();
  for (const id of ["track-list", "notes-layer", "piano-labels", "bar-marks", "grid-lines"]) byId(id).replaceChildren();
  byId("download").removeAttribute("href");
  byId("download").setAttribute("aria-disabled", "true");
  resetNoteSelection();
  updateSaveButton();
  updateUndoRedoButtons();
  if (project) renderTrackPlaceholder("点击上方「新增」开始编辑。");
  renderMusicProperties();
  renderTrackControls();
  updateInfillPanel();
  renderChatQuickChips();
  if (typeof updateVocalQuickbar === "function") updateVocalQuickbar();
  if (typeof renderSplitPianoFor === "function") renderSplitPianoFor(null);
  if (typeof refreshLyricStudio === "function") refreshLyricStudio().catch(() => {});
}
function showVersion(version) {
  if (version.score.ppq !== 480 || version.score.length_ticks !== ticksPerBar(version.plan.meter, 480) * version.plan.bars) {
    throw new Error("此版本的乐谱刻度或长度无效，请打开其他版本。");
  }
  stopPlayback();
  resetNoteSelection();
  current = {
    plan: structuredClone(version.plan),
    score: structuredClone(version.score),
    version: version.version_no,
    dirty: false,
    editRevision: 0,
    trackRole: version.score.tracks[0]?.role,
  };
  editHistory = {
    entries: [{
      plan: structuredClone(current.plan),
      score: structuredClone(current.score),
      trackRole: current.trackRole,
      label: `版本 ${version.version_no}`,
    }],
    index: 0,
    savedIndex: 0,
    baseVersion: version.version_no,
  };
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
  updateUndoRedoButtons();
  updateStatusText();
  renderMusicProperties();
  renderTrackControls();
  updateInfillPanel();
  renderChatQuickChips();
  if (typeof updateVocalQuickbar === "function") updateVocalQuickbar();
  if (typeof refreshLyricStudio === "function") refreshLyricStudio().catch(() => {});
}

const trackList = byId("track-list");
const expandedTrackRoles = new Set();
let splitTrackRole = null;
let trackDrag;

function getSplitTrack() {
  if (!current || !splitTrackRole) return null;
  return current.score.tracks.find((track) => track.role === splitTrackRole) ?? null;
}

function updateToggleAllTracksButton() {
  const btn = byId("toggle-all-tracks");
  if (!btn) return;
  const tracks = current?.score?.tracks ?? [];
  btn.disabled = !tracks.length;
  const allExpanded = tracks.length > 0 && tracks.every((t) => expandedTrackRoles.has(t.role));
  btn.textContent = allExpanded ? "▴ 收起" : "▾ 展开";
  btn.title = allExpanded ? "收起全部轨道" : "展开全部轨道以便多轨对照";
}

byId("toggle-all-tracks")?.addEventListener("click", () => {
  const tracks = current?.score?.tracks ?? [];
  if (!tracks.length) return;
  const allExpanded = tracks.every((t) => expandedTrackRoles.has(t.role));
  if (allExpanded) expandedTrackRoles.clear();
  else tracks.forEach((t) => expandedTrackRoles.add(t.role));
  renderTrackCards();
});

function moveTrack(track, index) {
  const tracks = current.score.tracks;
  const from = tracks.indexOf(track);
  if (from < 0 || index < 0 || index >= tracks.length || index === from) return;
  tracks.splice(from, 1);
  tracks.splice(index, 0, track);
  current.plan.tracks = tracks.map((item) => item.role);
  markScoreDirty("调整轨道顺序");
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
    const isExpanded = expandedTrackRoles.has(track.role);
    card.className = active ? "track-card active" : "track-card";
    if (isExpanded) card.classList.add("expanded");

    const head = document.createElement("div");
    head.className = "track-card-head";

    const expandBtn = document.createElement("button");
    expandBtn.type = "button";
    expandBtn.className = "track-expand-btn";
    expandBtn.textContent = isExpanded ? "▾" : "▸";
    expandBtn.title = isExpanded ? "收起轨道参数" : "展开轨道参数（可多轨同时展开对照）";
    expandBtn.setAttribute("aria-expanded", String(isExpanded));
    expandBtn.setAttribute("aria-label", isExpanded ? `收起 ${track.name}` : `展开 ${track.name}`);

    const button = document.createElement("button");
    button.type = "button";
    button.className = "track-button";
    button.setAttribute("aria-pressed", String(active));
    button.title = `${track.name} · ${getInstrumentName(instrumentByTrack(track))}（${track.notes.length} 音符）`;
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
    swatch.className = "track-swatch";
    swatch.style.background = getInstrumentColor(instrument);
    const name = document.createElement("span");
    name.className = "track-name";
    name.textContent = track.name;
    const count = document.createElement("small");
    count.textContent = String(track.notes.length);
    button.append(swatch, name, count);
    button.onclick = () => {
      if (current.trackRole === track.role) return;
      const prevRole = current.trackRole;
      current.trackRole = track.role;
      if (splitTrackRole === track.role && prevRole) splitTrackRole = prevRole;
      if (typeof setActiveRollTrackRole === "function") setActiveRollTrackRole(track.role);
      resetNoteSelection();
      renderScore();
      revealTrack();
      byId("track-list").children[index]?.querySelector(".track-button")?.focus({ preventScroll: true });
    };

    const isSplitTarget = splitTrackRole === track.role;
    const compareButton = document.createElement("button");
    compareButton.type = "button";
    compareButton.className = "track-mini-btn track-compare";
    compareButton.textContent = "◫";
    compareButton.disabled = tracks.length < 2;
    compareButton.title = tracks.length < 2
      ? "至少需要 2 条轨道才能分屏对照"
      : (isSplitTarget ? "关闭下方分屏对照" : "在下方分屏对照编辑此轨道");
    compareButton.setAttribute("aria-label", isSplitTarget ? `关闭对照 ${track.name}` : `分屏对照 ${track.name}`);
    compareButton.setAttribute("aria-pressed", String(isSplitTarget));
    compareButton.onclick = (event) => {
      event.stopPropagation();
      if (tracks.length < 2) return;
      if (splitTrackRole === track.role) {
        splitTrackRole = null;
      } else if (track.role === current.trackRole) {
        const other = tracks.find((item) => item.role !== current.trackRole);
        splitTrackRole = other ? other.role : null;
      } else {
        splitTrackRole = track.role;
      }
      renderScore();
      if (splitTrackRole && typeof revealSplitTrack === "function") revealSplitTrack();
      trackList.children[index]?.querySelector(".track-compare")?.focus({ preventScroll: true });
    };

    const muteButton = document.createElement("button");
    muteButton.type = "button";
    muteButton.className = "track-mini-btn track-mute";
    muteButton.textContent = "M";
    muteButton.title = track.muted ? "取消静音" : "静音此轨道";
    muteButton.setAttribute("aria-label", track.muted ? `取消静音 ${track.name}` : `静音 ${track.name}`);
    muteButton.setAttribute("aria-pressed", String(!!track.muted));
    muteButton.onclick = (event) => {
      event.stopPropagation();
      stopPlayback();
      track.muted = !track.muted;
      markScoreDirty(track.muted ? "静音轨道" : "取消静音");
      renderScore();
      trackList.children[index]?.querySelector(".track-mute")?.focus({ preventScroll: true });
    };

    const isSolo = tracks.length > 1 && !track.muted && tracks.every((item) => item === track || !!item.muted);
    const soloButton = document.createElement("button");
    soloButton.type = "button";
    soloButton.className = "track-mini-btn track-solo";
    soloButton.textContent = "S";
    soloButton.title = isSolo ? "取消独奏（恢复全部发声）" : "独奏此轨道";
    soloButton.setAttribute("aria-label", isSolo ? `取消独奏 ${track.name}` : `独奏 ${track.name}`);
    soloButton.setAttribute("aria-pressed", String(isSolo));
    soloButton.onclick = (event) => {
      event.stopPropagation();
      stopPlayback();
      if (isSolo) {
        tracks.forEach((item) => { item.muted = false; });
      } else {
        tracks.forEach((item) => { item.muted = item !== track; });
      }
      markScoreDirty(isSolo ? "取消独奏" : "独奏轨道");
      renderScore();
      trackList.children[index]?.querySelector(".track-solo")?.focus({ preventScroll: true });
    };

    const miniActions = document.createElement("div");
    miniActions.className = "track-mini-actions";
    miniActions.setAttribute("role", "group");
    miniActions.setAttribute("aria-label", "对照、静音与独奏");
    miniActions.append(compareButton, muteButton, soloButton);
    head.append(expandBtn, button, miniActions);

    const body = document.createElement("div");
    body.className = "track-card-body";
    body.hidden = !isExpanded;

    expandBtn.onclick = (event) => {
      event.stopPropagation();
      const next = !expandedTrackRoles.has(track.role);
      if (next) expandedTrackRoles.add(track.role);
      else expandedTrackRoles.delete(track.role);
      body.hidden = !next;
      card.classList.toggle("expanded", next);
      expandBtn.textContent = next ? "▾" : "▸";
      expandBtn.title = next ? "收起轨道参数" : "展开轨道参数（可多轨同时展开对照）";
      expandBtn.setAttribute("aria-expanded", String(next));
      updateToggleAllTracksButton();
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
        button.title = `${value} · ${getInstrumentName(instrument)}（${track.notes.length} 音符）`;
        markScoreDirty("重命名轨道");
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

    const reorderRow = document.createElement("div");
    reorderRow.className = "track-card-reorder";
    const reorderLabel = document.createElement("span");
    reorderLabel.textContent = "排序";
    const reorderBtns = document.createElement("div");
    reorderBtns.className = "track-card-reorder-btns";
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
      reorderBtns.append(moveButton);
    }
    reorderRow.append(reorderLabel, reorderBtns);

    const instrumentField = document.createElement("label");
    instrumentField.textContent = "乐器";
    const spec = getInstrumentSpec(instrument);
    const categorySpec = getCategorySpec(spec?.category);
    const pickerButton = document.createElement("button");
    pickerButton.type = "button";
    pickerButton.className = "instrument-picker-trigger";
    pickerButton.title = `${getInstrumentName(instrument)}（点击选择或切换乐器）`;
    const dot = document.createElement("span");
    dot.className = "instrument-trigger-dot";
    dot.style.background = getInstrumentColor(instrument);
    const triggerName = document.createElement("span");
    triggerName.className = "instrument-trigger-name";
    triggerName.textContent = getInstrumentName(instrument);
    const triggerCat = document.createElement("small");
    triggerCat.className = "instrument-trigger-cat";
    triggerCat.textContent = categorySpec?.zh_name ?? "";
    const caret = document.createElement("span");
    caret.className = "instrument-trigger-caret";
    caret.setAttribute("aria-hidden", "true");
    caret.textContent = "▾";
    pickerButton.append(dot, triggerName, triggerCat, caret);
    pickerButton.onclick = (event) => {
      event.stopPropagation();
      if (typeof openInstrumentPicker === "function") {
        openInstrumentPicker({ mode: "change", track, trackIndex: index, returnFocus: pickerButton });
      }
    };
    instrumentField.append(pickerButton);

    const mixRow = document.createElement("div");
    mixRow.className = "track-mix-row";
    const formatPan = (v) => (v === 0 ? "C" : (v < 0 ? `L${Math.abs(v)}` : `R${v}`));
    const volWrap = document.createElement("label");
    volWrap.className = "track-mix-control";
    volWrap.title = "音量（双击重置为 100%）";
    const volTitle = document.createElement("span");
    volTitle.textContent = "音量";
    const volSlider = document.createElement("input");
    volSlider.type = "range";
    volSlider.min = "0";
    volSlider.max = "150";
    volSlider.step = "5";
    volSlider.value = String(Number.isInteger(track.volume) ? track.volume : 100);
    const volVal = document.createElement("small");
    volVal.className = "track-mix-val";
    volVal.textContent = `${volSlider.value}%`;
    const applyVolume = (val, commit = false, label = "调整轨道音量") => {
      const clamped = Math.max(0, Math.min(150, Math.round(val)));
      track.volume = clamped;
      volSlider.value = String(clamped);
      volVal.textContent = `${clamped}%`;
      if (typeof updateLiveTrackMix === "function") updateLiveTrackMix(track);
      if (commit) markScoreDirty(label);
      else previewScoreDirty(true);
    };
    volSlider.oninput = () => applyVolume(volSlider.valueAsNumber, false);
    volSlider.onchange = () => applyVolume(volSlider.valueAsNumber, true, "调整轨道音量");
    volSlider.ondblclick = () => applyVolume(100, true, "重置轨道音量");
    volWrap.append(volTitle, volSlider, volVal);

    const panWrap = document.createElement("label");
    panWrap.className = "track-mix-control";
    panWrap.title = "声像（双击回中）";
    const panTitle = document.createElement("span");
    panTitle.textContent = "声像";
    const panSlider = document.createElement("input");
    panSlider.type = "range";
    panSlider.min = "-100";
    panSlider.max = "100";
    panSlider.step = "5";
    panSlider.value = String(Number.isInteger(track.pan) ? track.pan : 0);
    const panVal = document.createElement("small");
    panVal.className = "track-mix-val";
    panVal.textContent = formatPan(Number(panSlider.value));
    const applyPan = (val, commit = false, label = "调整轨道声像") => {
      const clamped = Math.max(-100, Math.min(100, Math.round(val)));
      track.pan = clamped;
      panSlider.value = String(clamped);
      panVal.textContent = formatPan(clamped);
      if (typeof updateLiveTrackMix === "function") updateLiveTrackMix(track);
      if (commit) markScoreDirty(label);
      else previewScoreDirty(true);
    };
    panSlider.oninput = () => applyPan(panSlider.valueAsNumber, false);
    panSlider.onchange = () => applyPan(panSlider.valueAsNumber, true, "调整轨道声像");
    panSlider.ondblclick = () => applyPan(0, true, "重置轨道声像");
    panWrap.append(panTitle, panSlider, panVal);

    mixRow.append(volWrap, panWrap);
    body.append(nameField, instrumentField, mixRow, reorderRow);
    if (isVocalTrack(track)) body.append(...voiceTrackFields(track));
    card.append(head, body);
    card.addEventListener("pointerdown", () => { delete card.dataset.suppressClick; }, { capture: true });
    card.onclick = (event) => {
      if (card.dataset.suppressClick && event.target === card) {
        delete card.dataset.suppressClick;
        return;
      }
      if (event.target.closest("button, label, input, select")) return;
      button.click();
    };
    return card;
  });
  trackList.replaceChildren(...cards);
  if (!cards.length) renderTrackPlaceholder("没有轨道，点击上方「新增」。");
  updateToggleAllTracksButton();
}

function renderTrackControls() {
  const full = current?.score.tracks.length >= maxPitchedTracks + 1;
  byId("add-track").disabled = !project || full;
  byId("add-track").title = full ? "最多 15 条旋律轨道和 1 条鼓组轨道" : "新增一条空轨道";
  const lyricAdd = byId("lyric-add-vocal-track");
  if (lyricAdd) lyricAdd.disabled = !project || full;
  const hasVocalNotes = !!current?.score?.tracks?.some((t) => isVocalTrack(t) && t.notes.length > 0);
  const arrangeDisabled = !project || !hasVocalNotes;
  const editorArrange = byId("editor-arrange-vocal-btn");
  if (editorArrange) editorArrange.disabled = arrangeDisabled;
  const lyricArrange = byId("lyric-arrange-btn");
  if (lyricArrange) lyricArrange.disabled = arrangeDisabled;
  byId("remove-track").disabled = !getSelectedTrack();
  const playDisabled = !!playback || !hasPlayableNotes();
  byId("play").disabled = playDisabled;
  const lyricPlay = byId("lyric-play-track");
  if (lyricPlay) lyricPlay.disabled = playDisabled;
  updateToggleAllTracksButton();
}

function renderTrackPlaceholder(text) {
  const hint = document.createElement("p");
  hint.className = "track-placeholder";
  hint.textContent = text;
  byId("track-list").replaceChildren(hint);
}

function updateStatusText() {
  const statusEl = byId("status");
  if (!statusEl) return;
  if (!current) {
    statusEl.textContent = project ? "空白项目" : "";
    return;
  }
  if (current.dirty) {
    statusEl.textContent = current.version
      ? `有未保存的修改（基于版本 ${current.version}）`
      : "有未保存的修改";
  } else {
    statusEl.textContent = current.version ? `版本 ${current.version}` : "空白项目";
  }
}

function updateSaveButton() {
  const disabled = !current?.dirty || savingScore || deletingProject;
  byId("save-project").disabled = disabled;
  const lyricSave = byId("lyric-save-btn");
  if (lyricSave) lyricSave.disabled = disabled;
  if (current?.dirty) window.addEventListener("beforeunload", warnUnsavedEdits);
  else window.removeEventListener("beforeunload", warnUnsavedEdits);
  updateUndoRedoButtons();
}

function updateUndoRedoButtons() {
  const canUndo = editHistory.index > 0 && !savingScore && !deletingProject;
  const canRedo = editHistory.index >= 0 && editHistory.index < editHistory.entries.length - 1 && !savingScore && !deletingProject;
  const undoLabel = canUndo ? editHistory.entries[editHistory.index]?.label : "";
  const redoLabel = canRedo ? editHistory.entries[editHistory.index + 1]?.label : "";
  for (const id of ["undo-edit", "lyric-undo-btn"]) {
    const btn = byId(id);
    if (!btn) continue;
    btn.disabled = !canUndo;
    btn.title = canUndo ? `撤销：${undoLabel} (Ctrl+Z)` : "无可撤销的操作 (Ctrl+Z)";
  }
  for (const id of ["redo-edit", "lyric-redo-btn"]) {
    const btn = byId(id);
    if (!btn) continue;
    btn.disabled = !canRedo;
    btn.title = canRedo ? `重做：${redoLabel} (Ctrl+Y / Ctrl+Shift+Z)` : "无可重做的操作 (Ctrl+Y / Ctrl+Shift+Z)";
  }
}

function ensureHistoryBaseline() {
  if (!editHistory.entries.length) {
    editHistory = {
      entries: [{ plan: null, score: null, trackRole: null, label: "空白项目" }],
      index: 0,
      savedIndex: 0,
      baseVersion: current?.version ?? latestVersion ?? 0,
    };
  }
}

function previewScoreDirty(isPreviewDirty = true) {
  if (!current) return;
  current.dirty = isPreviewDirty || (editHistory.index !== editHistory.savedIndex);
  updateSaveButton();
  updateStatusText();
}

function markScoreDirty(label = "编辑") {
  if (!current) return;
  ensureHistoryBaseline();
  const nextEntries = editHistory.entries.slice(0, editHistory.index + 1);
  if (editHistory.savedIndex > editHistory.index) {
    editHistory.savedIndex = -1;
  }
  nextEntries.push({
    plan: structuredClone(current.plan),
    score: structuredClone(current.score),
    trackRole: current.trackRole,
    label,
  });
  if (nextEntries.length > MAX_UNDO_STEPS) {
    const overflow = nextEntries.length - MAX_UNDO_STEPS;
    nextEntries.splice(0, overflow);
    editHistory.savedIndex = editHistory.savedIndex >= overflow ? editHistory.savedIndex - overflow : -1;
  }
  editHistory.entries = nextEntries;
  editHistory.index = nextEntries.length - 1;
  current.editRevision = (current.editRevision ?? 0) + 1;
  current.dirty = editHistory.index !== editHistory.savedIndex;
  updateSaveButton();
  updateStatusText();
}

function applyHistoryIndex(nextIndex, feedbackPrefix) {
  if (nextIndex < 0 || nextIndex >= editHistory.entries.length) return false;
  const target = editHistory.entries[nextIndex];
  const actionLabel = feedbackPrefix === "已撤销"
    ? editHistory.entries[editHistory.index]?.label
    : target?.label;
  stopPlayback();
  if (typeof stopAudition === "function") stopAudition();
  resetNoteSelection();
  editHistory.index = nextIndex;
  const isDirty = editHistory.index !== editHistory.savedIndex;

  if (!target.plan || !target.score) {
    current = null;
    splitTrackRole = null;
    expandedTrackRoles.clear();
    clearTrackDrag();
    resetTimeline();
    for (const id of ["track-list", "notes-layer", "piano-labels", "bar-marks", "grid-lines"]) byId(id).replaceChildren();
    if (project) renderTrackPlaceholder("点击上方「新增」开始编辑。");
    renderMusicProperties();
    renderTrackControls();
    updateInfillPanel();
    renderChatQuickChips();
    if (typeof updateVocalQuickbar === "function") updateVocalQuickbar();
    if (typeof renderSplitPianoFor === "function") renderSplitPianoFor(null);
    if (typeof refreshLyricStudio === "function") refreshLyricStudio().catch(() => {});
  } else {
    const restoredPlan = structuredClone(target.plan);
    const restoredScore = structuredClone(target.score);
    const fallbackRole = restoredScore.tracks[0]?.role;
    const nextRole = restoredScore.tracks.some((t) => t.role === target.trackRole)
      ? target.trackRole
      : fallbackRole;
    current = {
      plan: restoredPlan,
      score: restoredScore,
      version: editHistory.baseVersion ?? 0,
      dirty: isDirty,
      editRevision: (current?.editRevision ?? 0) + 1,
      trackRole: nextRole,
    };
    if (splitTrackRole && !restoredScore.tracks.some((t) => t.role === splitTrackRole)) {
      splitTrackRole = null;
    }
    if (selectedRange && selectedRange[1] > restoredScore.length_ticks) {
      clearTimelineRange();
    } else {
      renderTimelineSelection();
    }
    byId("bar-ruler")?.setAttribute("aria-valuemax", restoredScore.length_ticks);
    if (typeof playheadTick === "number" && playheadTick > restoredScore.length_ticks && typeof setPlayhead === "function") {
      setPlayhead(restoredScore.length_ticks);
    } else if (typeof setPlayhead === "function") {
      setPlayhead(playheadTick);
    }
    byId("piano-roll-wrap")?.classList.add("has-score");
    renderScore();
  }
  updateSaveButton();
  updateStatusText();
  const msg = actionLabel ? `${feedbackPrefix}：${actionLabel}` : feedbackPrefix;
  if (typeof setPlaybackStatus === "function") setPlaybackStatus(msg);
  return true;
}

function undoEdit() {
  if (savingScore || deletingProject || editHistory.index <= 0) return false;
  return applyHistoryIndex(editHistory.index - 1, "已撤销");
}

function redoEdit() {
  if (savingScore || deletingProject || editHistory.index < 0 || editHistory.index >= editHistory.entries.length - 1) return false;
  return applyHistoryIndex(editHistory.index + 1, "已重做");
}

function applyAiScoreEdit(planData, scoreData, label) {
  ensureHistoryBaseline();
  stopPlayback();
  if (typeof stopAudition === "function") stopAudition();
  resetNoteSelection();
  const nextPlan = structuredClone(planData);
  const nextScore = structuredClone(scoreData);
  const prevRole = current?.trackRole;
  const nextRole = nextScore.tracks.some((t) => t.role === prevRole)
    ? prevRole
    : nextScore.tracks[0]?.role;
  const hadCurrent = !!current;
  current = {
    plan: nextPlan,
    score: nextScore,
    version: editHistory.baseVersion ?? current?.version ?? 0,
    dirty: true,
    editRevision: current?.editRevision ?? 0,
    trackRole: nextRole,
  };
  if (splitTrackRole && !nextScore.tracks.some((t) => t.role === splitTrackRole)) {
    splitTrackRole = null;
  }
  if (!hadCurrent) {
    resetTimeline();
  } else {
    if (selectedRange && selectedRange[1] > nextScore.length_ticks) {
      clearTimelineRange();
    }
    byId("bar-ruler")?.setAttribute("aria-valuemax", nextScore.length_ticks);
    if (typeof playheadTick === "number" && playheadTick > nextScore.length_ticks && typeof setPlayhead === "function") {
      setPlayhead(nextScore.length_ticks);
    }
    byId("piano-roll-wrap")?.classList.add("has-score");
  }
  markScoreDirty(label);
  renderScore();
  revealTrack();
}

byId("undo-edit")?.addEventListener("click", () => undoEdit());
byId("redo-edit")?.addEventListener("click", () => redoEdit());
byId("lyric-undo-btn")?.addEventListener("click", () => undoEdit());
byId("lyric-redo-btn")?.addEventListener("click", () => redoEdit());

document.addEventListener("keydown", (event) => {
  if (event.defaultPrevented || event.isComposing || event.keyCode === 229) return;
  if (!(event.ctrlKey || event.metaKey) || event.altKey) return;
  const key = event.key.toLowerCase();
  const isUndo = key === "z" && !event.shiftKey;
  const isRedo = (key === "z" && event.shiftKey) || (key === "y" && !event.shiftKey);
  if (!isUndo && !isRedo) return;
  if (byId("tab-editor")?.hidden && byId("tab-lyrics")?.hidden) return;
  if (byId("instrument-picker-dialog")?.open || byId("new-project-dialog")?.open || byId("vocal-arrange-dialog")?.open) return;
  if (timelineDrag || (typeof rangeDrag !== "undefined" && rangeDrag) || (typeof marqueeDrag !== "undefined" && marqueeDrag) || trackDrag || (typeof pitchEnvelopeDrag !== "undefined" && pitchEnvelopeDrag)) return;
  const target = event.target;
  if (target instanceof HTMLElement) {
    if (target.isContentEditable) return;
    if (target.closest("textarea, select")) return;
    const input = target.closest("input");
    if (input && !["range", "checkbox", "radio", "button", "submit", "reset"].includes(input.type)) return;
  }
  event.preventDefault();
  if (isUndo) undoEdit();
  else redoEdit();
});

function applyTrackInstrument(track, nextInstrument) {
  stopPlayback();
  if (typeof stopAudition === "function") stopAudition();
  track.instrument = nextInstrument;
  if (nextInstrument === "vocal") {
    track.root_pitch ??= 60;
    if (track.voice_bank === undefined && Array.isArray(voiceBanks) && voiceBanks.length) {
      track.voice_bank = voiceBanks[0].id;
    }
  }
  markScoreDirty("切换轨道乐器");
  resetNoteSelection();
  renderScore();
}

function nextTrackNameForInstrument(instrumentId, tracks) {
  const base = getInstrumentName(instrumentId);
  const used = new Set(tracks.map((item) => item.name));
  if (!used.has(base)) return base;
  let suffix = 2;
  while (used.has(`${base} ${suffix}`)) suffix++;
  return `${base} ${suffix}`;
}

function addTrack(chosenInstrument) {
  if (byId("add-track").disabled) return;
  if (!chosenInstrument && typeof openInstrumentPicker === "function") {
    openInstrumentPicker({ mode: "add", returnFocus: byId("add-track") });
    return;
  }
  if (!current) {
    ensureHistoryBaseline();
    current = {
      plan: { tempo: 90, key: "C", mode: "major", meter: [4, 4], bars: 8, style: "pop", tracks: [], warnings: [] },
      score: { ppq: 480, length_ticks: 8 * 4 * 480, tracks: [] },
      version: 0,
      dirty: false,
      editRevision: 0,
    };
    resetTimeline();
  }
  stopPlayback();
  if (typeof stopAudition === "function") stopAudition();
  const tracks = current.score.tracks;
  let number = 1;
  while (tracks.some((track) => track.role === `track-${number}`)) number++;
  const role = `track-${number}`;
  const pitchedCount = tracks.filter((track) => instrumentByTrack(track) !== "drums").length;
  const hasDrums = tracks.some((track) => instrumentByTrack(track) === "drums");
  let instrument = chosenInstrument ?? (pitchedCount < maxPitchedTracks ? "piano" : "drums");
  if (instrument === "drums" && hasDrums) instrument = "piano";
  if (instrument !== "drums" && pitchedCount >= maxPitchedTracks) instrument = "drums";
  const track = {
    role,
    name: chosenInstrument ? nextTrackNameForInstrument(instrument, tracks) : `轨道 ${number}`,
    instrument,
    muted: false,
    notes: [],
  };
  if (instrument === "vocal") {
    track.root_pitch = 60;
    if (Array.isArray(voiceBanks) && voiceBanks.length) track.voice_bank = voiceBanks[0].id;
  }
  tracks.unshift(track);
  expandedTrackRoles.add(role);
  current.plan.tracks = tracks.map((track) => track.role);
  current.trackRole = role;
  resetNoteSelection();
  markScoreDirty("新增轨道");
  renderScore();
  const card = trackList.firstElementChild;
  if (card) {
    card.scrollIntoView({ block: "nearest", inline: "nearest" });
    card.querySelector(".track-button")?.focus({ preventScroll: true });
  }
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
  if (splitTrackRole === track.role) splitTrackRole = null;
  current.plan.tracks = tracks.map((item) => item.role);
  current.trackRole = (tracks[index] ?? tracks[index - 1])?.role;
  resetNoteSelection();
  markScoreDirty("删除轨道");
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
  const warningItems = Array.isArray(plan?.warnings) ? plan.warnings.map(listItem) : [];
  warnings.replaceChildren(...warningItems);
  const warningsWrap = byId("score-warnings-wrap");
  if (warningsWrap) {
    warningsWrap.hidden = !warningItems.length;
    const countEl = byId("score-warnings-count");
    if (countEl) countEl.textContent = String(warningItems.length);
  } else {
    warnings.hidden = !warningItems.length;
  }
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
  const propLabel = field === "tempo" ? "调整速度" : field === "meter" ? "调整拍号" : "调整小节数";
  markScoreDirty(propLabel);
  renderMusicProperties();
}
function selectTab(name) {
  stopAudition();
  const utilityPages = { settings: "remote-model-settings", instruments: "instrument-library-settings", voices: "voice-library-settings", rhyme: "rhyme-settings" };
  const pageButton = utilityPages[name] ? byId(utilityPages[name]) : null;
  if (!pageButton) lastProjectTab = name;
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
  if (name === "lyrics" && typeof refreshLyricStudio === "function") {
    refreshLyricStudio().catch(() => {});
  }
}

function toggleUtilityTab(name) {
  if (!byId(`tab-${name}`).hidden) {
    selectTab(lastProjectTab);
    return false;
  }
  selectTab(name);
  return true;
}

byId("back-to-project").onclick = () => selectTab(lastProjectTab);
byId("collapse-sidebar").onclick = () => byId("app-shell").classList.add("collapsed"); byId("expand-sidebar").onclick = () => byId("app-shell").classList.remove("collapsed"); byId("new-project").onclick = () => createProject().catch((error) => { if (byId("status").hidden) selectTab(lastProjectTab); byId("status").textContent = error.message; });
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
    if (byId("status").hidden) selectTab(lastProjectTab);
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
byId("remote-model-settings").onclick = () => {
  if (!toggleUtilityTab("settings")) return;
  loadRemoteModelSettings();
  loadLocalMidiSettings();
  refreshLocalMidiHealth();
};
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
    latestVersion = Math.max(latestVersion, result.version);
    editHistory.baseVersion = result.version;
    if (current.editRevision === revision) {
      editHistory.savedIndex = editHistory.index;
      current.dirty = false;
    } else {
      editHistory.savedIndex = -1;
      current.dirty = true;
    }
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
    if (current?.dirty) updateStatusText();
    else byId("status").textContent = `已保存版本 ${result.version}`;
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
async function sendAssistantPrompt(id, selected, text, { version, timelineRange, commit = false } = {}) {
  const prompt = byId("prompt");
  const status = byId("chat-status");
  if (!id || !selected || !text) return;
  const baseEditRevision = current?.editRevision ?? 0;
  pendingProjects.add(id);
  updateChatControls();
  status.textContent = "助手正在处理…";
  try {
    const payload = { text, session_id: selected, commit };
    if (!commit) {
      payload.draft = current ? { plan: structuredClone(current.plan), score: structuredClone(current.score) } : null;
    } else {
      payload.version = version ?? current?.version ?? 0;
    }
    if (current?.trackRole) {
      payload.active_track = current.trackRole;
    }
    if (timelineRange) {
      payload.timeline_range = commit
        ? { start_tick: timelineRange[0], end_tick: timelineRange[1], version: current?.version ?? 0 }
        : { start_tick: timelineRange[0], end_tick: timelineRange[1] };
    }
    const result = await post(`/api/projects/${id}/messages`, payload);
    if (drafts.get(selected)?.trim() === text) drafts.delete(selected);
    if (projectId !== id) return;
    if (sessionId === selected && prompt.value.trim() === text) prompt.value = "";
    if (result.type === "question" || result.type === "reply") {
      if (sessionId === selected) await openSession(selected);
    } else if (result.committed === false) {
      const editedDuringWait = (current?.editRevision ?? 0) !== baseEditRevision;
      if (!editedDuringWait || window.confirm("等待 AI 回复期间你又修改了乐谱。仍要应用 AI 的修改吗？（应用后可通过撤销恢复）")) {
        const label = result.type === "generate"
          ? "AI 生成乐谱"
          : (result.summary ? `AI：${result.summary}` : "AI 编辑乐谱");
        applyAiScoreEdit(result.plan, result.score, label);
      }
      if (sessionId === selected) await openSession(selected);
    } else {
      await openProject(id, { preserveDraft: true });
    }
    if (projectId === id && sessionId === selected) {
      status.textContent = result.type === "question"
        ? "等待你的确认"
        : result.type === "reply"
          ? "助手已回复"
          : result.committed === false
            ? (result.summary ? `已应用修改（可撤销）· ${result.summary}` : "已应用 AI 修改（可撤销）")
            : (result.summary ? `已生成版本 ${result.version} · ${result.summary}` : `已生成版本 ${result.version}`);
    }
  } catch (error) {
    if (projectId === id && sessionId === selected) status.textContent = `生成失败：${error.message}`;
  } finally {
    pendingProjects.delete(id);
    if (projectId === id) {
      if (status.textContent === "助手正在处理…") status.textContent = "";
      updateChatControls();
    }
  }
}

byId("composer").onsubmit = async (event) => {
  event.preventDefault();
  const button = byId("generate");
  const prompt = byId("prompt");
  const status = byId("chat-status");
  const id = projectId;
  const selected = sessionId;
  const text = prompt.value.trim();
  if (button.disabled || !id || !selected || !text) return;
  if ((typeof rangeDrag !== "undefined" && rangeDrag) || (typeof marqueeDrag !== "undefined" && marqueeDrag)) {
    status.textContent = "请先完成当前选区操作。";
    return;
  }
  await sendAssistantPrompt(id, selected, text, { timelineRange: selectedRange, commit: false });
};

byId("new-project-prompt").oninput = () => updateNewProjectModeUI();
document.querySelectorAll('input[name="new-project-start"]').forEach((radio) => {
  radio.addEventListener("change", () => updateNewProjectModeUI());
});
byId("new-project-prompt").onkeydown = (event) => {
  if ((event.ctrlKey || event.metaKey) && event.key === "Enter" && !event.isComposing) {
    event.preventDefault();
    byId("new-project-form").requestSubmit();
  }
};
byId("cancel-new-project").onclick = () => byId("new-project-dialog").close();
byId("new-project-form").onsubmit = async (event) => {
  event.preventDefault();
  const dialog = byId("new-project-dialog");
  const submitButton = byId("submit-new-project");
  if (submitButton.disabled) return;
  const startMode = document.querySelector('input[name="new-project-start"]:checked')?.value || "editor";
  const title = byId("new-project-title").value.trim() || "我的 MIDI 项目";
  const initialPrompt = byId("new-project-prompt").value.trim();
  submitButton.disabled = true;
  try {
    const discard = { draft: current, revision: current?.editRevision };
    if (startMode === "lyrics") {
      const payload = { title };
      if (initialPrompt) payload.lyrics_draft = { raw_text: initialPrompt };
      const result = await post("/api/projects", payload);
      dialog.close();
      await loadProjects(result.project.id, { discard, initialTab: "lyrics" });
      if (typeof setLyricStudioMode === "function") setLyricStudioMode("draft");
    } else {
      const result = await post("/api/projects", { title });
      dialog.close();
      await loadProjects(result.project.id, { discard, showEditor: true });
      if (initialPrompt && projectId === result.project.id && sessionId) {
        byId("prompt").value = initialPrompt;
        await sendAssistantPrompt(projectId, sessionId, initialPrompt, { version: 0, commit: true });
      }
    }
  } catch (error) {
    dialog.close();
    if (byId("status").hidden) selectTab(lastProjectTab);
    byId("status").textContent = error.message;
  } finally {
    submitButton.disabled = false;
  }
};

const VOCAL_ARRANGE_EXAMPLES = [
  { label: "城市民谣", prompt: "温柔的城市民谣，民谣吉他分解和弦配轻贝斯与柔和钢琴" },
  { label: "流行乐队", prompt: "温暖的流行编曲，钢琴铺底、贝斯、弦乐和轻柔鼓组" },
  { label: "港风摇滚", prompt: "90 年代港风流行摇滚，电吉他、钢琴、贝斯和有力鼓点" },
  { label: "古风国风", prompt: "淡雅的古风编曲，古筝分解、长笛应和、大提琴与弦乐铺底" },
];
const VOCAL_ARRANGE_INST_IDS = [
  "piano", "electric_piano", "steel_guitar", "nylon_guitar", "clean_guitar",
  "overdrive_guitar", "bass", "acoustic_bass", "melody", "violin", "cello",
  "flute", "guzheng", "pipa", "pad", "drums",
];

function renderVocalArrangeExamples() {
  const box = byId("vocal-arrange-examples");
  if (!box) return;
  box.replaceChildren(...VOCAL_ARRANGE_EXAMPLES.map(({ label, prompt }) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "chat-chip";
    btn.textContent = label;
    btn.title = prompt;
    btn.onclick = () => {
      const input = byId("vocal-arrange-prompt");
      if (input) {
        input.value = prompt;
        input.focus();
      }
    };
    return btn;
  }));
}

function renderVocalArrangeInstruments() {
  const box = byId("vocal-arrange-instruments");
  if (!box) return;
  const catalogIds = VOCAL_ARRANGE_INST_IDS.filter((id) => instruments[id]);
  box.replaceChildren(...catalogIds.map((id) => {
    const chip = document.createElement("label");
    chip.className = "infill-track-chip";
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.value = id;
    chip.append(checkbox, document.createTextNode(getInstrumentName(id)));
    return chip;
  }));
}

function openVocalArrangeDialog() {
  const dialog = byId("vocal-arrange-dialog");
  if (!dialog || !current) return;
  const hasVocalNotes = current.score.tracks.some((t) => isVocalTrack(t) && t.notes.length > 0);
  if (!hasVocalNotes) {
    byId("status").textContent = "请先通过词生曲或编辑器录入人声旋律，再生成伴奏编曲。";
    return;
  }
  renderVocalArrangeExamples();
  renderVocalArrangeInstruments();
  byId("vocal-arrange-status").textContent = "";
  byId("vocal-arrange-chords").hidden = true;
  byId("vocal-arrange-chords").replaceChildren();
  byId("submit-vocal-arrange").disabled = false;
  dialog.showModal();
  byId("vocal-arrange-prompt").focus();
}

byId("editor-arrange-vocal-btn")?.addEventListener("click", () => openVocalArrangeDialog());
byId("lyric-arrange-btn")?.addEventListener("click", () => openVocalArrangeDialog());
byId("cancel-vocal-arrange")?.addEventListener("click", () => byId("vocal-arrange-dialog")?.close());
byId("vocal-arrange-form")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  const dialog = byId("vocal-arrange-dialog");
  const statusEl = byId("vocal-arrange-status");
  const chordsEl = byId("vocal-arrange-chords");
  const submitBtn = byId("submit-vocal-arrange");
  const promptText = byId("vocal-arrange-prompt")?.value.trim() ?? "";
  if (!current || !projectId || !promptText || submitBtn.disabled) return;
  const checkedInsts = [...document.querySelectorAll('#vocal-arrange-instruments input[type="checkbox"]:checked')].map((el) => el.value);
  const selectedTrack = getSelectedTrack();
  const vocalTrack = (selectedTrack && isVocalTrack(selectedTrack) && selectedTrack.notes.length)
    ? selectedTrack
    : current.score.tracks.find((t) => isVocalTrack(t) && !t.muted && t.notes.length)
      || current.score.tracks.find((t) => isVocalTrack(t) && t.notes.length);

  submitBtn.disabled = true;
  statusEl.textContent = "正在分析人声旋律和声并生成伴奏草稿…";
  try {
    const res = await post("/api/arrange/from-vocal", {
      project_id: projectId,
      prompt: promptText,
      draft: { plan: structuredClone(current.plan), score: structuredClone(current.score) },
      vocal_track: vocalTrack?.role ?? null,
      tracks_override: checkedInsts.length ? checkedInsts : null,
      replace_existing: byId("vocal-arrange-replace")?.checked ?? true,
      commit: false,
    });
    applyAiScoreEdit(res.plan, res.score, "为人声生成编曲");
    if (Array.isArray(res.chords) && res.chords.length && chordsEl) {
      chordsEl.replaceChildren(...res.chords.map((c) => {
        const badge = document.createElement("span");
        badge.className = "chord-badge";
        badge.textContent = `${c.bar}:${c.symbol}`;
        return badge;
      }));
      chordsEl.hidden = false;
    }
    const chordText = Array.isArray(res.chords) ? res.chords.map((c) => `${c.bar}:${c.symbol}`).join(" | ") : "";
    const statusSummary = `${res.explanation || "已生成编曲草稿"}${chordText ? ` · 和弦：${chordText}` : ""}`;
    byId("status").textContent = statusSummary;
    dialog.close();
    selectTab("editor");
  } catch (error) {
    statusEl.textContent = `编曲失败：${error.message}`;
  } finally {
    submitBtn.disabled = false;
  }
});

for (const field of ["tempo", "bars", "meter"]) {
  byId(`music-${field}`).onchange = (event) => updateMusicProperty(field, event.target);
}
document.addEventListener("DOMContentLoaded", () => {
  loadRemoteModelSettings();
  refreshLocalMidiHealth();
  const initCatalog = typeof loadInstrumentCatalog === "function"
    ? loadInstrumentCatalog().catch(() => {})
    : Promise.resolve();
  initCatalog.finally(() => {
    loadProjects().catch((error) => { byId("status").textContent = error.message; });
  });
});

function showLocalMidiConfig(config) {
  localMidiConfig = config;
  byId("local-midi-enabled").checked = config.enabled !== false;
  byId("local-midi-base-url").value = config.base_url || "http://127.0.0.1:8010";
  byId("local-midi-timeout").value = config.timeout ?? 90;
  byId("local-midi-use-generate").checked = config.use_for_generate !== false;
  byId("local-midi-fallback").checked = config.fallback_to_arrange !== false;
  updateLocalFootStatus();
}

function updateLocalFootStatus() {
  const statusEl = byId("local-connection-status");
  const footRow = byId("local-foot");
  if (!statusEl || !footRow) return;
  const enabled = localMidiHealth?.enabled ?? localMidiConfig?.enabled ?? true;
  if (!enabled) {
    statusEl.textContent = "已关闭";
    footRow.classList.remove("configured");
  } else if (localMidiHealth?.reachable) {
    statusEl.textContent = "在线";
    footRow.classList.add("configured");
  } else {
    statusEl.textContent = (localMidiConfig?.fallback_to_arrange ?? true) ? "离线·将回退" : "离线";
    footRow.classList.remove("configured");
  }
}

function loadLocalMidiSettings() {
  if (localMidiConfig) return;
  if (!localMidiSettingsRequest) {
    byId("local-midi-settings-status").textContent = "正在读取配置…";
    localMidiSettingsRequest = request("/api/settings/local-midi").then((config) => {
      showLocalMidiConfig(config);
      byId("save-local-midi").disabled = false;
      byId("local-midi-settings-status").textContent = "";
    }).catch((error) => {
      byId("local-midi-settings-status").textContent = `读取失败：${error.message}`;
    }).finally(() => { localMidiSettingsRequest = null; });
  }
  return localMidiSettingsRequest;
}

function renderLocalMidiHealth(data) {
  localMidiHealth = data;
  const el = byId("local-midi-health");
  const unloadButton = byId("unload-local-midi");
  if (unloadButton) unloadButton.disabled = !data?.reachable || !data?.loaded;
  updateLocalFootStatus();
  if (!el) return;
  if (!data?.reachable) {
    el.textContent = `离线（${data?.error || "侧车未启动"}）`;
  } else {
    const meters = Array.isArray(data.supported_meters) && data.supported_meters.length
      ? data.supported_meters.map((m) => m.join("/")).join("、")
      : "4/4";
    const loadedText = data.loaded ? "已加载显存" : "未加载（首次推理按需加载）";
    const vramText = data.vram_total_mb ? `${data.vram_allocated_mb ?? 0} / ${data.vram_total_mb} MiB` : "CPU";
    el.textContent = `在线 · 模型 ${data.model || "未知"} · 设备 ${data.device || "未知"} · ${loadedText} · 显存 ${vramText} · 支持拍号 ${meters}`;
  }
  updateInfillPanel();
}

async function refreshLocalMidiHealth() {
  try {
    const data = await request("/api/local-midi/health");
    renderLocalMidiHealth(data);
  } catch (error) {
    renderLocalMidiHealth({ reachable: false, error: error.message });
  }
}

byId("local-midi-form").onsubmit = async (event) => {
  event.preventDefault();
  const button = byId("save-local-midi");
  if (button.disabled) return;
  button.disabled = true;
  const status = byId("local-midi-settings-status");
  status.textContent = "正在保存…";
  try {
    const config = await request("/api/settings/local-midi", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        enabled: byId("local-midi-enabled").checked,
        base_url: byId("local-midi-base-url").value,
        timeout: byId("local-midi-timeout").valueAsNumber,
        use_for_generate: byId("local-midi-use-generate").checked,
        fallback_to_arrange: byId("local-midi-fallback").checked,
      }),
    });
    showLocalMidiConfig(config);
    status.textContent = "本地引擎配置已保存";
    await refreshLocalMidiHealth();
  } catch (error) {
    status.textContent = `保存失败：${error.message}`;
  } finally {
    button.disabled = false;
  }
};

byId("refresh-local-midi").onclick = async () => {
  const button = byId("refresh-local-midi");
  button.disabled = true;
  byId("local-midi-health").textContent = "正在检测…";
  try {
    await refreshLocalMidiHealth();
  } finally {
    button.disabled = false;
  }
};

byId("unload-local-midi").onclick = async () => {
  const button = byId("unload-local-midi");
  const status = byId("local-midi-settings-status");
  button.disabled = true;
  status.textContent = "正在释放显存…";
  try {
    await post("/api/local-midi/unload", {});
    status.textContent = "已释放本地模型显存";
    await refreshLocalMidiHealth();
  } catch (error) {
    status.textContent = `释放失败：${error.message}`;
  } finally {
    button.disabled = false;
  }
};

function updateInfillStatusControls() {
  if (!current) return;
  const hasVocal = current.score.tracks.some((track) => !track.muted && infillTrackSelection.has(track.role) && isVocalTrack(track));
  byId("infill-vocal-warning").hidden = !hasVocal;
  byId("infill-density-wrap").hidden = localMidiHealth?.controls?.density === false;
  byId("run-infill").disabled = pendingProjects.has(projectId) || savingScore || deletingProject || infillTrackSelection.size === 0;
  const statusEl = byId("infill-status");
  if (!pendingProjects.has(projectId)) {
    if (localMidiHealth && !localMidiHealth.enabled) {
      if (!statusEl.textContent || statusEl.dataset.hint === "1") {
        statusEl.textContent = "提示：请先在「模型设置」中启用本地 MIDI-GPT 引擎";
        statusEl.dataset.hint = "1";
      }
    } else if (statusEl.dataset.hint === "1") {
      statusEl.textContent = "";
      delete statusEl.dataset.hint;
    }
  } else if (statusEl.dataset.hint === "1") {
    delete statusEl.dataset.hint;
  }
}

function updateInfillPanel() {
  const panel = byId("infill-panel");
  if (!panel) return;
  const activeRange = !!current && !!selectedRange && selectedRange[1] > selectedRange[0];
  panel.hidden = !activeRange;
  if (!activeRange) {
    delete byId("infill-status").dataset.hint;
    byId("infill-status").textContent = "";
    return;
  }
  const barTicks = ticksPerBar(current.plan.meter, current.score.ppq);
  const firstBar = Math.floor(selectedRange[0] / barTicks) + 1;
  const lastBar = Math.floor((selectedRange[1] - 1) / barTicks) + 1;
  const barLabel = firstBar === lastBar ? `第 ${firstBar} 小节` : `第 ${firstBar}–${lastBar} 小节`;
  byId("infill-bars-preview").textContent = `AI 选区重绘：将整段重绘${barLabel}`;

  const key = `${projectId}:${current.version ?? 0}:${firstBar}-${lastBar}`;
  if (infillSelectionKey !== key) {
    infillSelectionKey = key;
    infillTrackSelection = new Set();
    const selected = getSelectedTrack();
    const preferred = selected && !selected.muted && !isVocalTrack(selected)
      ? selected
      : current.score.tracks.find((track) => !track.muted && !isVocalTrack(track));
    if (preferred) infillTrackSelection.add(preferred.role);
  }

  const validRoles = new Set(current.score.tracks.filter((track) => !track.muted).map((track) => track.role));
  for (const role of infillTrackSelection) {
    if (!validRoles.has(role)) infillTrackSelection.delete(role);
  }

  const busy = pendingProjects.has(projectId);
  const container = byId("infill-tracks");
  const chips = current.score.tracks.map((track) => {
    const chip = document.createElement("label");
    chip.className = track.muted ? "infill-track-chip disabled" : "infill-track-chip";
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.disabled = !!track.muted || busy;
    checkbox.checked = !track.muted && infillTrackSelection.has(track.role);
    checkbox.onchange = () => {
      if (checkbox.checked) infillTrackSelection.add(track.role);
      else infillTrackSelection.delete(track.role);
      updateInfillStatusControls();
    };
    const suffix = track.muted ? "（静音）" : isVocalTrack(track) ? "（人声）" : "";
    chip.append(checkbox, document.createTextNode(`${track.name}${suffix}`));
    return chip;
  });
  container.replaceChildren(...chips);
  updateInfillStatusControls();
}

byId("run-infill").onclick = async () => {
  const id = projectId;
  const status = byId("infill-status");
  if (!id || !current || !selectedRange || pendingProjects.has(id) || savingScore || deletingProject) return;
  const baseEditRevision = current.editRevision ?? 0;
  const targetTracks = current.score.tracks
    .filter((track) => !track.muted && infillTrackSelection.has(track.role))
    .map((track) => track.role);
  if (!targetTracks.length) {
    delete status.dataset.hint;
    status.textContent = "请至少选择一条目标轨道。";
    return;
  }
  const allowVocal = current.score.tracks.some((track) => infillTrackSelection.has(track.role) && isVocalTrack(track));
  const tempInput = byId("infill-temperature");
  if (!tempInput.checkValidity() || !tempInput.value) {
    delete status.dataset.hint;
    status.textContent = "创意度请输入 0.5–1.5 之间的数值。";
    return;
  }
  const options = { temperature: tempInput.valueAsNumber };
  if (!byId("infill-density-wrap").hidden) options.density = byId("infill-density").value;

  pendingProjects.add(id);
  updateChatControls();
  delete status.dataset.hint;
  status.textContent = "正在调用本地 MIDI-GPT 重绘…";
  try {
    const result = await post(`/api/projects/${id}/infill`, {
      commit: false,
      draft: { plan: structuredClone(current.plan), score: structuredClone(current.score) },
      timeline_range: { start_tick: selectedRange[0], end_tick: selectedRange[1] },
      target_tracks: targetTracks,
      allow_vocal_overwrite: allowVocal,
      options,
    });
    if (projectId !== id) return;
    delete status.dataset.hint;
    status.textContent = "";
    const barLabel = result.bars[0] === result.bars[1] ? `第 ${result.bars[0]} 小节` : `第 ${result.bars[0]}–${result.bars[1]} 小节`;
    const editedDuringWait = (current?.editRevision ?? 0) !== baseEditRevision;
    if (!editedDuringWait || window.confirm("等待 AI 重绘期间你又修改了乐谱。仍要应用重绘结果吗？（应用后可通过撤销恢复）")) {
      applyAiScoreEdit(result.plan, result.score, `AI 选区重绘（${barLabel}）`);
    }
    if (projectId === id) {
      status.textContent = `已重绘${barLabel}（可撤销）`;
    }
  } catch (error) {
    if (projectId === id) {
      delete status.dataset.hint;
      status.textContent = `重绘失败：${error.message}`;
    }
  } finally {
    pendingProjects.delete(id);
    if (projectId === id) updateChatControls();
  }
};
