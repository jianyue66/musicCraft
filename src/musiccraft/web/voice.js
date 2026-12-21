const voiceDefaults = {
  lyric: "", pinyin: "", cents: 0, volume: 100, glide_in: 0, glide_out: 0,
  vibrato_depth: 0, vibrato_rate: 5,
};
const voiceManifests = new Map();
const pronunciationCache = new Map();
const pendingPronunciations = new Map();
const rhymeCharCache = new Map();
const expandedVoiceBanks = new Set();
let vocalAuditionMode = "realtime"; // "realtime" | "ai"
let vocalAuditionAutoSetForBank = null;
let vocalFxEnabled = true;
let vocalPhrasePlan = [];
let vocalPhraseTimer = 0;
let vocalRendering = false;
const vocalRenderingIds = new Set();

const resolvedPinyinMap = new Map();

function automaticPronunciation(lyric) {
  if (!lyric) return Promise.resolve("");
  if (!pronunciationCache.has(lyric)) {
    if (!pendingPronunciations.size) queueMicrotask(fetchPronunciations);
    pronunciationCache.set(lyric, new Promise((resolve) => pendingPronunciations.set(lyric, resolve)));
  }
  return pronunciationCache.get(lyric).then((reading) => {
    if (reading) resolvedPinyinMap.set(lyric, reading);
    return reading;
  });
}

async function fetchPronunciations() {
  const pending = [...pendingPronunciations];
  pendingPronunciations.clear();
  for (let i = 0; i < pending.length; i += 128) {
    const batch = pending.slice(i, i + 128);
    try {
      const result = await post("/api/voices/pinyin", { lyrics: batch.map(([lyric]) => lyric) });
      batch.forEach(([, resolve], index) => resolve(result.pinyin[index] ?? ""));
    } catch {
      for (const [lyric, resolve] of batch) {
        pronunciationCache.delete(lyric);
        resolve("");
      }
    }
  }
}

function tonelessPinyin(value) {
  return value.normalize("NFD").replace(/[\u0300\u0301\u0304\u030c]/g, "").normalize("NFC")
    .replace(/([a-züê])[0-5](?![0-9])/gi, "$1");
}

function tokenizeLyrics(text) {
  const matches = text.match(/[\u3400-\u9fff\uf900-\ufaff]|[-ー]|[a-zA-Z0-9_]+/g) ?? [];
  return matches.map((token) => (token === "ー" ? "-" : token));
}

function buildEnvelopePreset(name, steps = 64) {
  const result = new Array(steps + 1).fill(0);
  if (name === "rise") {
    const end = Math.max(1, Math.round(steps * 0.35));
    for (let i = 0; i <= end; i++) {
      result[i] = Math.round(-400 + (i / end) * 400);
    }
  } else if (name === "fall") {
    const start = Math.round(steps * 0.6);
    const span = Math.max(1, steps - start);
    for (let i = start; i <= steps; i++) {
      result[i] = Math.round(((i - start) / span) * -450);
    }
  } else if (name === "vibrato") {
    const start = Math.floor(steps * 0.2);
    const span = Math.max(1, steps - start);
    const freq = (3.5 * 2 * Math.PI) / span;
    for (let i = start; i <= steps; i++) {
      const local = i - start;
      const amp = 120 * (local / span);
      result[i] = Math.round(Math.sin(local * freq) * amp);
    }
  }
  return result;
}

function computeCompositePitchCurve(note, durationSeconds, steps = 64) {
  const tuning = { ...voiceDefaults, ...note?.vocal };
  const envelope = tuning.pitch_envelope;
  const dur = Math.max(0.05, durationSeconds || 0.5);
  const glide = Math.min(0.12, dur / 3);
  const out = new Array(steps + 1);
  for (let i = 0; i <= steps; i++) {
    const t = (dur * i) / steps;
    const incoming = tuning.glide_in * Math.max(0, 1 - t / glide);
    const outgoing = tuning.glide_out * Math.max(0, 1 - (dur - t) / glide);
    const vibrato = tuning.vibrato_depth * Math.sin(2 * Math.PI * tuning.vibrato_rate * t)
      * Math.min(1, Math.max(0, (t - glide) / 0.08));
    const envVal = envelope ? (envelope[i] ?? 0) : 0;
    out[i] = Math.max(-1200, Math.min(1200, tuning.cents + incoming + outgoing + vibrato + envVal));
  }
  return out;
}

function renderVocalNoteLabel(element, note, track) {
  element.querySelector(".vocal-note-label")?.remove();
  element.classList.remove("vocal-note-missing");
  const { lyric = "", pinyin = "" } = note.vocal ?? {};
  const title = `${note.id} · 音高 ${note.pitch}`;
  element.title = title;
  if (!lyric && !pinyin) return;

  const label = document.createElement("span");
  label.className = "vocal-note-label";
  const show = (reading) => {
    const text = lyric && reading && lyric !== reading ? `${lyric} · ${reading}` : lyric || reading;
    label.textContent = text;
    element.title = `${title} · ${text}`;
  };
  show(tonelessPinyin(pinyin));
  element.prepend(label);
  if (!pinyin) automaticPronunciation(lyric).then((reading) => {
    if (label.parentElement === element) show(reading);
  });
}

async function refreshVoiceBanks() {
  const result = await request("/api/voices");
  voiceBanks = result.voices;
  renderVoiceLibrary();
  if (current) renderTrackCards();
  updateVocalQuickbar();
}

function buildVoiceLibraryCard(voice) {
  const card = document.createElement("div");
  card.className = "voice-library-card-item";

  const row = document.createElement("div");
  row.className = "voice-library-item";
  const name = document.createElement("strong");
  name.textContent = voice.name;
  const engineTag = document.createElement("span");
  engineTag.className = "voice-engine-badge is-ai";
  engineTag.textContent = "DiffSinger AI";
  const count = document.createElement("small");
  count.textContent = `${voice.count} 个音素`;

  const toggleBtn = document.createElement("button");
  toggleBtn.type = "button";
  toggleBtn.className = "secondary";
  const expanded = expandedVoiceBanks.has(voice.id);
  toggleBtn.textContent = expanded ? "收起音素" : "音素列表";
  toggleBtn.setAttribute("aria-expanded", String(expanded));
  toggleBtn.onclick = () => {
    if (expandedVoiceBanks.has(voice.id)) expandedVoiceBanks.delete(voice.id);
    else expandedVoiceBanks.add(voice.id);
    renderVoiceLibrary();
  };

  const deleteBtn = document.createElement("button");
  deleteBtn.type = "button";
  deleteBtn.className = "secondary danger-button";
  deleteBtn.textContent = "删除";
  deleteBtn.onclick = async () => {
    if (!window.confirm(`确定删除音源「${voice.name}」？使用该音源的轨道将无法试听对应人声。`)) return;
    const status = byId("voice-library-status");
    status.textContent = "正在删除音源…";
    try {
      await request(`/api/voices/${voice.id}`, { method: "DELETE" });
      voiceManifests.delete(voice.id);
      expandedVoiceBanks.delete(voice.id);
      await refreshVoiceBanks();
      status.textContent = `已删除音源「${voice.name}」`;
    } catch (error) {
      status.textContent = `删除失败：${error.message}`;
    }
  };

  row.append(name, engineTag, count, toggleBtn, deleteBtn);
  card.append(row);

  if (voice.missing_speaker_embeds) {
    const warn = document.createElement("small");
    warn.className = "vocal-missing-bank";
    warn.textContent = "缺少说话人音色文件（.emb），请删除后重新导入原 ZIP 包以获得完整音色。";
    card.append(warn);
  }

  if (expanded) {
    const drawer = document.createElement("div");
    drawer.className = "voice-samples-drawer";
    drawer.textContent = "正在加载音素…";
    card.append(drawer);
    voiceManifest(voice.id).then((manifest) => {
      if (!drawer.isConnected || !manifest) return;
      const aliases = manifest.phonemes || [];
      if (!aliases.length) {
        drawer.textContent = "DiffSinger AI 声库将根据汉字/拼音自动切分音素。";
        return;
      }
      const chips = aliases.slice(0, 120).map((alias) => {
        const chip = document.createElement("button");
        chip.type = "button";
        chip.className = "voice-sample-chip";
        chip.textContent = alias;
        chip.title = `音素 ${alias}`;
        chip.disabled = true;
        return chip;
      });
      if (aliases.length > 120) {
        const more = document.createElement("small");
        more.textContent = `…共 ${aliases.length} 个音素（显示前 120 个）`;
        chips.push(more);
      }
      drawer.replaceChildren(...chips);
    }).catch((error) => {
      if (drawer.isConnected) drawer.textContent = `读取音素失败：${error.message}`;
    });
  }
  return card;
}

function renderVoiceLibrary() {
  const aiList = byId("voice-library-ai-list");
  const aiBanks = voiceBanks.filter((v) => v.engine === "diffsinger");
  if (aiList) {
    aiList.replaceChildren(
      ...(aiBanks.length
        ? aiBanks.map(buildVoiceLibraryCard)
        : [Object.assign(document.createElement("p"), { className: "empty", textContent: "尚未导入 DiffSinger AI 声库。" })])
    );
  }
}

for (const kind of ["folder", "zip"]) {
  document.getElementById(`import-voice-${kind}`).onclick = () => document.getElementById(`voice-${kind}`).click();
  document.getElementById(`voice-${kind}`).onchange = async (event) => {
    const input = event.target;
    const files = Array.from(input.files);
    input.value = "";
    if (!files.length) return;
    const buttons = [byId("import-voice-folder"), byId("import-voice-zip")];
    buttons.forEach((button) => { button.disabled = true; });
    const status = byId("voice-library-status");
    status.textContent = "正在导入 DiffSinger 声库…";
    try {
      let body = files[0];
      let name = body.name.replace(/\.zip$/i, "");
      if (kind === "folder") {
        name = body.webkitRelativePath.split("/")[0];
        const samples = files.filter((file) => /\.(?:yaml|yml|onnx|json|txt|emb|wav)$/i.test(file.webkitRelativePath));
        const header = new TextEncoder().encode(JSON.stringify(samples.map((file) => [file.webkitRelativePath, file.size])));
        const size = new DataView(new ArrayBuffer(4));
        size.setUint32(0, header.length);
        body = new Blob([size.buffer, header, ...samples]);
      }
      if (body.size > 256 * 1024 * 1024) throw new Error("音源最大为 256 MiB。");
      const query = new URLSearchParams({ name: name.slice(0, 100) });
      await request(`/api/voices?${query}`, { method: "POST", body, headers: {
        "Content-Type": kind === "zip" ? "application/zip" : "application/x-musiccraft-voice-folder",
      } });
      await refreshVoiceBanks();
      status.textContent = "已导入 DiffSinger AI 声库";
    } catch (error) {
      status.textContent = `导入音源失败：${error.message}`;
    } finally {
      buttons.forEach((button) => { button.disabled = false; });
    }
  };
}

byId("voice-library-settings").onclick = () => {
  if (!toggleUtilityTab("voices")) return;
  refreshVoiceBanks().catch((error) => { byId("voice-library-status").textContent = `读取失败：${error.message}`; });
  refreshVoiceWorkerStatus().catch(() => {});
};
byId("voice-worker-unload")?.addEventListener("click", async () => {
  const statusEl = byId("voice-worker-status");
  if (statusEl) statusEl.textContent = "AI 人声引擎：正在释放显存…";
  await request("/api/voice-worker/unload", { method: "POST" }).catch(() => {});
  await refreshVoiceWorkerStatus().catch(() => {});
});
refreshVoiceBanks().catch(() => {});
refreshVoiceWorkerStatus().catch(() => {});

function resolveTrackVoiceEngine(track) {
  if (track?.voice_engine === "synth" || track?.voice_engine === "diffsinger") {
    return track.voice_engine;
  }
  const bank = voiceBanks.find((v) => v.id === track?.voice_bank);
  if (bank?.engine === "diffsinger") return "diffsinger";
  return "synth";
}

function voiceTrackFields(track) {
  const mode = resolveTrackVoiceEngine(track);
  const engineLabel = document.createElement("label");
  engineLabel.textContent = "人声引擎";
  const engineSelect = document.createElement("select");
  engineSelect.add(new Option("✦ DiffSinger AI 歌声", "diffsinger"));
  engineSelect.add(new Option("⚡ 内置实时合成", "synth"));
  engineSelect.value = mode;
  engineSelect.onchange = () => {
    stopPlayback();
    const nextMode = engineSelect.value;
    track.voice_engine = nextMode;
    if (nextMode === "synth") {
      track.voice_bank = null;
      setVocalAuditionMode("realtime");
    } else {
      const matching = voiceBanks.filter((v) => v.engine === "diffsinger");
      const currentOk = matching.some((v) => v.id === track.voice_bank);
      if (!currentOk) track.voice_bank = matching[0]?.id ?? null;
      setVocalAuditionMode("ai");
    }
    clearVocalProperties();
    markScoreDirty("切换人声引擎");
    renderTrackCards();
    updateVocalQuickbar();
  };
  engineLabel.append(engineSelect);

  if (mode === "synth") {
    return [engineLabel];
  }

  const filteredBanks = voiceBanks.filter((v) => v.engine === "diffsinger");
  const bankLabel = document.createElement("label");
  bankLabel.textContent = "DiffSinger AI 声库";
  const bank = document.createElement("select");
  bank.add(new Option(filteredBanks.length ? "选择声库" : "暂无 DiffSinger 声库", ""));
  for (const voice of filteredBanks) bank.add(new Option(voice.name, voice.id));
  if (track.voice_bank && !filteredBanks.some((voice) => voice.id === track.voice_bank)) {
    bank.add(new Option("声库不可用（已失效或非 DiffSinger）", track.voice_bank));
  }
  bank.value = track.voice_bank ?? "";
  bank.onchange = () => {
    stopPlayback();
    track.voice_bank = bank.value || null;
    clearVocalProperties();
    markScoreDirty("切换人声声库");
    renderTrackCards();
    updateVocalQuickbar();
  };
  bankLabel.append(bank);
  if (!track.voice_bank) {
    const warn = document.createElement("small");
    warn.className = "vocal-missing-bank";
    warn.textContent = filteredBanks.length ? "请选择声库" : "请先在侧栏「音源管理」导入 DiffSinger 声库";
    bankLabel.append(warn);
  }
  return [engineLabel, bankLabel];
}

let vocalInspectorRevision = 0;
let activeVocalContext = null;
const pitchEnvelopeSteps = 64;
const pitchEnvelopeLimit = 1200;
const pitchEnvelopePlot = byId("pitch-envelope-plot");
let pitchEnvelopeDrag;

function renderPitchEnvelope(envelope, note) {
  const values = envelope ?? Array(pitchEnvelopeSteps + 1).fill(0);
  const points = values.map((cents, index) => `${index},${24 * (1 - cents / pitchEnvelopeLimit)}`);
  byId("pitch-envelope-line").setAttribute("points", points.join(" "));
  byId("reset-pitch-envelope").disabled = !envelope?.some((cents) => cents !== 0);
  const compositeEl = byId("pitch-envelope-composite");
  if (compositeEl) {
    const activeNote = note ?? activeVocalContext?.note;
    if (activeNote) {
      const secPerTick = 60 / (current?.plan?.tempo ?? 120) / (current?.score?.ppq ?? 480);
      const comp = computeCompositePitchCurve(activeNote, activeNote.duration * secPerTick, pitchEnvelopeSteps);
      const compPoints = comp.map((cents, index) => `${index},${24 * (1 - cents / pitchEnvelopeLimit)}`);
      compositeEl.setAttribute("points", compPoints.join(" "));
    } else {
      compositeEl.removeAttribute("points");
    }
  }
}

function drawPitchEnvelope(event) {
  const drag = pitchEnvelopeDrag;
  const bounds = pitchEnvelopePlot.getBoundingClientRect();
  const fraction = (offset, size) => Math.max(0, Math.min(1, offset / size));
  const index = Math.round(fraction(event.clientX - bounds.left, bounds.width) * pitchEnvelopeSteps);
  const cents = Math.round((1 - 2 * fraction(event.clientY - bounds.top, bounds.height)) * pitchEnvelopeLimit);
  if (drag.index !== undefined && drag.index !== index) {
    const first = Math.min(index, drag.index);
    const last = Math.max(index, drag.index);
    for (let i = first; i <= last; i++) {
      drag.values[i] = Math.round(drag.cents + (cents - drag.cents) * (i - drag.index) / (index - drag.index));
    }
  } else {
    drag.values[index] = cents;
  }
  drag.index = index;
  drag.cents = cents;
  const previewNote = activeVocalContext?.note
    ? { ...activeVocalContext.note, vocal: { ...activeVocalContext.note.vocal, pitch_envelope: drag.values } }
    : undefined;
  renderPitchEnvelope(drag.values, previewNote);
}

function bindPitchEnvelope(note) {
  renderPitchEnvelope(note.vocal?.pitch_envelope, note);
  pitchEnvelopePlot.onpointerdown = (event) => {
    if (!event.isPrimary || event.button !== 0 || pitchEnvelopeDrag) return;
    event.preventDefault();
    pitchEnvelopePlot.setPointerCapture(event.pointerId);
    pitchEnvelopeDrag = { pointerId: event.pointerId,
      values: note.vocal?.pitch_envelope?.slice() ?? Array(pitchEnvelopeSteps + 1).fill(0) };
    drawPitchEnvelope(event);
  };
  pitchEnvelopePlot.onpointermove = (event) => {
    if (pitchEnvelopeDrag?.pointerId === event.pointerId) drawPitchEnvelope(event);
  };
  pitchEnvelopePlot.onpointerup = (event) => {
    if (pitchEnvelopeDrag?.pointerId !== event.pointerId) return;
    drawPitchEnvelope(event);
    const { values } = pitchEnvelopeDrag;
    pitchEnvelopeDrag = undefined;
    const previous = note.vocal?.pitch_envelope;
    if (values.some((value, index) => value !== (previous?.[index] ?? 0))) {
      note.vocal = { ...note.vocal, pitch_envelope: values };
      renderPitchEnvelope(values, note);
      stopPlayback();
      markScoreDirty("绘制音高包络");
    }
  };
  pitchEnvelopePlot.onlostpointercapture = (event) => {
    if (pitchEnvelopeDrag?.pointerId !== event.pointerId) return;
    pitchEnvelopeDrag = undefined;
    renderPitchEnvelope(note.vocal?.pitch_envelope, note);
  };
  byId("reset-pitch-envelope").onclick = () => {
    if (note.vocal) delete note.vocal.pitch_envelope;
    renderPitchEnvelope(undefined, note);
    stopPlayback();
    markScoreDirty("重置音高包络");
  };
  document.querySelectorAll("[data-envelope-preset]").forEach((btn) => {
    btn.onclick = () => {
      const values = buildEnvelopePreset(btn.dataset.envelopePreset, pitchEnvelopeSteps);
      if (btn.dataset.envelopePreset === "flat") {
        if (note.vocal) delete note.vocal.pitch_envelope;
      } else {
        note.vocal = { ...note.vocal, pitch_envelope: values };
      }
      renderPitchEnvelope(note.vocal?.pitch_envelope, note);
      stopPlayback();
      markScoreDirty("应用包络预设");
    };
  });
  const aiGenBtn = byId("ai-generate-envelope");
  const intensityInput = byId("ai-envelope-intensity");
  const intensityVal = byId("ai-envelope-intensity-val");
  if (intensityInput && intensityVal) {
    intensityVal.textContent = `${Number(intensityInput.value || 1).toFixed(1)}x`;
    intensityInput.oninput = () => {
      intensityVal.textContent = `${Number(intensityInput.value || 1).toFixed(1)}x`;
    };
  }
  if (aiGenBtn) {
    aiGenBtn.disabled = false;
    aiGenBtn.onclick = async () => {
      const ctx = activeVocalContext;
      if (!ctx?.track || !ctx?.note) return;
      const scope = byId("ai-envelope-scope")?.value || "phrase";
      const style = byId("ai-envelope-style")?.value || "natural";
      const intensity = Number(byId("ai-envelope-intensity")?.value || 1.0);
      const hint = (byId("ai-envelope-hint")?.value || "").trim();
      const statusEl = byId("ai-envelope-status");
      aiGenBtn.disabled = true;
      if (statusEl) statusEl.textContent = hint ? "AI 正在构思唱腔包络…" : "正在生成音高包络…";
      try {
        const res = await post("/api/vocal/envelope/auto", {
          notes: ctx.track.notes,
          scope,
          active_note_id: ctx.note.id,
          style,
          intensity,
          hint,
          tempo: current?.plan?.tempo ?? 120,
          ppq: current?.score?.ppq ?? 480,
        });
        const envelopes = res?.envelopes || {};
        let updated = 0;
        for (const item of ctx.track.notes) {
          const curve = envelopes[item.id];
          if (!Array.isArray(curve) || curve.length !== pitchEnvelopeSteps + 1) continue;
          item.vocal = {
            ...item.vocal,
            pitch_envelope: curve,
            glide_in: 0,
            glide_out: 0,
            vibrato_depth: 0,
            vibrato_rate: 0,
          };
          updated++;
        }
        if (updated > 0) {
          stopPlayback();
          markScoreDirty("AI 生成音高包络");
          if (activeVocalContext?.track === ctx.track && activeVocalContext?.note) {
            showVocalProperties(activeVocalContext.track, activeVocalContext.note);
          }
        }
        const styleNames = { natural: "自然连唱", ballad: "抒情叹息", cry: "哭腔泣音", rnb: "R&B 转音", opera: "戏腔韵味" };
        const label = styleNames[res?.style || style] || style;
        const msg = res?.summary
          ? `已为 ${updated} 音生成「${label}」（${res.summary}）`
          : `已为 ${updated} 个音符生成「${label}」包络`;
        if (byId("ai-envelope-status")) byId("ai-envelope-status").textContent = msg;
      } catch (error) {
        if (byId("ai-envelope-status")) byId("ai-envelope-status").textContent = `生成失败：${error.message}`;
      } finally {
        if (byId("ai-generate-envelope")) byId("ai-generate-envelope").disabled = false;
      }
    };
  }
}

function clearVocalProperties() {
  vocalInspectorRevision++;
  activeVocalContext = null;
  if (byId("ai-envelope-status")) byId("ai-envelope-status").textContent = "";
  if (pitchEnvelopeDrag) {
    const { pointerId } = pitchEnvelopeDrag;
    pitchEnvelopeDrag = undefined;
    if (pitchEnvelopePlot.hasPointerCapture(pointerId)) pitchEnvelopePlot.releasePointerCapture(pointerId);
  }
  const panel = byId("vocal-properties");
  if (panel) panel.hidden = true;
  byId("voice-aliases")?.replaceChildren();
  const rhymeBadge = byId("vocal-rhyme-badge");
  if (rhymeBadge) { rhymeBadge.hidden = true; rhymeBadge.textContent = ""; }
  const sampleStatus = byId("vocal-sample-status");
  if (sampleStatus) { sampleStatus.hidden = true; sampleStatus.textContent = ""; }
}

function updateVocalSampleBadge(track, lyric, revision) {
  const badge = byId("vocal-sample-status");
  if (!badge) return;
  const bank = selectedVoiceBank(track);
  if (!bank) {
    badge.hidden = false;
    badge.className = "vocal-sample-badge warn";
    badge.textContent = "实时合成参考声";
    return;
  }
  badge.hidden = false;
  badge.className = "vocal-sample-badge ok";
  badge.textContent = lyric ? `✦ AI 唱词「${lyric}」` : "✦ DiffSinger AI";
}

function updateVocalRhymeBadge(lyric, revision) {
  const badge = byId("vocal-rhyme-badge");
  if (!badge) return;
  const trimmed = (lyric || "").trim();
  if (!/^[\u3400-\u9fff\uf900-\ufaff]$/.test(trimmed)) {
    badge.hidden = true;
    badge.textContent = "";
    return;
  }
  const cached = rhymeCharCache.get(trimmed);
  const showEntries = (entries) => {
    if (revision !== vocalInspectorRevision) return;
    if (!Array.isArray(entries) || !entries.length) {
      badge.hidden = true;
      return;
    }
    const first = entries[0];
    badge.hidden = false;
    badge.textContent = `${first.rhyme_name} · ${first.pingze}`;
    badge.title = entries.map((e) => `${e.rhyme_name}（${e.pingze}）`).join(" / ");
  };
  if (cached) {
    showEntries(cached);
    return;
  }
  request(`/api/rhyme/character?char=${encodeURIComponent(trimmed)}`).then((data) => {
    rhymeCharCache.set(trimmed, data.entries || []);
    showEntries(data.entries || []);
  }).catch(() => {
    if (revision === vocalInspectorRevision) badge.hidden = true;
  });
}

function sortedVocalNotes(track) {
  return [...track.notes].sort((a, b) => (a.tick - b.tick) || (a.pitch - b.pitch));
}

function stepVocalNote(track, currentNote, delta, focusLyric = false) {
  const ordered = sortedVocalNotes(track);
  const idx = ordered.indexOf(currentNote);
  if (idx < 0) return;
  const target = ordered[idx + delta];
  if (!target) return;
  const el = [...byId("notes-layer").children].find((item) => item.dataset.id === target.id);
  if (el) {
    inspectNote(track, target, el);
    if (focusLyric) {
      setVocalInspectorTab("lyrics");
      byId("vocal-properties")?.querySelector('[data-vocal-field="lyric"]')?.focus();
    }
  }
}

function showVocalProperties(track, note) {
  clearVocalProperties();
  if (!isVocalTrack(track)) return;
  const revision = vocalInspectorRevision;
  activeVocalContext = { track, note };
  byId("vocal-properties").hidden = false;
  bindPitchEnvelope(note);

  const ordered = sortedVocalNotes(track);
  const noteIdx = ordered.indexOf(note);
  const prevBtn = byId("vocal-prev-note");
  const nextBtn = byId("vocal-next-note");
  if (prevBtn) {
    prevBtn.disabled = noteIdx <= 0;
    prevBtn.onclick = () => stepVocalNote(track, note, -1, true);
  }
  if (nextBtn) {
    nextBtn.disabled = noteIdx < 0 || noteIdx >= ordered.length - 1;
    nextBtn.onclick = () => stepVocalNote(track, note, 1, true);
  }
  const previewBtn = byId("vocal-preview-note");
  if (previewBtn) {
    previewBtn.onclick = () => {
      previewVocalNote(track, note).catch((error) => {
        byId("playback-status").textContent = error.message;
      });
    };
  }
  const resetAllBtn = byId("reset-vocal-tuning");
  if (resetAllBtn) {
    resetAllBtn.onclick = () => {
      const keptLyric = note.vocal?.lyric;
      const keptPinyin = note.vocal?.pinyin;
      if (keptLyric || keptPinyin) {
        note.vocal = { ...(keptLyric ? { lyric: keptLyric } : {}), ...(keptPinyin ? { pinyin: keptPinyin } : {}) };
      } else {
        delete note.vocal;
      }
      stopPlayback();
      markScoreDirty("重置人声调音");
      showVocalProperties(track, note);
    };
  }

  for (const input of byId("vocal-properties").querySelectorAll("[data-vocal-field]")) {
    const field = input.dataset.vocalField;
    const textField = field === "lyric" || field === "pinyin";
    const slider = byId("vocal-properties").querySelector(`[data-vocal-slider="${field}"]`);
    const displayValue = () => {
      const saved = note.vocal?.[field] ?? voiceDefaults[field];
      return field === "pinyin" ? tonelessPinyin(saved) : saved;
    };
    input.value = displayValue();
    if (slider) slider.value = input.value;

    if (field === "lyric") {
      input.onkeydown = (event) => {
        if (event.key === "Tab" && !event.isComposing) {
          event.preventDefault();
          input.onchange?.();
          stepVocalNote(track, note, event.shiftKey ? -1 : 1, true);
        }
      };
    }

    if (slider) {
      slider.oninput = () => {
        input.value = slider.value;
        note.vocal = { ...note.vocal, [field]: slider.valueAsNumber };
        renderPitchEnvelope(note.vocal?.pitch_envelope, note);
      };
      slider.onchange = () => {
        stopPlayback();
        markScoreDirty("调整人声唱腔参数");
      };
    }

    input.onchange = () => {
      if (!input.checkValidity() || (!textField && !input.value)) {
        input.value = displayValue();
        if (slider) slider.value = input.value;
        return;
      }
      let value = textField ? input.value.trim() : input.valueAsNumber;
      if (field === "pinyin") value = tonelessPinyin(value);
      note.vocal = { ...note.vocal, [field]: value };
      input.value = value;
      if (slider) slider.value = value;
      stopPlayback();
      markScoreDirty(textField ? "编辑音符歌词" : "调整人声唱腔参数");
      renderPitchEnvelope(note.vocal?.pitch_envelope, note);
      if (textField) {
        const element = [...document.querySelectorAll("#notes-layer .note, #split-notes-layer .note")]
          .find((item) => item.dataset.id === note.id && (!item.dataset.trackRole || item.dataset.trackRole === track.role));
        if (element) renderVocalNoteLabel(element, note, track);
        if (field === "lyric") {
          updateVocalSampleBadge(track, value, revision);
          updateVocalRhymeBadge(value, revision);
        }
      }
    };
  }

  updateVocalSampleBadge(track, note.vocal?.lyric ?? "", revision);
  updateVocalRhymeBadge(note.vocal?.lyric ?? "", revision);
  voiceManifest(track.voice_bank).then((manifest) => {
    if (revision !== vocalInspectorRevision || !manifest) return;
    byId("voice-aliases").replaceChildren(...(manifest.phonemes || []).slice(0, 200).map((alias) => new Option(alias)));
  }).catch(() => {});
}

function selectedVoiceBank(track = getSelectedTrack()) {
  if (!track?.voice_bank) return null;
  return voiceBanks.find((v) => v.id === track.voice_bank) ?? null;
}

function isDiffSingerTrack(track = getSelectedTrack()) {
  return selectedVoiceBank(track)?.engine === "diffsinger";
}

function setVocalAuditionMode(mode) {
  vocalAuditionMode = mode === "ai" ? "ai" : "realtime";
  byId("vocal-mode-realtime")?.setAttribute("aria-pressed", String(vocalAuditionMode === "realtime"));
  byId("vocal-mode-ai")?.setAttribute("aria-pressed", String(vocalAuditionMode === "ai"));
  updateVocalQuickbarControls();
  renderVocalPhraseStrip();
}

async function refreshVoiceWorkerStatus() {
  const statusEl = byId("voice-worker-status");
  if (!statusEl) return;
  try {
    const info = await request("/api/voice-worker/status");
    if (!info.enabled) {
      statusEl.textContent = "AI 人声引擎：已关闭（--no-with-voice-worker）";
      return;
    }
    if (!info.available) {
      statusEl.textContent = "AI 人声引擎：未连接（将使用实时共振峰预览）";
      return;
    }
    const providerMap = { cuda: "CUDA GPU 就绪", cpu: "CPU 模式就绪", idle: "空闲省显存（按需加载）" };
    const providerText = providerMap[info.provider] || info.provider;
    statusEl.textContent = `AI 人声引擎：${providerText}`;
  } catch {
    statusEl.textContent = "AI 人声引擎：状态未知";
  }
}

function isHqVocalTrack(track = getSelectedTrack()) {
  const bank = selectedVoiceBank(track);
  return !!bank && bank.engine === "diffsinger";
}

function updateVocalQuickbarControls() {
  const track = getSelectedTrack();
  const isHqBank = isHqVocalTrack(track);
  const switchWrap = byId("vocal-mode-switch");
  const modeAiBtn = byId("vocal-mode-ai");
  const summary = byId("vocal-phrase-summary");
  const renderBtn = byId("vocal-render-btn");
  const fxBtn = byId("vocal-fx-toggle");
  const upBtn = byId("vocal-transpose-up");
  const downBtn = byId("vocal-transpose-down");
  if (upBtn) upBtn.disabled = !track || !track.notes.length;
  if (downBtn) downBtn.disabled = !track || !track.notes.length;
  if (fxBtn) fxBtn.setAttribute("aria-pressed", String(vocalFxEnabled));
  if (modeAiBtn) {
    modeAiBtn.textContent = "✦ AI 精唱";
    modeAiBtn.disabled = !isHqBank;
  }
  if (switchWrap) switchWrap.hidden = !track || !isVocalTrack(track);
  if (!track || !isVocalTrack(track) || !isHqBank || vocalAuditionMode !== "ai") {
    if (summary) summary.hidden = true;
    if (renderBtn) renderBtn.hidden = true;
    return;
  }
  const total = vocalPhrasePlan.length;
  const cached = vocalPhrasePlan.filter((p) => p.cached).length;
  const dirty = total - cached;
  if (summary) {
    summary.hidden = false;
    if (!total) {
      summary.className = "vocal-phrase-summary";
      summary.textContent = "暂无乐句";
    } else if (vocalRendering) {
      summary.className = "vocal-phrase-summary rendering";
      summary.textContent = `正在合成 AI 人声… (${cached}/${total})`;
    } else if (dirty === 0) {
      summary.className = "vocal-phrase-summary ready";
      summary.textContent = `✦ AI 已就绪 (${cached}/${total} 句)`;
    } else {
      summary.className = "vocal-phrase-summary dirty";
      summary.textContent = `${dirty} 句待更新 (${cached}/${total})`;
    }
  }
  if (renderBtn) {
    renderBtn.hidden = !total || (dirty === 0 && !vocalRendering);
    renderBtn.disabled = vocalRendering || !total;
    renderBtn.textContent = vocalRendering ? "正在合成…" : `✦ 渲染更新 (${dirty})`;
  }
}

function renderVocalPhraseStrip() {
  const strip = byId("vocal-phrase-strip");
  if (!strip) return;
  const track = getSelectedTrack();
  const show = !!current && !!track && isVocalTrack(track) && isHqVocalTrack(track) && vocalAuditionMode === "ai";
  strip.hidden = !show;
  if (!show) {
    strip.replaceChildren();
    return;
  }
  const nodes = vocalPhrasePlan.map((phrase, idx) => {
    const capsule = document.createElement("button");
    capsule.type = "button";
    const isBusy = vocalRenderingIds.has(phrase.id);
    capsule.className = `phrase-capsule ${isBusy ? "phrase-rendering" : (phrase.cached ? "phrase-cached" : "phrase-dirty")}`;
    const ppq = current?.score?.ppq || 480;
    const pxPerQuarter = typeof pixelsPerQuarter === "number" ? pixelsPerQuarter : 120;
    const startX = (phrase.start_tick / ppq) * pxPerQuarter;
    const endX = (phrase.end_tick / ppq) * pxPerQuarter;
    capsule.style.left = `${Math.max(0, startX)}px`;
    capsule.style.width = `${Math.max(36, endX - startX)}px`;
    const label = phrase.text_preview || `第${idx + 1}句`;
    capsule.textContent = isBusy ? `⏳ ${label}` : (phrase.cached ? `✦ ${label}` : `○ ${label}`);
    capsule.title = phrase.cached ? `已缓存高清人声：${label}（点击单独试听）` : `点击渲染并试听此句：${label}`;
    capsule.onclick = () => renderAndPreviewPhrase(phrase).catch((err) => {
      const status = byId("playback-status");
      if (status) status.textContent = err.message;
    });
    return capsule;
  });
  strip.replaceChildren(...nodes);
}

function scheduleRefreshVocalPhrasePlan() {
  clearTimeout(vocalPhraseTimer);
  vocalPhraseTimer = setTimeout(() => {
    refreshVocalPhrasePlan().catch(() => {});
  }, 150);
}

async function refreshVocalPhrasePlan() {
  const track = getSelectedTrack();
  if (!current || !track || !isVocalTrack(track) || !isHqVocalTrack(track)) {
    vocalPhrasePlan = [];
    renderVocalPhraseStrip();
    updateVocalQuickbarControls();
    return [];
  }
  const result = await post("/api/vocal/plan", {
    notes: track.notes,
    tempo: current?.plan?.tempo ?? 120,
    ppq: current?.score?.ppq ?? 480,
    voice_bank: track.voice_bank,
    root_pitch: track.root_pitch ?? 60,
  });
  vocalPhrasePlan = Array.isArray(result.phrases) ? result.phrases : [];
  updateVocalQuickbarControls();
  renderVocalPhraseStrip();
  return vocalPhrasePlan;
}

async function triggerVocalRender(phraseIds = null) {
  const track = getSelectedTrack();
  if (!current || !track || !isVocalTrack(track) || !isHqVocalTrack(track)) return [];
  vocalRendering = true;
  if (Array.isArray(phraseIds)) phraseIds.forEach((id) => vocalRenderingIds.add(id));
  else vocalPhrasePlan.filter((p) => !p.cached).forEach((p) => vocalRenderingIds.add(p.id));
  updateVocalQuickbarControls();
  renderVocalPhraseStrip();
  try {
    const result = await post("/api/vocal/render", {
      notes: track.notes,
      tempo: current?.plan?.tempo ?? 120,
      ppq: current?.score?.ppq ?? 480,
      voice_bank: track.voice_bank,
      root_pitch: track.root_pitch ?? 60,
      phrase_ids: phraseIds,
    });
    vocalPhrasePlan = Array.isArray(result.phrases) ? result.phrases : vocalPhrasePlan;
    refreshVoiceWorkerStatus().catch(() => {});
    return vocalPhrasePlan;
  } finally {
    vocalRendering = false;
    vocalRenderingIds.clear();
    updateVocalQuickbarControls();
    renderVocalPhraseStrip();
  }
}

async function renderAndPreviewPhrase(phrase) {
  const status = byId("playback-status");
  if (!phrase.cached) {
    if (status) status.textContent = `正在合成「${phrase.text_preview || phrase.id}」…`;
    const updated = await triggerVocalRender([phrase.id]);
    const match = updated.find((p) => p.id === phrase.id);
    if (match?.audio_url) {
      await previewVocalPhraseAudio(match.audio_url, status, match);
      return;
    }
  }
  if (phrase.audio_url) {
    await previewVocalPhraseAudio(phrase.audio_url, status, phrase);
  }
}

byId("vocal-mode-realtime")?.addEventListener("click", () => setVocalAuditionMode("realtime"));
byId("vocal-mode-ai")?.addEventListener("click", () => {
  setVocalAuditionMode("ai");
  scheduleRefreshVocalPhrasePlan();
});
function transposeSelectedVocalTrack(semitones) {
  const track = getSelectedTrack();
  if (!track || !isVocalTrack(track) || !track.notes.length) return;
  const pitches = track.notes.map((n) => n.pitch + semitones);
  if (pitches.some((p) => p < 0 || p > 127)) {
    const status = byId("playback-status");
    if (status) status.textContent = "无法继续移调：部分音符将超出 MIDI 0–127 范围";
    return;
  }
  stopPlayback();
  for (const note of track.notes) note.pitch += semitones;
  markScoreDirty("人声整轨移调");
  renderScore();
  const status = byId("playback-status");
  if (status) status.textContent = `已整轨${semitones > 0 ? "上移" : "下移"} ${Math.abs(semitones)} 半音`;
}

byId("vocal-transpose-up")?.addEventListener("click", () => transposeSelectedVocalTrack(12));
byId("vocal-transpose-down")?.addEventListener("click", () => transposeSelectedVocalTrack(-12));
byId("vocal-fx-toggle")?.addEventListener("click", () => {
  vocalFxEnabled = !vocalFxEnabled;
  byId("vocal-fx-toggle")?.setAttribute("aria-pressed", String(vocalFxEnabled));
  const status = byId("playback-status");
  if (status) status.textContent = vocalFxEnabled ? "已开启人声混响/EQ 润色" : "已切换为干声直出";
});

byId("vocal-render-btn")?.addEventListener("click", async () => {
  const status = byId("playback-status");
  if (status) status.textContent = "正在渲染高清人声乐句…";
  try {
    await triggerVocalRender(null);
    if (status) status.textContent = "高清人声乐句渲染完成";
  } catch (error) {
    if (status) status.textContent = `渲染失败：${error.message}`;
  }
});

function updateVocalQuickbar() {
  const bar = byId("vocal-quickbar");
  if (!bar) return;
  const track = getSelectedTrack();
  const visible = !!current && !!track && isVocalTrack(track);
  bar.hidden = !visible;
  if (!visible) {
    renderVocalPhraseStrip();
    return;
  }

  const badge = byId("vocal-bank-badge");
  const openVoicesBtn = byId("vocal-open-voices");
  const bank = selectedVoiceBank(track);
  const sortedPitches = track.notes.map((n) => n.pitch).sort((a, b) => a - b);
  const medianPitch = sortedPitches.length ? sortedPitches[Math.floor(sortedPitches.length / 2)] : null;
  const lowPitchHint = medianPitch !== null && medianPitch < 60 ? " · 音域偏低，建议「↑ +1八度」" : "";
  if (bank) {
    const hasMissingEmb = bank.missing_speaker_embeds;
    badge.className = (hasMissingEmb || lowPitchHint) ? "vocal-bank-badge warn" : "vocal-bank-badge ok";
    badge.textContent = (hasMissingEmb
      ? `AI 音源：${bank.name}（缺少 .emb，请重新导入 ZIP）`
      : `AI 音源：${bank.name}`) + lowPitchHint;
    openVoicesBtn.hidden = true;
    if (vocalAuditionAutoSetForBank !== bank.id) {
      vocalAuditionAutoSetForBank = bank.id;
      setVocalAuditionMode("ai");
    }
  } else {
    badge.className = "vocal-bank-badge warn";
    badge.textContent = (voiceBanks.length ? "未选 DiffSinger 声库（使用轻量实时合成）" : "未导入 DiffSinger 声库（使用轻量实时合成）") + lowPitchHint;
    openVoicesBtn.hidden = false;
    setVocalAuditionMode("realtime");
  }
  byId("export-vocal-wav").disabled = !track.notes.length;
  updateVocalQuickbarControls();
  if (bank && vocalAuditionMode === "ai") {
    scheduleRefreshVocalPhrasePlan();
  } else {
    renderVocalPhraseStrip();
  }
}

byId("vocal-open-voices")?.addEventListener("click", () => {
  byId("voice-library-settings")?.click();
});

function setVocalInspectorTab(tabName) {
  const target = ["lyrics", "expression", "envelope"].includes(tabName) ? tabName : "lyrics";
  document.querySelectorAll(".vocal-tab-btn").forEach((btn) => {
    const active = btn.dataset.vocalTab === target;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", String(active));
  });
  document.querySelectorAll("[data-vocal-panel]").forEach((panel) => {
    panel.hidden = panel.dataset.vocalPanel !== target;
  });
}

document.querySelectorAll(".vocal-tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => setVocalInspectorTab(btn.dataset.vocalTab));
});

document.addEventListener("click", (event) => {
  for (const id of ["vocal-tools-menu", "score-warnings-wrap"]) {
    const menu = byId(id);
    if (menu?.open && !menu.contains(event.target)) menu.removeAttribute("open");
  }
});

byId("export-vocal-wav")?.addEventListener("click", async () => {
  byId("vocal-tools-menu")?.removeAttribute("open");
  const track = getSelectedTrack();
  const status = byId("playback-status");
  const btn = byId("export-vocal-wav");
  btn.disabled = true;
  status.textContent = "正在渲染人声 WAV…";
  try {
    const { missingCount } = await exportVocalTrackWav(track);
    status.textContent = missingCount
      ? `已导出 WAV（${missingCount} 个音符因缺少音素已跳过）`
      : "已导出人声 WAV";
  } catch (error) {
    status.textContent = `导出失败：${error.message}`;
  } finally {
    updateVocalQuickbar();
  }
});

byId("clear-vocal-lyrics")?.addEventListener("click", () => {
  const track = (typeof getLyricStudioTrack === "function" ? getLyricStudioTrack() : null) || getSelectedTrack();
  const status = byId("vocal-batch-status");
  if (!track || !isVocalTrack(track)) return;
  if (!track.notes.some((n) => (n.vocal?.lyric || "").trim())) {
    if (status) status.textContent = "当前轨道暂无可清空的歌词";
    return;
  }
  if (!window.confirm(`清空轨道「${track.name}」的全部歌词与读音？`)) return;
  for (const note of track.notes) {
    if (note.vocal) {
      delete note.vocal.lyric;
      delete note.vocal.pinyin;
    }
  }
  stopPlayback();
  markScoreDirty("清空歌词");
  renderScore();
  if (typeof refreshLyricStudio === "function") refreshLyricStudio().catch(() => {});
  if (status) status.textContent = "已清空当前轨道歌词";
});

byId("apply-vocal-batch")?.addEventListener("click", async () => {
  const track = (typeof getLyricStudioTrack === "function" ? getLyricStudioTrack() : null) || getSelectedTrack();
  const status = byId("vocal-batch-status");
  if (!track || !isVocalTrack(track)) return;
  const tokens = tokenizeLyrics(byId("vocal-batch-text").value);
  if (!tokens.length) {
    status.textContent = "请输入要填入的歌词";
    return;
  }
  const ordered = sortedVocalNotes(track);
  if (!ordered.length) {
    status.textContent = "当前轨道没有音符";
    return;
  }
  const scope = byId("vocal-batch-scope").value;
  const overwrite = byId("vocal-batch-overwrite").checked;
  const selectedId = byId("notes-layer")?.querySelector(".note.selected")?.dataset.id;
  let startIdx = 0;
  if (scope === "from-selected" && selectedId) {
    const found = ordered.findIndex((n) => n.id === selectedId);
    if (found >= 0) startIdx = found;
  }
  const candidates = ordered.slice(startIdx).filter((note) => overwrite || !(note.vocal?.lyric || "").trim());
  const count = Math.min(tokens.length, candidates.length);
  if (!count) {
    status.textContent = "没有可填入歌词的目标音符";
    return;
  }

  let applied = 0;
  for (let i = 0; i < count; i++) {
    const token = tokens[i];
    const note = candidates[i];
    note.vocal = { ...note.vocal, lyric: token, pinyin: "" };
    applied++;
  }
  stopPlayback();
  markScoreDirty("批量填入歌词");
  renderScore();
  if (typeof refreshLyricStudio === "function") refreshLyricStudio().catch(() => {});
  status.textContent = `已填入 ${applied} 个音符` + (tokens.length > candidates.length ? `（超出部分 ${tokens.length - candidates.length} 字已忽略）` : "");
});

async function voiceManifest(id) {
  if (!id) return null;
  if (!voiceManifests.has(id)) {
    voiceManifests.set(id, request(`/api/voices/${id}`).catch((error) => {
      voiceManifests.delete(id);
      throw error;
    }));
  }
  return voiceManifests.get(id);
}

function pitchEnvelopeAt(values, progress) {
  if (!values) return 0;
  const last = values.length - 1;
  const position = Math.max(0, Math.min(1, progress)) * last;
  const index = Math.floor(position);
  return values[index] + (values[Math.min(index + 1, last)] - values[index]) * (position - index);
}
