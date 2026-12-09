const voiceDefaults = {
  lyric: "", pinyin: "", cents: 0, volume: 100, glide_in: 0, glide_out: 0,
  vibrato_depth: 0, vibrato_rate: 5,
};
const voiceManifests = new Map();
const pronunciationCache = new Map();
const pendingPronunciations = new Map();

function automaticPronunciation(lyric) {
  if (!lyric) return Promise.resolve("");
  if (!pronunciationCache.has(lyric)) {
    if (!pendingPronunciations.size) queueMicrotask(fetchPronunciations);
    pronunciationCache.set(lyric, new Promise((resolve) => pendingPronunciations.set(lyric, resolve)));
  }
  return pronunciationCache.get(lyric);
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

function renderVocalNoteLabel(element, note) {
  element.querySelector(".vocal-note-label")?.remove();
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
}

function renderVoiceLibrary() {
  const list = byId("voice-library-list");
  if (!list) return;
  list.replaceChildren(...(voiceBanks.length ? voiceBanks.map((voice) => {
    const item = document.createElement("div");
    item.className = "voice-library-item";
    const name = document.createElement("strong"); name.textContent = voice.name;
    const count = document.createElement("small"); count.textContent = `${voice.count} 个音素`;
    item.append(name, count);
    return item;
  }) : [Object.assign(document.createElement("p"), { className: "empty", textContent: "尚未导入音源。" })]));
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
    status.textContent = "正在导入音源…";
    try {
      let body = files[0];
      let name = body.name.replace(/\.zip$/i, "");
      if (kind === "folder") {
        name = body.webkitRelativePath.split("/")[0];
        const samples = files.filter((file) => /(?:^|\/)oto\.ini$|\.wav$/i.test(file.webkitRelativePath));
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
      status.textContent = "已导入 UTAU 音源";
    } catch (error) {
      status.textContent = `导入音源失败：${error.message}`;
    } finally {
      buttons.forEach((button) => { button.disabled = false; });
    }
  };
}

byId("voice-library-settings").onclick = () => {
  selectTab("voices");
  refreshVoiceBanks().catch((error) => { byId("voice-library-status").textContent = `读取失败：${error.message}`; });
};
refreshVoiceBanks().catch(() => {});

function voiceTrackFields(track) {
  const bankLabel = document.createElement("label");
  bankLabel.textContent = "UTAU 音源";
  const bank = document.createElement("select");
  bank.add(new Option("选择音源", ""));
  for (const voice of voiceBanks) bank.add(new Option(voice.name, voice.id));
  if (track.voice_bank && !voiceBanks.some((voice) => voice.id === track.voice_bank)) {
    bank.add(new Option("音源不可用", track.voice_bank));
  }
  bank.value = track.voice_bank ?? "";
  bank.onchange = () => {
    stopPlayback();
    track.voice_bank = bank.value || null;
    clearVocalProperties();
    markScoreDirty();
  };
  bankLabel.append(bank);
  const pitchLabel = document.createElement("label");
  pitchLabel.textContent = "样本基准音高（MIDI）";
  const pitch = document.createElement("input");
  Object.assign(pitch, { type: "number", min: "0", max: "127", step: "1", value: track.root_pitch ?? 60 });
  pitch.onchange = () => {
    if (!pitch.value || !pitch.checkValidity()) {
      pitch.value = track.root_pitch ?? 60;
      return;
    }
    stopPlayback();
    track.root_pitch = pitch.valueAsNumber;
    markScoreDirty();
  };
  pitchLabel.append(pitch);
  return [bankLabel, pitchLabel];
}

let vocalInspectorRevision = 0;
const pitchEnvelopeSteps = 64;
const pitchEnvelopeLimit = 1200;
const pitchEnvelopePlot = byId("pitch-envelope-plot");
let pitchEnvelopeDrag;

function renderPitchEnvelope(envelope) {
  const values = envelope ?? Array(pitchEnvelopeSteps + 1).fill(0);
  const points = values.map((cents, index) => `${index},${24 * (1 - cents / pitchEnvelopeLimit)}`);
  byId("pitch-envelope-line").setAttribute("points", points.join(" "));
  byId("reset-pitch-envelope").disabled = !envelope?.some((cents) => cents !== 0);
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
  renderPitchEnvelope(drag.values);
}

function bindPitchEnvelope(note) {
  renderPitchEnvelope(note.vocal?.pitch_envelope);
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
      stopPlayback();
      markScoreDirty();
    }
  };
  pitchEnvelopePlot.onlostpointercapture = (event) => {
    if (pitchEnvelopeDrag?.pointerId !== event.pointerId) return;
    pitchEnvelopeDrag = undefined;
    renderPitchEnvelope(note.vocal?.pitch_envelope);
  };
  byId("reset-pitch-envelope").onclick = () => {
    delete note.vocal.pitch_envelope;
    renderPitchEnvelope();
    stopPlayback();
    markScoreDirty();
  };
}

function clearVocalProperties() {
  vocalInspectorRevision++;
  if (pitchEnvelopeDrag) {
    const { pointerId } = pitchEnvelopeDrag;
    pitchEnvelopeDrag = undefined;
    if (pitchEnvelopePlot.hasPointerCapture(pointerId)) pitchEnvelopePlot.releasePointerCapture(pointerId);
  }
  const panel = byId("vocal-properties");
  if (panel) panel.hidden = true;
  byId("voice-aliases")?.replaceChildren();
}

function showVocalProperties(track, note) {
  clearVocalProperties();
  if (!isVocalTrack(track)) return;
  const revision = vocalInspectorRevision;
  byId("vocal-properties").hidden = false;
  bindPitchEnvelope(note);
  for (const input of byId("vocal-properties").querySelectorAll("[data-vocal-field]")) {
    const field = input.dataset.vocalField;
    const textField = field === "lyric" || field === "pinyin";
    const displayValue = () => {
      const saved = note.vocal?.[field] ?? voiceDefaults[field];
      return field === "pinyin" ? tonelessPinyin(saved) : saved;
    };
    input.value = displayValue();
    input.onchange = () => {
      if (!input.checkValidity() || (!textField && !input.value)) {
        input.value = displayValue();
        return;
      }
      let value = textField ? input.value.trim() : input.valueAsNumber;
      if (field === "pinyin") value = tonelessPinyin(value);
      note.vocal = { ...note.vocal, [field]: value };
      input.value = value;
      stopPlayback();
      markScoreDirty();
      if (textField) {
        const element = [...byId("notes-layer").children].find((item) => item.dataset.id === note.id);
        if (element) renderVocalNoteLabel(element, note);
      }
    };
  }
  voiceManifest(track.voice_bank).then((manifest) => {
    if (revision !== vocalInspectorRevision || !manifest) return;
    byId("voice-aliases").replaceChildren(...Object.keys(manifest.samples).map((alias) => new Option(alias)));
  }).catch(() => {});
}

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

function voiceSampleAlias(manifest, lyric) {
  if (!manifest) return null;
  const alias = lyric || Object.keys(manifest.samples)[0];
  return Object.hasOwn(manifest.samples, alias) ? alias : null;
}

async function loadVoiceSample(context, manifest, alias, signal) {
  const query = new URLSearchParams({ alias });
  const response = await fetch(`/api/voices/${manifest.id}/sample?${query}`, { signal });
  if (!response.ok) throw new Error("找不到 WAV 样本。");
  const buffer = await context.decodeAudioData(await response.arrayBuffer());
  return { buffer, oto: manifest.samples[alias].oto };
}

function pitchEnvelopeAt(values, progress) {
  if (!values) return 0;
  const last = values.length - 1;
  const position = Math.max(0, Math.min(1, progress)) * last;
  const index = Math.floor(position);
  return values[index] + (values[Math.min(index + 1, last)] - values[index]) * (position - index);
}

function scheduleVocal(context, output, track, note, sample, start, elapsed, duration) {
  const tuning = { ...voiceDefaults, ...note.vocal };
  const { buffer, oto } = sample;
  const [offset, consonant, cutoff, preutterance] = oto.map((value) => value / 1000);
  const lower = Math.max(0, offset);
  const upper = Math.min(buffer.duration, cutoff < 0 ? lower - cutoff : buffer.duration - cutoff);
  if (upper - lower < 0.015) return null;

  const baseRate = 2 ** ((note.pitch - (track.root_pitch ?? 60) + tuning.cents / 100) / 12);
  const source = context.createBufferSource();
  source.buffer = buffer;
  source.playbackRate.value = baseRate;
  const period = 1 / (440 * 2 ** (((track.root_pitch ?? 60) - 69) / 12));
  const sustain = Math.max(lower + Math.max(0, consonant), lower + (upper - lower) * .5);
  const cycles = Math.floor((upper - sustain) / period);
  if (cycles >= 2) {
    source.loop = true;
    source.loopStart = sustain;
    source.loopEnd = sustain + cycles * period;
  }

  // Align the preutterance with the score onset, without reading before playback starts.
  const lead = Math.max(0, preutterance) / baseRate;
  const actualStart = elapsed ? start : Math.max(context.currentTime + .005, start - lead);
  let from = lower + Math.max(0, elapsed + lead - (start - actualStart)) * baseRate;
  if (source.loop && from >= source.loopEnd) {
    from = source.loopStart + (from - source.loopStart) % (source.loopEnd - source.loopStart);
  }
  if (from >= upper) return null;
  const end = Math.min(start + duration, source.loop ? Infinity : actualStart + (upper - from) / baseRate);
  if (end <= actualStart) return null;

  const noteDuration = elapsed + duration;
  const glide = Math.min(.12, noteDuration / 3);
  const curve = new Float32Array(tuning.pitch_envelope ? Math.max(128, Math.ceil((end - actualStart) * 96)) : 128);
  for (let i = 0; i < curve.length; i++) {
    const time = Math.max(0, elapsed + actualStart - start + (end - actualStart) * i / (curve.length - 1));
    const incoming = tuning.glide_in * Math.max(0, 1 - time / glide);
    const outgoing = tuning.glide_out * Math.max(0, 1 - (elapsed + duration - time) / glide);
    const vibrato = tuning.vibrato_depth * Math.sin(2 * Math.PI * tuning.vibrato_rate * time)
      * Math.min(1, Math.max(0, (time - glide) / .08));
    curve[i] = incoming + outgoing + vibrato + pitchEnvelopeAt(tuning.pitch_envelope, time / noteDuration);
  }
  source.detune.setValueCurveAtTime(curve, actualStart, end - actualStart);
  const gain = context.createGain();
  const fade = Math.min(.025, (end - actualStart) / 3);
  const volume = tuning.volume / 100 * note.velocity / 127 * .45;
  gain.gain.setValueAtTime(0, actualStart);
  gain.gain.linearRampToValueAtTime(volume, actualStart + fade);
  gain.gain.setValueAtTime(volume, end - fade);
  gain.gain.linearRampToValueAtTime(0, end);
  source.connect(gain).connect(output);
  source.start(actualStart, from);
  source.stop(end);
  return source;
}
