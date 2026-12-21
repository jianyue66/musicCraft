const pickerDialog = byId("instrument-picker-dialog");
const pickerState = {
  open: false,
  mode: "add",
  track: null,
  trackIndex: 0,
  returnFocus: null,
  category: "all",
  search: "",
  showHidden: false,
};
const libraryState = {
  view: "all",
  category: "all",
  search: "",
};

const NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"];

function midiToNoteLabel(midi) {
  if (typeof midi !== "number" || midi < 0 || midi > 127) return "—";
  const octave = Math.floor(midi / 12) - 1;
  return `${NOTE_NAMES[midi % 12]}${octave}`;
}

function normalizePrefs(raw) {
  return {
    favorites: Array.isArray(raw?.favorites) ? raw.favorites : [],
    hidden: Array.isArray(raw?.hidden) ? raw.hidden : [],
    recent: Array.isArray(raw?.recent) ? raw.recent : [],
  };
}

function applyInstrumentCatalogData(data) {
  if (Array.isArray(data?.categories) && data.categories.length) {
    instrumentCategories = data.categories;
  }
  if (Array.isArray(data?.instruments) && data.instruments.length) {
    instrumentCatalog = data.instruments.map((item) => ({ ...item, name: item.zh_name }));
    for (const item of instrumentCatalog) {
      instruments[item.id] = item;
    }
  }
  if (data?.preferences) {
    instrumentPrefs = normalizePrefs(data.preferences);
  }
}

async function loadInstrumentCatalog() {
  const data = await request("/api/instruments");
  applyInstrumentCatalogData(data);
  if (current?.score && typeof renderTrackCards === "function") {
    renderTrackCards();
  }
  if (!byId("tab-instruments").hidden) {
    renderInstrumentLibrary();
  }
  if (pickerState.open) {
    renderInstrumentPicker();
  }
  return data;
}

async function saveInstrumentPrefs(payload) {
  const data = await request("/api/settings/instruments", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (data?.preferences) {
    instrumentPrefs = normalizePrefs(data.preferences);
  }
  if (pickerState.open) renderInstrumentPicker();
  if (!byId("tab-instruments").hidden) renderInstrumentLibrary();
  return instrumentPrefs;
}

function recordRecentInstrument(id) {
  const recent = [id, ...instrumentPrefs.recent.filter((item) => item !== id)].slice(0, 12);
  instrumentPrefs = { ...instrumentPrefs, recent };
  saveInstrumentPrefs({ recent }).catch(() => {});
}

function matchesInstrumentQuery(spec, query) {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  const cat = getCategorySpec(spec.category);
  const gmStr = typeof spec.gm_program === "number" ? `gm ${spec.gm_program} gm${spec.gm_program} ${spec.gm_program}` : "";
  const haystack = [
    spec.id,
    spec.zh_name,
    spec.name,
    spec.en_name,
    cat?.zh_name,
    cat?.en_name,
    gmStr,
    ...(spec.aliases ?? []),
  ]
    .filter(Boolean)
    .join(" ")
    .toLowerCase();
  return q.split(/\s+/).every((part) => haystack.includes(part));
}

function gmBadgeText(spec) {
  if (spec.is_drum) return "GM Ch.10";
  if (spec.is_vocal) return "DiffSinger 人声";
  if (typeof spec.gm_program === "number") return `GM ${spec.gm_program}`;
  return "";
}

function renderCategoryTabs(container, countsByTab, activeTab, includeSpecialTabs, onSelect) {
  const tabs = [];
  if (includeSpecialTabs) {
    tabs.push({ id: "favorites", label: "★ 收藏", count: countsByTab.get("favorites") ?? 0 });
    tabs.push({ id: "recent", label: "最近", count: countsByTab.get("recent") ?? 0 });
  }
  tabs.push({ id: "all", label: "全部", count: countsByTab.get("all") ?? 0 });
  for (const cat of instrumentCategories) {
    const count = countsByTab.get(cat.id) ?? 0;
    tabs.push({ id: cat.id, label: cat.zh_name, count });
  }
  const nodes = tabs.map((tab) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `instrument-pill${activeTab === tab.id ? " active" : ""}`;
    btn.setAttribute("role", "tab");
    btn.setAttribute("aria-selected", String(activeTab === tab.id));
    btn.textContent = `${tab.label} (${tab.count})`;
    btn.onclick = () => onSelect(tab.id);
    return btn;
  });
  container.replaceChildren(...nodes);
}

function pickerConstraint(spec) {
  const tracks = current?.score?.tracks ?? [];
  const drumTrack = tracks.find((item) => instrumentByTrack(item) === "drums");
  const pitchedCount = tracks.filter((item) => instrumentByTrack(item) !== "drums").length;
  if (pickerState.mode === "add") {
    if (spec.id === "drums" && drumTrack) {
      return { disabled: true, reason: "项目已有鼓组轨道" };
    }
    if (spec.id !== "drums" && pitchedCount >= maxPitchedTracks) {
      return { disabled: true, reason: "已达 15 条旋律轨道上限" };
    }
    return { disabled: false, reason: "" };
  }
  const targetTrack = pickerState.track;
  const currentId = targetTrack ? instrumentByTrack(targetTrack) : "";
  if (spec.id === currentId) return { disabled: false, reason: "" };
  if (spec.id === "drums" && drumTrack && drumTrack !== targetTrack) {
    return { disabled: true, reason: "每个项目最多 1 条鼓组轨道" };
  }
  if (spec.id !== "drums" && currentId === "drums" && pitchedCount >= maxPitchedTracks) {
    return { disabled: true, reason: "已达 15 条旋律轨道上限" };
  }
  return { disabled: false, reason: "" };
}

function openInstrumentPicker({ mode = "add", track = null, trackIndex = 0, returnFocus = null } = {}) {
  if (!pickerDialog) return;
  stopAudition();
  pickerState.open = true;
  pickerState.mode = mode;
  pickerState.track = track;
  pickerState.trackIndex = trackIndex;
  pickerState.returnFocus = returnFocus;
  pickerState.search = "";
  pickerState.category = "all";
  pickerState.showHidden = false;

  const currentId = mode === "change" && track ? instrumentByTrack(track) : null;
  if (currentId && instrumentPrefs.hidden.includes(currentId)) {
    pickerState.showHidden = true;
  }

  byId("instrument-picker-title").textContent = mode === "add" ? "新增轨道 · 选择乐器" : "切换轨道乐器";
  byId("instrument-picker-subtitle").textContent =
    mode === "add"
      ? "点击乐器即可创建轨道并自动命名，右侧 ▶ 可试听音色。"
      : `当前轨道：${track?.name || track?.role || ""}（当前音色：${getInstrumentName(currentId)}）`;
  byId("instrument-picker-search").value = "";
  byId("instrument-picker-show-hidden").checked = pickerState.showHidden;

  renderInstrumentPicker();
  if (!pickerDialog.open) pickerDialog.showModal();
  byId("instrument-picker-search").focus({ preventScroll: true });
}

function closeInstrumentPicker({ restoreFocus = true } = {}) {
  pickerState.open = false;
  stopAudition();
  if (pickerDialog?.open) pickerDialog.close();
  if (restoreFocus && pickerState.returnFocus?.isConnected) {
    pickerState.returnFocus.focus({ preventScroll: true });
  }
}

function selectInstrumentFromPicker(specId) {
  const mode = pickerState.mode;
  const targetTrack = pickerState.track;
  const targetIndex = pickerState.trackIndex;
  closeInstrumentPicker({ restoreFocus: false });
  recordRecentInstrument(specId);
  if (mode === "add") {
    addTrack(specId);
    return;
  }
  if (targetTrack) {
    applyTrackInstrument(targetTrack, specId);
    const updatedCard = byId("track-list")?.children[targetIndex];
    updatedCard?.querySelector(".instrument-picker-trigger")?.focus({ preventScroll: true });
  }
}

function renderInstrumentPicker() {
  const hiddenSet = new Set(instrumentPrefs.hidden);
  const favSet = new Set(instrumentPrefs.favorites);
  const recentOrder = new Map(instrumentPrefs.recent.map((id, idx) => [id, idx]));
  const currentId = pickerState.mode === "change" && pickerState.track ? instrumentByTrack(pickerState.track) : null;

  const baseList = instrumentCatalog.filter((spec) => {
    if (!pickerState.showHidden && hiddenSet.has(spec.id) && spec.id !== currentId) return false;
    return matchesInstrumentQuery(spec, pickerState.search);
  });

  const counts = new Map();
  counts.set("all", baseList.length);
  counts.set("favorites", baseList.filter((spec) => favSet.has(spec.id)).length);
  counts.set("recent", baseList.filter((spec) => recentOrder.has(spec.id)).length);
  for (const cat of instrumentCategories) {
    counts.set(cat.id, baseList.filter((spec) => spec.category === cat.id).length);
  }

  renderCategoryTabs(
    byId("instrument-picker-categories"),
    counts,
    pickerState.category,
    true,
    (tabId) => {
      pickerState.category = tabId;
      renderInstrumentPicker();
    },
  );

  let items = baseList;
  if (pickerState.category === "favorites") {
    items = baseList.filter((spec) => favSet.has(spec.id));
  } else if (pickerState.category === "recent") {
    items = baseList
      .filter((spec) => recentOrder.has(spec.id))
      .sort((a, b) => recentOrder.get(a.id) - recentOrder.get(b.id));
  } else if (pickerState.category !== "all") {
    items = baseList.filter((spec) => spec.category === pickerState.category);
  }

  const grid = byId("instrument-picker-grid");
  if (!items.length) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = pickerState.category === "recent" && !pickerState.search
      ? "暂无最近使用的乐器，选用任意音色后会自动记录在这里。"
      : "没有匹配的乐器，请更换关键词或勾选「显示已隐藏」。";
    grid.replaceChildren(empty);
    return;
  }

  const cards = items.map((spec) => {
    const constraint = pickerConstraint(spec);
    const isSelected = spec.id === currentId;
    const isFav = favSet.has(spec.id);
    const isHidden = hiddenSet.has(spec.id);
    const cat = getCategorySpec(spec.category);

    const card = document.createElement("div");
    card.className = `instrument-card${isSelected ? " selected" : ""}${constraint.disabled ? " disabled" : ""}${isHidden ? " is-hidden" : ""}`;
    card.setAttribute("role", "option");
    card.setAttribute("aria-selected", String(isSelected));
    card.setAttribute("aria-disabled", String(constraint.disabled));
    card.tabIndex = constraint.disabled ? -1 : 0;
    card.title = constraint.disabled ? constraint.reason : `${spec.zh_name} (${spec.en_name})`;

    const swatch = document.createElement("span");
    swatch.className = "instrument-card-swatch";
    swatch.style.background = spec.color;

    const info = document.createElement("div");
    info.className = "instrument-card-info";
    const titleRow = document.createElement("div");
    titleRow.className = "instrument-card-title";
    const zh = document.createElement("strong");
    zh.textContent = spec.zh_name;
    const badge = document.createElement("span");
    badge.className = "instrument-badge";
    badge.textContent = gmBadgeText(spec);
    titleRow.append(zh, badge);
    if (isHidden) {
      const hiddenBadge = document.createElement("span");
      hiddenBadge.className = "instrument-badge muted";
      hiddenBadge.textContent = "已隐藏";
      titleRow.append(hiddenBadge);
    }

    const subRow = document.createElement("div");
    subRow.className = "instrument-card-sub";
    subRow.textContent = constraint.disabled ? constraint.reason : `${cat?.zh_name ?? ""} · ${spec.en_name}`;
    info.append(titleRow, subRow);

    const actions = document.createElement("div");
    actions.className = "instrument-card-actions";

    const previewBtn = document.createElement("button");
    previewBtn.type = "button";
    previewBtn.className = "instrument-icon-btn";
    previewBtn.textContent = "▶";
    previewBtn.title = `试听 ${spec.zh_name}`;
    previewBtn.setAttribute("aria-label", `试听 ${spec.zh_name}`);
    previewBtn.onclick = (event) => {
      event.stopPropagation();
      auditionInstrument(spec.id, "single");
    };

    const favBtn = document.createElement("button");
    favBtn.type = "button";
    favBtn.className = `instrument-icon-btn${isFav ? " active" : ""}`;
    favBtn.textContent = isFav ? "★" : "☆";
    favBtn.title = isFav ? "取消收藏" : "收藏此乐器";
    favBtn.setAttribute("aria-label", isFav ? `取消收藏 ${spec.zh_name}` : `收藏 ${spec.zh_name}`);
    favBtn.setAttribute("aria-pressed", String(isFav));
    favBtn.onclick = async (event) => {
      event.stopPropagation();
      const nextFavs = isFav
        ? instrumentPrefs.favorites.filter((id) => id !== spec.id)
        : [...instrumentPrefs.favorites, spec.id];
      try {
        await saveInstrumentPrefs({ favorites: nextFavs });
      } catch (error) {
        byId("instrument-picker-hint").textContent = error.message;
      }
    };

    actions.append(previewBtn, favBtn);
    card.append(swatch, info, actions);

    const activate = () => {
      if (constraint.disabled) return;
      selectInstrumentFromPicker(spec.id);
    };
    card.onclick = activate;
    card.onkeydown = (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        activate();
      }
    };
    return card;
  });

  grid.replaceChildren(...cards);
}

function renderInstrumentLibrary() {
  const hiddenSet = new Set(instrumentPrefs.hidden);
  const favSet = new Set(instrumentPrefs.favorites);
  byId("instrument-library-summary").textContent =
    `共 ${instrumentCatalog.length} 种音色 · 已收藏 ${favSet.size} · 已隐藏 ${hiddenSet.size}`;

  const viewFiltered = instrumentCatalog.filter((spec) => {
    if (libraryState.view === "favorites" && !favSet.has(spec.id)) return false;
    if (libraryState.view === "hidden" && !hiddenSet.has(spec.id)) return false;
    return matchesInstrumentQuery(spec, libraryState.search);
  });

  const counts = new Map();
  counts.set("all", viewFiltered.length);
  for (const cat of instrumentCategories) {
    counts.set(cat.id, viewFiltered.filter((spec) => spec.category === cat.id).length);
  }
  renderCategoryTabs(
    byId("instrument-library-categories"),
    counts,
    libraryState.category,
    false,
    (tabId) => {
      libraryState.category = tabId;
      renderInstrumentLibrary();
    },
  );

  const items = libraryState.category === "all"
    ? viewFiltered
    : viewFiltered.filter((spec) => spec.category === libraryState.category);

  const list = byId("instrument-library-list");
  if (!items.length) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = "当前筛选条件下没有乐器。";
    list.replaceChildren(empty);
    return;
  }

  const cards = items.map((spec) => {
    const isFav = favSet.has(spec.id);
    const isHidden = hiddenSet.has(spec.id);
    const cat = getCategorySpec(spec.category);

    const item = document.createElement("div");
    item.className = `library-instrument-card${isHidden ? " is-hidden" : ""}`;

    const head = document.createElement("div");
    head.className = "library-instrument-head";
    const swatch = document.createElement("span");
    swatch.className = "instrument-card-swatch";
    swatch.style.background = spec.color;
    const titles = document.createElement("div");
    titles.className = "library-instrument-titles";
    const zh = document.createElement("strong");
    zh.textContent = spec.zh_name;
    const en = document.createElement("small");
    en.textContent = `${cat?.zh_name ?? ""} · ${spec.en_name}`;
    titles.append(zh, en);
    head.append(swatch, titles);

    const badges = document.createElement("div");
    badges.className = "library-instrument-badges";
    const addBadge = (text, extraClass = "") => {
      const span = document.createElement("span");
      span.className = `instrument-badge${extraClass ? ` ${extraClass}` : ""}`;
      span.textContent = text;
      badges.append(span);
    };
    addBadge(gmBadgeText(spec));
    if (Array.isArray(spec.pitch_range) && spec.pitch_range.length === 2 && !spec.is_drum) {
      addBadge(`音域 ${midiToNoteLabel(spec.pitch_range[0])}–${midiToNoteLabel(spec.pitch_range[1])}`);
    }
    if (spec.is_vocal) {
      addBadge("AI 人声调音");
    } else if (spec.midigpt_merged) {
      addBadge("MIDI-GPT 同族映射", "muted");
    } else {
      addBadge("MIDI-GPT 独立音色", "ok");
    }
    if (isHidden) {
      addBadge("已从选择器隐藏", "warn");
    }

    const actions = document.createElement("div");
    actions.className = "library-instrument-actions";

    const auditionBtn = document.createElement("button");
    auditionBtn.type = "button";
    auditionBtn.className = "secondary";
    auditionBtn.textContent = "▶ 试听短句";
    auditionBtn.onclick = () => auditionInstrument(spec.id, "phrase");

    const favBtn = document.createElement("button");
    favBtn.type = "button";
    favBtn.className = `secondary${isFav ? " active-star" : ""}`;
    favBtn.textContent = isFav ? "★ 已收藏" : "☆ 收藏";
    favBtn.setAttribute("aria-pressed", String(isFav));
    favBtn.onclick = async () => {
      const status = byId("instrument-library-status");
      const nextFavs = isFav
        ? instrumentPrefs.favorites.filter((id) => id !== spec.id)
        : [...instrumentPrefs.favorites, spec.id];
      try {
        await saveInstrumentPrefs({ favorites: nextFavs });
        status.textContent = isFav ? `已取消收藏「${spec.zh_name}」` : `已收藏「${spec.zh_name}」`;
      } catch (error) {
        status.textContent = error.message;
      }
    };

    const hideBtn = document.createElement("button");
    hideBtn.type = "button";
    hideBtn.className = "secondary";
    hideBtn.textContent = isHidden ? "恢复显示" : "隐藏";
    hideBtn.onclick = async () => {
      const status = byId("instrument-library-status");
      const nextHidden = isHidden
        ? instrumentPrefs.hidden.filter((id) => id !== spec.id)
        : [...instrumentPrefs.hidden, spec.id];
      try {
        await saveInstrumentPrefs({ hidden: nextHidden });
        status.textContent = isHidden ? `已在选择器中显示「${spec.zh_name}」` : `已在选择器中隐藏「${spec.zh_name}」`;
      } catch (error) {
        status.textContent = error.message;
      }
    };

    actions.append(auditionBtn, favBtn, hideBtn);
    item.append(head, badges, actions);
    return item;
  });

  list.replaceChildren(...cards);
}

// Wire picker modal controls
byId("close-instrument-picker").onclick = () => closeInstrumentPicker();
byId("cancel-instrument-picker").onclick = () => closeInstrumentPicker();
byId("instrument-picker-search").oninput = (event) => {
  pickerState.search = event.target.value;
  if (pickerState.search.trim() && (pickerState.category === "favorites" || pickerState.category === "recent")) {
    pickerState.category = "all";
  }
  renderInstrumentPicker();
};
byId("instrument-picker-show-hidden").onchange = (event) => {
  pickerState.showHidden = event.target.checked;
  renderInstrumentPicker();
};
pickerDialog?.addEventListener("cancel", (event) => {
  event.preventDefault();
  closeInstrumentPicker();
});
pickerDialog?.addEventListener("click", (event) => {
  if (event.target === pickerDialog) closeInstrumentPicker();
});

// Wire sidebar Instrument Library page
byId("instrument-library-settings").onclick = () => {
  stopAudition();
  if (!toggleUtilityTab("instruments")) return;
  loadInstrumentCatalog().catch((error) => {
    byId("instrument-library-status").textContent = `读取失败：${error.message}`;
  });
};
byId("instrument-library-search").oninput = (event) => {
  libraryState.search = event.target.value;
  renderInstrumentLibrary();
};
document.querySelectorAll("[data-library-view]").forEach((button) => {
  button.onclick = () => {
    libraryState.view = button.dataset.libraryView;
    document.querySelectorAll("[data-library-view]").forEach((el) => {
      el.classList.toggle("active", el === button);
    });
    renderInstrumentLibrary();
  };
});
byId("instrument-library-reset").onclick = async () => {
  const status = byId("instrument-library-status");
  status.textContent = "正在恢复默认配置…";
  try {
    await saveInstrumentPrefs({ reset: true });
    status.textContent = "已恢复默认收藏与显示设置";
  } catch (error) {
    status.textContent = error.message;
  }
};
