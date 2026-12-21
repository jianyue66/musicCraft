/* Vocal Lyric Studio: Phrase-slot editor + full-auto AI lyricist + human-in-the-loop AI copilot */

const LYRIC_NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"];
let lyricAnalysisCache = null;

function lyricPitchLabel(pitch) {
  return `${LYRIC_NOTE_NAMES[((pitch % 12) + 12) % 12]}${Math.floor(pitch / 12) - 1}`;
}

function getLockedPhraseSet(track) {
  return new Set(Array.isArray(track?.locked_phrases) ? track.locked_phrases : []);
}

function setPhraseLocked(track, phraseId, locked) {
  const set = getLockedPhraseSet(track);
  if (locked) set.add(phraseId);
  else set.delete(phraseId);
  track.locked_phrases = [...set];
}

function applyTokensToPhrase(track, phrase, tokens) {
  if (!track || !phrase?.slots || !Array.isArray(tokens)) return;
  const byId = new Map(track.notes.map((n) => [n.id, n]));
  phrase.slots.forEach((slot, idx) => {
    const note = byId.get(slot.note_id);
    if (!note || idx >= tokens.length) return;
    const tok = String(tokens[idx] ?? "").trim();
    note.vocal = { ...note.vocal, lyric: tok, pinyin: "" };
  });
  markScoreDirty("应用 AI 歌词");
  renderScore();
  refreshLyricStudio().catch(() => {});
}

function isLyricPageVisible() {
  const tab = byId("tab-lyrics");
  return !!tab && !tab.hidden;
}

function getVocalTracks() {
  return (current?.score?.tracks ?? []).filter((t) => isVocalTrack(t));
}

function getLyricStudioTrack() {
  const vocalTracks = getVocalTracks();
  if (!vocalTracks.length) return null;
  const selected = getSelectedTrack();
  if (selected && isVocalTrack(selected)) return selected;
  const select = byId("lyric-track-select");
  if (select?.value) {
    const found = vocalTracks.find((t) => t.role === select.value);
    if (found) return found;
  }
  return vocalTracks[0];
}

function syncLyricPageHeader() {
  const select = byId("lyric-track-select");
  const badge = byId("lyric-bank-badge");
  const emptyBox = byId("lyric-studio-empty");
  const emptyText = byId("lyric-studio-empty-text");
  const addBtn = byId("lyric-add-vocal-track");
  const body = byId("lyric-studio-panel");
  const vocalTracks = getVocalTracks();
  const track = getLyricStudioTrack();

  if (select) {
    select.replaceChildren(...vocalTracks.map((t) => new Option(`${t.name}（${t.notes.length} 音符）`, t.role)));
    select.disabled = !vocalTracks.length;
    if (track) select.value = track.role;
  }

  if (badge) {
    const bank = track && typeof selectedVoiceBank === "function" ? selectedVoiceBank(track) : null;
    if (!track) {
      badge.className = "vocal-bank-badge";
      badge.textContent = "";
    } else if (bank) {
      badge.className = "vocal-bank-badge ok";
      badge.textContent = `DiffSinger AI · ${bank.name}`;
    } else {
      badge.className = "vocal-bank-badge warn";
      badge.textContent = "内置实时预览（未选音源）";
    }
  }

  if (!project) {
    if (emptyBox) emptyBox.hidden = false;
    if (emptyText) emptyText.textContent = "请先在左侧选择或新建一个音乐项目。";
    if (addBtn) addBtn.hidden = true;
    if (body) body.hidden = true;
    return null;
  }
  if (!track) {
    if (emptyBox) emptyBox.hidden = false;
    if (emptyText) emptyText.textContent = "当前项目还没有人声轨道。新建一条人声轨后即可在此填词。";
    if (addBtn) addBtn.hidden = false;
    if (body) body.hidden = true;
    return null;
  }
  if (!track.notes.length) {
    if (emptyBox) emptyBox.hidden = false;
    if (emptyText) emptyText.textContent = `人声轨道「${track.name}」还没有音符，请先到 MIDI 编辑器绘制旋律或让 AI 助手生成旋律。`;
    if (addBtn) addBtn.hidden = true;
    if (body) body.hidden = true;
    return null;
  }
  if (emptyBox) emptyBox.hidden = true;
  if (body) body.hidden = false;
  return track;
}

async function refreshLyricStudio() {
  if (!isLyricPageVisible()) return;
  const list = byId("lyric-studio-phrases");
  const status = byId("lyric-studio-status");
  const track = syncLyricPageHeader();
  if (!track) {
    if (list) list.replaceChildren();
    return;
  }
  try {
    const analysis = await post("/api/vocal/lyrics/analyze", {
      notes: track.notes,
      tempo: current.plan?.tempo ?? 120,
      ppq: current.score?.ppq ?? 480,
      locked_phrases: track.locked_phrases ?? [],
    });
    lyricAnalysisCache = analysis;
    renderLyricStudio(analysis, track);
    if (status) {
      const shared = analysis.common_rhyme_ids || [];
      status.textContent = shared.length
        ? `共 ${analysis.phrases.length} 个乐句 · 整段句尾可能同韵（${shared.join("、")}）`
        : `共 ${analysis.phrases.length} 个乐句 · 在格子内输入汉字自动跳格，输入 '-' 设为延音`;
    }
  } catch (error) {
    if (status) status.textContent = `分析失败：${error.message}`;
  }
}

function hideLyricAssistPopover() {
  const pop = byId("lyric-assist-popover");
  if (pop) {
    pop.hidden = true;
    pop.replaceChildren();
  }
}

async function previewSinglePhraseFromStudio(phrase) {
  const track = getLyricStudioTrack();
  if (!track || !phrase?.slots?.length) return;
  if (typeof isDiffSingerTrack === "function" && isDiffSingerTrack(track) && typeof vocalAuditionMode !== "undefined" && vocalAuditionMode === "ai") {
    if (typeof vocalPhrasePlan !== "undefined") {
      const match = vocalPhrasePlan.find((p) => p.id === phrase.id);
      if (match && typeof renderAndPreviewPhrase === "function") {
        await renderAndPreviewPhrase(match);
        return;
      }
    }
  }
  // Real-time fallback: audition phrase notes sequentially via preview/synth
  stopPlayback();
  stopAudition();
  const Audio = window.AudioContext || window.webkitAudioContext;
  if (!Audio) return;
  const context = new Audio();
  const state = auditionState = { context, timer: 0 };
  try {
    await context.resume();
    if (auditionState !== state) return;
    const master = context.createGain();
    master.connect(context.destination);
    const secondsPerTick = 60 / (current?.plan?.tempo ?? 120) / (current?.score?.ppq ?? 480);
    const baseTick = phrase.start_tick;
    const baseTime = context.currentTime + 0.03;
    const byIdMap = new Map(track.notes.map((n) => [n.id, n]));
    for (const slot of phrase.slots) {
      const note = byIdMap.get(slot.note_id);
      if (!note) continue;
      const start = baseTime + (note.tick - baseTick) * secondsPerTick;
      const dur = Math.max(0.05, note.duration * secondsPerTick);
      if (typeof scheduleSynthVocal === "function") {
        scheduleSynthVocal(context, master, track, note, start, 0, dur);
      }
    }
    const totalMs = Math.max(400, (phrase.end_tick - baseTick) * secondsPerTick * 1000 + 300);
    state.timer = setTimeout(() => { if (auditionState === state) stopAudition(); }, totalMs);
  } catch {
    if (auditionState === state) stopAudition();
  }
}

async function requestPhraseAssist(phrase, action) {
  const track = getLyricStudioTrack();
  const status = byId("lyric-studio-status");
  const pop = byId("lyric-assist-popover");
  if (!track || !pop) return;
  if (status) status.textContent = `正在请求 AI 辅助（${phrase.id}）…`;
  pop.hidden = true;
  try {
    const res = await post("/api/vocal/lyrics/assist", {
      notes: track.notes,
      tempo: current.plan?.tempo ?? 120,
      ppq: current.score?.ppq ?? 480,
      phrase_id: phrase.id,
      action,
    });
    if (action === "polish" && Array.isArray(res.tokens)) {
      applyTokensToPhrase(track, phrase, res.tokens);
      if (status) status.textContent = `已完成「${phrase.id}」顺句润色`;
      return;
    }
    if (action === "variants" && Array.isArray(res.variants)) {
      const title = document.createElement("strong");
      title.textContent = `${phrase.id} · 选择 AI 灵感候选：`;
      const closeBtn = document.createElement("button");
      closeBtn.type = "button";
      closeBtn.className = "icon-button";
      closeBtn.textContent = "✕";
      closeBtn.onclick = hideLyricAssistPopover;
      const header = document.createElement("div");
      header.className = "lyric-assist-header";
      header.append(title, closeBtn);
      const list = document.createElement("div");
      list.className = "lyric-assist-options";
      for (const variant of res.variants) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "secondary";
        btn.textContent = variant.join("");
        btn.onclick = () => {
          hideLyricAssistPopover();
          applyTokensToPhrase(track, phrase, variant);
          if (status) status.textContent = `已替换为候选句：${variant.join("")}`;
        };
        list.append(btn);
      }
      if (!res.variants.length) list.textContent = "未生成有效候选句，请重试。";
      pop.replaceChildren(header, list);
      pop.hidden = false;
      if (status) status.textContent = "请选择一条候选句";
      return;
    }
    if (action === "rhyme_suggest" && Array.isArray(res.suggestions)) {
      const title = document.createElement("strong");
      title.textContent = `${phrase.id} · ${res.rhyme_name ? `「${res.rhyme_name}」` : ""}押韵词推荐：`;
      const closeBtn = document.createElement("button");
      closeBtn.type = "button";
      closeBtn.className = "icon-button";
      closeBtn.textContent = "✕";
      closeBtn.onclick = hideLyricAssistPopover;
      const header = document.createElement("div");
      header.className = "lyric-assist-header";
      header.append(title, closeBtn);
      const list = document.createElement("div");
      list.className = "lyric-assist-options";
      for (const word of res.suggestions) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "secondary";
        btn.textContent = word;
        btn.onclick = () => {
          const chars = Array.from(word);
          const nonSustainSlots = phrase.slots.filter((s) => s.lyric !== "-");
          const targetSlots = nonSustainSlots.slice(-chars.length);
          const byIdMap = new Map(track.notes.map((n) => [n.id, n]));
          targetSlots.forEach((slot, idx) => {
            const note = byIdMap.get(slot.note_id);
            if (note) note.vocal = { ...note.vocal, lyric: chars[idx], pinyin: "" };
          });
          hideLyricAssistPopover();
          markScoreDirty("填入押韵词");
          renderScore();
          refreshLyricStudio().catch(() => {});
          if (status) status.textContent = `已将句尾填入「${word}」`;
        };
        list.append(btn);
      }
      pop.replaceChildren(header, list);
      pop.hidden = false;
      if (status) status.textContent = "点击推荐词可直接填入句尾";
    }
  } catch (error) {
    if (status) status.textContent = `AI 辅助失败：${error.message}`;
  }
}

function renderLyricStudio(analysis, track = getLyricStudioTrack()) {
  const container = byId("lyric-studio-phrases");
  if (!container) return;
  if (!track || !analysis?.phrases?.length) {
    container.replaceChildren();
    return;
  }
  const lockedSet = getLockedPhraseSet(track);
  const notesById = new Map(track.notes.map((n) => [n.id, n]));

  const rows = analysis.phrases.map((phrase, phraseIndex) => {
    const row = document.createElement("div");
    row.className = `lyric-phrase-row${lockedSet.has(phrase.id) ? " is-locked" : ""}`;

    const header = document.createElement("div");
    header.className = "lyric-header-row";

    const lockBtn = document.createElement("button");
    lockBtn.type = "button";
    lockBtn.className = "secondary lyric-lock-btn";
    const isLocked = lockedSet.has(phrase.id);
    lockBtn.textContent = isLocked ? "🔒 已锁" : "🔓 锁定";
    lockBtn.title = isLocked ? "点击解锁，允许 AI 改写本句" : "锁定本句，AI 续写时保留";
    lockBtn.onclick = () => {
      setPhraseLocked(track, phrase.id, !isLocked);
      markScoreDirty("切换乐句锁定");
      refreshLyricStudio().catch(() => {});
    };

    const info = document.createElement("span");
    info.className = "lyric-phrase-info";
    info.textContent = `第 ${phraseIndex + 1} 句 · ${phrase.slot_count} 音符`;

    const playBtn = document.createElement("button");
    playBtn.type = "button";
    playBtn.className = "secondary";
    playBtn.textContent = "▶ 试听";
    playBtn.onclick = () => previewSinglePhraseFromStudio(phrase).catch(() => {});

    const aiGroup = document.createElement("div");
    aiGroup.className = "lyric-ai-row";
    const variantsBtn = document.createElement("button");
    variantsBtn.type = "button";
    variantsBtn.className = "secondary";
    variantsBtn.textContent = "✦ 换句";
    variantsBtn.onclick = () => requestPhraseAssist(phrase, "variants");

    const rhymeBtn = document.createElement("button");
    rhymeBtn.type = "button";
    rhymeBtn.className = "secondary";
    rhymeBtn.textContent = "韵 · 联想";
    rhymeBtn.onclick = () => requestPhraseAssist(phrase, "rhyme_suggest");

    const polishBtn = document.createElement("button");
    polishBtn.type = "button";
    polishBtn.className = "secondary";
    polishBtn.textContent = "✦ 顺句";
    polishBtn.onclick = () => requestPhraseAssist(phrase, "polish");
    aiGroup.append(variantsBtn, rhymeBtn, polishBtn);

    const rhymeBadge = document.createElement("span");
    rhymeBadge.className = "lyric-rhyme-badge";
    if (phrase.rhyme_info) {
      const rName = phrase.rhyme_info.rhyme_names?.[0] || "未收录";
      const tone = phrase.rhyme_info.tones?.[0] || "";
      rhymeBadge.textContent = `${phrase.rhyme_info.char} · ${rName}${tone ? `(${tone})` : ""}`;
    } else {
      rhymeBadge.textContent = "暂无韵脚";
    }

    header.append(lockBtn, info, playBtn, rhymeBadge, aiGroup);
    row.append(header);

    const grid = document.createElement("div");
    grid.className = "lyric-slots-grid";
    const slotInputs = [];

    phrase.slots.forEach((slot, slotIndex) => {
      const cell = document.createElement("div");
      cell.className = `lyric-slot-cell${slot.is_long ? " is-long" : ""}`;

      const pitch = document.createElement("span");
      pitch.className = "lyric-pitch-badge";
      pitch.textContent = `${lyricPitchLabel(slot.pitch)}${slot.is_long ? "·长" : ""}`;

      const input = document.createElement("input");
      input.type = "text";
      input.maxLength = 16;
      input.className = "lyric-slot-input";
      input.value = slot.lyric || "";
      input.placeholder = slot.is_long ? "-" : "字";
      input.dataset.slotIndex = String(slotIndex);

      let composing = false;
      input.addEventListener("compositionstart", () => { composing = true; });
      input.addEventListener("compositionend", () => {
        composing = false;
        input.dispatchEvent(new Event("input"));
      });
      input.addEventListener("input", () => {
        if (composing) return;
        const val = input.value.trim();
        const note = notesById.get(slot.note_id);
        if (note) {
          note.vocal = { ...note.vocal, lyric: val, pinyin: "" };
          markScoreDirty("编辑歌词");
          renderNotes();
          if (typeof scheduleRefreshVocalPhrasePlan === "function") scheduleRefreshVocalPhrasePlan();
        }
        if (/^[\u3400-\u9fff\uf900-\ufaff]$/.test(val) || val === "-" || val === "ー") {
          const next = slotInputs[slotIndex + 1];
          if (next) next.focus();
        }
      });
      input.addEventListener("keydown", (event) => {
        if (event.key === "Backspace" && !input.value && slotIndex > 0) {
          slotInputs[slotIndex - 1].focus();
        }
      });

      slotInputs.push(input);
      cell.append(pitch, input);

      if (Array.isArray(slot.polyphones) && slot.polyphones.length > 1) {
        const polyBtn = document.createElement("button");
        polyBtn.type = "button";
        polyBtn.className = "lyric-polyphone-btn";
        polyBtn.textContent = slot.pinyin || slot.polyphones[0];
        polyBtn.title = `多音字切换：${slot.polyphones.join(" / ")}`;
        polyBtn.onclick = () => {
          const note = notesById.get(slot.note_id);
          if (!note) return;
          const currentReading = note.vocal?.pinyin || slot.polyphones[0];
          const nextIdx = (slot.polyphones.indexOf(currentReading) + 1) % slot.polyphones.length;
          const nextReading = slot.polyphones[nextIdx];
          note.vocal = { ...note.vocal, pinyin: nextReading };
          polyBtn.textContent = nextReading;
          markScoreDirty("切换多音字读音");
          renderNotes();
        };
        cell.append(polyBtn);
      }

      grid.append(cell);
    });

    row.append(grid);
    if (phrase.tone_warning) {
      const warn = document.createElement("small");
      warn.className = "lyric-tone-warning";
      warn.textContent = `提示：${phrase.tone_warning}`;
      row.append(warn);
    }
    return row;
  });

  container.replaceChildren(...rows);
}

async function runAutoLyrics(onlyUnlocked) {
  const track = getLyricStudioTrack();
  const status = byId("lyric-studio-status");
  if (!track || !isVocalTrack(track) || !track.notes.length) return;
  const genBtn = byId("lyric-ai-generate");
  const fillBtn = byId("lyric-ai-fill-unlocked");
  if (genBtn) genBtn.disabled = true;
  if (fillBtn) fillBtn.disabled = true;
  if (status) status.textContent = "AI 正在根据旋律乐句槽位创作歌词…";
  try {
    const res = await post("/api/vocal/lyrics/generate", {
      notes: track.notes,
      tempo: current.plan?.tempo ?? 120,
      ppq: current.score?.ppq ?? 480,
      locked_phrases: onlyUnlocked ? (track.locked_phrases ?? []) : [],
      theme: byId("lyric-ai-theme")?.value.trim() ?? "",
      style: byId("lyric-ai-style")?.value ?? "pop",
      rhyme_department: byId("lyric-ai-rhyme")?.value.trim() ?? "",
      auto_sustain: byId("lyric-ai-sustain")?.checked ?? true,
    });
    const generated = res.generated || {};
    const phrases = Array.isArray(res.phrases) && res.phrases.length ? res.phrases : (lyricAnalysisCache?.phrases || []);
    const byIdMap = new Map(track.notes.map((n) => [n.id, n]));
    let filledCount = 0;
    for (const phrase of phrases) {
      const tokens = generated[phrase.id];
      if (!Array.isArray(tokens)) continue;
      phrase.slots.forEach((slot, idx) => {
        const note = byIdMap.get(slot.note_id);
        if (note && idx < tokens.length) {
          note.vocal = { ...note.vocal, lyric: tokens[idx], pinyin: "" };
          filledCount++;
        }
      });
    }
    stopPlayback();
    markScoreDirty("AI 自动填词");
    renderScore();
    await refreshLyricStudio();
    if (status) status.textContent = `✦ 已完成 AI 填词（共写入 ${filledCount} 个音符）`;
  } catch (error) {
    if (status) status.textContent = `AI 填词失败：${error.message}`;
  } finally {
    if (genBtn) genBtn.disabled = false;
    if (fillBtn) fillBtn.disabled = false;
  }
}

byId("lyric-studio-toggle")?.addEventListener("click", () => {
  selectTab("lyrics");
});

byId("lyric-track-select")?.addEventListener("change", (event) => {
  const role = event.target.value;
  if (!current || !role) return;
  current.trackRole = role;
  resetNoteSelection();
  renderScore();
  refreshLyricStudio().catch(() => {});
});

byId("lyric-play-track")?.addEventListener("click", () => {
  if (current?.score && typeof playheadTick === "number" && playheadTick >= current.score.length_ticks && typeof setPlayhead === "function") {
    setPlayhead(0);
  }
  startPlayback();
});
byId("lyric-stop-track")?.addEventListener("click", () => stopPlayback("已停止"));
byId("lyric-save-btn")?.addEventListener("click", () => byId("save-project")?.click());
byId("lyric-go-editor")?.addEventListener("click", () => selectTab("editor"));
byId("lyric-add-vocal-track")?.addEventListener("click", () => {
  if (typeof addTrack === "function") addTrack("vocal");
  refreshLyricStudio().catch(() => {});
});

byId("lyric-drawer-toggle")?.addEventListener("click", () => {
  const drawer = byId("lyric-side-drawer");
  const body = byId("lyric-studio-panel");
  const btn = byId("lyric-drawer-toggle");
  if (!drawer || !body || !btn) return;
  const nextHidden = !drawer.hidden;
  drawer.hidden = nextHidden;
  body.classList.toggle("drawer-collapsed", nextHidden);
  btn.setAttribute("aria-expanded", String(!nextHidden));
});

let lyricRhymeLoaded = false;
async function ensureLyricRhymeDepartments() {
  if (lyricRhymeLoaded) return;
  const select = byId("lyric-rhyme-dept");
  const status = byId("lyric-rhyme-status");
  if (!select) return;
  try {
    const { departments } = await request("/api/rhyme/departments");
    select.replaceChildren(new Option("选择中华新韵韵部…", ""));
    for (const dept of departments) {
      select.add(new Option(`${dept.name} · ${dept.finals.join("、")}`, dept.id));
    }
    lyricRhymeLoaded = true;
  } catch (error) {
    if (status) status.textContent = error.message;
  }
}

document.querySelectorAll(".lyric-drawer-tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    const target = btn.dataset.lyricDrawer;
    document.querySelectorAll(".lyric-drawer-tab").forEach((item) => {
      const active = item.dataset.lyricDrawer === target;
      item.classList.toggle("active", active);
      item.setAttribute("aria-selected", String(active));
    });
    document.querySelectorAll("[data-lyric-drawer-panel]").forEach((panel) => {
      panel.hidden = panel.dataset.lyricDrawerPanel !== target;
    });
    if (target === "rhyme") ensureLyricRhymeDepartments().catch(() => {});
  });
});

byId("lyric-rhyme-search")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  const char = byId("lyric-rhyme-char")?.value.trim();
  const status = byId("lyric-rhyme-status");
  const results = byId("lyric-rhyme-results");
  if (!char || !results) return;
  if (status) status.textContent = "查询中…";
  results.replaceChildren();
  try {
    const { entries } = await request(`/api/rhyme/character?${new URLSearchParams({ char })}`);
    for (const entry of entries) {
      const p = document.createElement("p");
      const details = [...entry.sections, ...entry.notes].join("、");
      p.textContent = `${entry.char} · ${entry.rhyme_name} · ${entry.pingze}（${details}）`;
      results.append(p);
    }
    if (status) status.textContent = entries.length ? `找到 ${entries.length} 条读音记录` : `韵书未收录「${char}」`;
  } catch (error) {
    if (status) status.textContent = error.message;
  }
});

byId("lyric-rhyme-dept")?.addEventListener("change", async (event) => {
  const id = event.target.value;
  const status = byId("lyric-rhyme-status");
  const results = byId("lyric-rhyme-results");
  if (!id || !results) return;
  if (status) status.textContent = "读取韵部…";
  results.replaceChildren();
  try {
    const { department, entries } = await request(`/api/rhyme/department/${id}`);
    const tones = ["", "阴平", "阳平", "上声", "去声"];
    for (let tone = 1; tone <= 4; tone++) {
      const chars = entries.filter((entry) => entry.tone === tone).map((entry) => entry.char).join("");
      if (!chars) continue;
      const p = document.createElement("p");
      p.textContent = `${tones[tone]}：${chars}`;
      results.append(p);
    }
    if (status) status.textContent = `${department.name} · ${department.finals.join("、")}`;
  } catch (error) {
    if (status) status.textContent = error.message;
  }
});

byId("lyric-ai-generate")?.addEventListener("click", () => runAutoLyrics(false));
byId("lyric-ai-fill-unlocked")?.addEventListener("click", () => runAutoLyrics(true));
