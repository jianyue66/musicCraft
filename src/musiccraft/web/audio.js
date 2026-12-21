const waveCache = new WeakMap();
const noiseCache = new WeakMap();
const shaperCache = new WeakMap();

function playbackTick(state) {
  const elapsed = Math.max(0, state.context.currentTime - state.startTime);
  return state.startTick + elapsed / state.secondsPerTick;
}

function hasPlayableNotes() {
  return current?.score.tracks.some((track) => !track.muted && track.notes.length > 0) ?? false;
}

function setPlaybackStatus(text) {
  const status = byId("playback-status");
  if (status) status.textContent = text;
  if (typeof isLyricPageVisible === "function" && isLyricPageVisible() && text) {
    const lyricStatus = byId("lyric-studio-status");
    if (lyricStatus) lyricStatus.textContent = text;
  }
}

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
  const lyricPlay = byId("lyric-play-track");
  const lyricStop = byId("lyric-stop-track");
  if (lyricPlay) lyricPlay.disabled = !hasPlayableNotes();
  if (lyricStop) lyricStop.disabled = true;
  setPlaybackStatus(text);
}

function drumNoise(context) {
  const buffer = context.createBuffer(1, context.sampleRate / 2, context.sampleRate);
  const samples = buffer.getChannelData(0);
  for (let i = 0; i < samples.length; i++) samples[i] = Math.random() * 2 - 1;
  return buffer;
}

function getNoiseBuffer(context) {
  let buf = noiseCache.get(context);
  if (!buf) {
    buf = drumNoise(context);
    noiseCache.set(context, buf);
  }
  return buf;
}

function getDriveCurve(context, amount) {
  let byAmount = shaperCache.get(context);
  if (!byAmount) {
    byAmount = new Map();
    shaperCache.set(context, byAmount);
  }
  const key = Math.round(amount * 100);
  if (byAmount.has(key)) return byAmount.get(key);
  const k = Math.max(1, amount * 40);
  const samples = 256;
  const curve = new Float32Array(samples);
  for (let i = 0; i < samples; i++) {
    const x = (i * 2) / samples - 1;
    curve[i] = ((Math.PI / 2 + k) * x) / (Math.PI / 2 + k * Math.abs(x));
  }
  byAmount.set(key, curve);
  return curve;
}

function scheduleDrumHit(context, output, pitch, start, duration, velocity, noise) {
  const buf = noise || getNoiseBuffer(context);
  const peak = Math.max(0.02, (velocity / 127) * 0.24);
  const end = start + Math.max(0.04, duration);

  // Kick drum (35 / 36)
  if (pitch === 35 || pitch === 36) {
    const osc = context.createOscillator();
    const gain = context.createGain();
    osc.type = "sine";
    osc.frequency.setValueAtTime(155, start);
    osc.frequency.exponentialRampToValueAtTime(44, start + 0.085);
    gain.gain.setValueAtTime(peak * 1.15, start);
    gain.gain.exponentialRampToValueAtTime(0.0005, start + 0.22);
    osc.connect(gain).connect(output);
    osc.start(start);
    osc.stop(Math.max(end, start + 0.23));
    return osc;
  }

  // Snare (38 / 40)
  if (pitch === 38 || pitch === 40) {
    const body = context.createOscillator();
    const bodyGain = context.createGain();
    body.type = "triangle";
    body.frequency.setValueAtTime(195, start);
    body.frequency.exponentialRampToValueAtTime(115, start + 0.06);
    bodyGain.gain.setValueAtTime(peak * 0.65, start);
    bodyGain.gain.exponentialRampToValueAtTime(0.0005, start + 0.14);
    body.connect(bodyGain).connect(output);
    body.start(start);
    body.stop(start + 0.15);

    const snareNoise = context.createBufferSource();
    const filter = context.createBiquadFilter();
    const nGain = context.createGain();
    snareNoise.buffer = buf;
    filter.type = "bandpass";
    filter.frequency.value = 1850;
    filter.Q.value = 0.9;
    nGain.gain.setValueAtTime(peak * 0.85, start);
    nGain.gain.exponentialRampToValueAtTime(0.0005, start + 0.18);
    snareNoise.connect(filter).connect(nGain).connect(output);
    snareNoise.start(start);
    snareNoise.stop(Math.max(end, start + 0.19));
    return snareNoise;
  }

  // Toms (41, 43, 45, 47, 48, 50)
  if ([41, 43, 45, 47, 48, 50].includes(pitch)) {
    const osc = context.createOscillator();
    const gain = context.createGain();
    const baseFreq = 82 + (pitch - 41) * 10;
    osc.type = "sine";
    osc.frequency.setValueAtTime(baseFreq * 1.45, start);
    osc.frequency.exponentialRampToValueAtTime(baseFreq, start + 0.11);
    gain.gain.setValueAtTime(peak * 0.9, start);
    gain.gain.exponentialRampToValueAtTime(0.0005, start + 0.24);
    osc.connect(gain).connect(output);
    osc.start(start);
    osc.stop(Math.max(end, start + 0.25));
    return osc;
  }

  // Hi-hats & Cymbals
  const src = context.createBufferSource();
  const filter = context.createBiquadFilter();
  const gain = context.createGain();
  src.buffer = buf;
  const isClosedHat = pitch === 42 || pitch === 44;
  const isOpenHat = pitch === 46;
  const isCymbal = [49, 51, 52, 55, 57, 59].includes(pitch);
  filter.type = isClosedHat || isOpenHat ? "highpass" : "bandpass";
  filter.frequency.value = isClosedHat ? 7200 : isOpenHat ? 6400 : isCymbal ? 5200 : 2800;
  filter.Q.value = isCymbal ? 0.7 : 1.0;
  const tail = isClosedHat ? 0.055 : isOpenHat ? 0.26 : isCymbal ? 0.42 : 0.11;
  gain.gain.setValueAtTime(peak * (isClosedHat ? 0.52 : 0.68), start);
  gain.gain.exponentialRampToValueAtTime(0.0005, start + tail);
  src.connect(filter).connect(gain).connect(output);
  src.start(start);
  src.stop(Math.max(end, start + tail + 0.02));
  return src;
}

function scheduleNote(context, output, instrument, note, start, duration, noise) {
  if (instrument === "drums") {
    return scheduleDrumHit(context, output, note.pitch, start, duration, note.velocity, noise);
  }
  const spec = instruments[instrument] ?? instruments.piano;
  const sound = spec.synth ?? spec;
  const gain = context.createGain();
  const safeDuration = Math.max(0.02, duration);
  const attack = Math.min(sound.attack ?? 0.01, safeDuration * 0.45);
  const tAttack = start + Math.max(0.002, attack);
  const tReleaseStart = Math.max(tAttack + 0.004, start + safeDuration * 0.85);
  const decayTime = sound.decay ?? 0.2;
  const tDecay = Math.min(tReleaseStart, tAttack + decayTime);
  const tail = Math.min(sound.release ?? 0.1, Math.max(0.03, safeDuration * 0.45));
  const noteStop = Math.max(tReleaseStart + 0.006, start + safeDuration + tail * 0.4);
  const freq = 440 * 2 ** ((note.pitch - 69) / 12);

  let waves = waveCache.get(context);
  if (!waves) {
    waves = new Map();
    waveCache.set(context, waves);
  }
  let periodicWave;
  if (sound.harmonics) {
    if (!waves.has(instrument)) {
      const harmonics = Float32Array.of(0, ...sound.harmonics);
      waves.set(instrument, context.createPeriodicWave(new Float32Array(harmonics.length), harmonics));
    }
    periodicWave = waves.get(instrument);
  }

  let postNode = gain;
  if (sound.cutoff || sound.filter_type) {
    const filter = context.createBiquadFilter();
    filter.type = sound.filter_type ?? "lowpass";
    const fStart = Math.max(60, Math.min(18000, sound.cutoff ?? 3000));
    filter.frequency.setValueAtTime(fStart, start);
    if (sound.cutoff_end && safeDuration > 0.04) {
      const fEnd = Math.max(60, Math.min(18000, sound.cutoff_end));
      filter.frequency.exponentialRampToValueAtTime(fEnd, start + Math.min(safeDuration, 0.35));
    }
    if (sound.q) filter.Q.value = sound.q;
    filter.connect(gain);
    postNode = filter;
  }

  if (sound.drive) {
    const shaper = context.createWaveShaper();
    shaper.curve = getDriveCurve(context, sound.drive);
    shaper.oversample = "2x";
    shaper.connect(postNode);
    postNode = shaper;
  }

  const createVoiceOsc = (detuneOffset = 0) => {
    const osc = context.createOscillator();
    if (periodicWave) osc.setPeriodicWave(periodicWave);
    else osc.type = sound.wave ?? "triangle";
    osc.frequency.value = freq;
    if (detuneOffset) osc.detune.value = detuneOffset;
    if (sound.vibrato) {
      const vibrato = context.createOscillator();
      const depth = context.createGain();
      vibrato.frequency.value = sound.vibrato_rate ?? 5;
      depth.gain.value = sound.vibrato;
      vibrato.connect(depth).connect(osc.detune);
      vibrato.start(start);
      vibrato.stop(noteStop);
    }
    osc.connect(postNode);
    osc.start(start);
    osc.stop(noteStop);
    return osc;
  };

  const primary = sound.detune
    ? (createVoiceOsc(sound.detune / 2), createVoiceOsc(-sound.detune / 2))
    : createVoiceOsc(0);

  if (sound.noise_mix) {
    const breathSrc = context.createBufferSource();
    const breathFilter = context.createBiquadFilter();
    const breathGain = context.createGain();
    breathSrc.buffer = noise || getNoiseBuffer(context);
    breathFilter.type = "bandpass";
    breathFilter.frequency.value = Math.min(6000, Math.max(800, freq * 2.5));
    breathFilter.Q.value = 1.4;
    const breathPeak = Math.max(0.0005, (note.velocity / 800) * sound.noise_mix);
    breathGain.gain.setValueAtTime(0.0002, start);
    breathGain.gain.exponentialRampToValueAtTime(breathPeak, start + Math.min(0.04, safeDuration * 0.3));
    breathGain.gain.exponentialRampToValueAtTime(0.0002, start + Math.min(0.18, safeDuration));
    breathSrc.connect(breathFilter).connect(breathGain).connect(gain);
    breathSrc.start(start);
    breathSrc.stop(start + Math.min(0.2, safeDuration));
  }

  gain.connect(output);
  const peak = Math.max(0.002, (note.velocity / 800) * (sound.detune ? 0.65 : 1));
  const sustainRatio = sound.sustain ?? 0.55;
  const sustainLevel = Math.max(0.0005, peak * sustainRatio);
  const hasDecay = tDecay > tAttack + 0.002;
  const endLevel = hasDecay ? sustainLevel : peak;

  gain.gain.setValueAtTime(0.0005, start);
  gain.gain.exponentialRampToValueAtTime(peak, tAttack);
  if (hasDecay) {
    gain.gain.exponentialRampToValueAtTime(sustainLevel, tDecay);
  }
  if (tReleaseStart > (hasDecay ? tDecay : tAttack) + 0.001) {
    gain.gain.setValueAtTime(Math.max(0.0005, endLevel), tReleaseStart);
  }
  gain.gain.exponentialRampToValueAtTime(0.0005, noteStop);
  return primary;
}

function stopAudition() {
  if (!auditionState) return;
  const active = auditionState;
  auditionState = null;
  if (active.timer) clearTimeout(active.timer);
  active.context.close().catch(() => {});
}

async function auditionInstrument(instrumentId, mode = "single") {
  stopPlayback();
  stopAudition();
  const Audio = window.AudioContext || window.webkitAudioContext;
  if (!Audio) return;
  const context = new Audio();
  const state = auditionState = { context, timer: 0 };
  try {
    await context.resume();
    if (auditionState !== state) return;
    const spec = getInstrumentSpec(instrumentId);
    const master = context.createGain();
    master.gain.value = 1.25;
    master.connect(context.destination);
    const baseTime = context.currentTime + 0.03;

    if (instrumentId === "vocal") {
      const offsets = mode === "phrase" ? [0, 4, 7, 12] : [0];
      const step = 0.28;
      const vTrack = { role: "vocal", instrument: "vocal", voice_engine: "synth" };
      offsets.forEach((semi, idx) => {
        scheduleSynthVocal(context, master, vTrack, { pitch: 60 + semi, velocity: 98 }, baseTime + idx * step, 0, mode === "phrase" ? 0.26 : 0.6);
      });
      state.timer = setTimeout(() => { if (auditionState === state) stopAudition(); }, (offsets.length * step + 0.5) * 1000);
      return;
    }

    if (instrumentId === "drums") {
      const noise = getNoiseBuffer(context);
      const pattern = mode === "phrase"
        ? [[36, 0, 110], [42, 0.16, 75], [38, 0.32, 100], [42, 0.48, 75], [36, 0.64, 110], [46, 0.80, 82], [38, 0.96, 105], [49, 1.12, 85]]
        : [[36, 0, 112], [42, 0.14, 78], [38, 0.28, 104]];
      for (const [pitch, offset, velocity] of pattern) {
        scheduleNote(context, master, "drums", { pitch, velocity }, baseTime + offset, 0.18, noise);
      }
      const endDelay = pattern[pattern.length - 1][1] + 0.6;
      state.timer = setTimeout(() => { if (auditionState === state) stopAudition(); }, endDelay * 1000);
      return;
    }

    const [low, high] = spec.pitch_range ?? [48, 84];
    const center = Math.round((low + high) / 2 / 12) * 12;
    const rootPitch = Math.max(low, Math.min(high - (mode === "phrase" ? 12 : 0), center));
    const intervals = mode === "phrase" ? [0, 4, 7, 12] : [0];
    const step = 0.24;
    const dur = mode === "phrase" ? 0.26 : 0.58;
    const noise = spec.synth?.noise_mix ? getNoiseBuffer(context) : null;
    intervals.forEach((semi, idx) => {
      const p = Math.max(0, Math.min(127, rootPitch + semi));
      scheduleNote(context, master, instrumentId, { pitch: p, velocity: 96 }, baseTime + idx * step, dur, noise);
    });
    const totalMs = (intervals.length * step + dur + 0.45) * 1000;
    state.timer = setTimeout(() => { if (auditionState === state) stopAudition(); }, totalMs);
  } catch {
    if (auditionState === state) stopAudition();
  }
}

async function startPlayback() {
  stopAudition();
  if (!hasPlayableNotes() || playback || timelineDrag) return;
  const { plan, score } = current;
  const hasLoopRange = typeof loopRangeEnabled !== "undefined"
    && loopRangeEnabled
    && typeof selectedRange !== "undefined"
    && selectedRange
    && selectedRange[1] > selectedRange[0];
  const loopRange = hasLoopRange
    ? [Math.max(0, selectedRange[0]), Math.min(score.length_ticks, selectedRange[1])]
    : null;
  let startTick = playheadTick;
  if (loopRange && loopRange[1] > loopRange[0]) {
    if (startTick < loopRange[0] || startTick >= loopRange[1]) {
      startTick = loopRange[0];
      setPlayhead(startTick);
    }
  } else if (startTick >= score.length_ticks) {
    setPlaybackStatus("已到曲尾，请在时间轴上选择试听位置");
    return;
  }
  const playbackEndTick = loopRange && loopRange[1] > loopRange[0] ? loopRange[1] : score.length_ticks;
  const Audio = window.AudioContext || window.webkitAudioContext;
  if (!Audio) {
    setPlaybackStatus("当前浏览器不支持试听");
    return;
  }
  let state;
  try {
    const context = new Audio();
    const secondsPerTick = 60 / plan.tempo / score.ppq;
    state = playback = { context, startTick, secondsPerTick, controller: new AbortController(), trackMixNodes: new Map() };
    byId("play").disabled = true;
    byId("stop").disabled = false;
    const lyricPlay = byId("lyric-play-track");
    const lyricStop = byId("lyric-stop-track");
    if (lyricPlay) lyricPlay.disabled = true;
    if (lyricStop) lyricStop.disabled = false;
    setPlaybackStatus("正在准备试听…");
    await context.resume();
    if (playback !== state) return;

    const master = context.createGain();
    master.connect(context.destination);
    const noise = score.tracks.some((track) => instrumentByTrack(track) === "drums") ? drumNoise(context) : null;
    const manifests = new Map();
    const aiPhrasePlans = new Map();
    const aiPhraseBuffers = new Map();
    let missingAlias;
    for (const track of score.tracks) {
      if (track.muted || !isVocalTrack(track) || !track.notes.some((note) => note.tick + note.duration > startTick && note.tick < playbackEndTick)) continue;
      const manifest = track.voice_bank ? await voiceManifest(track.voice_bank).catch(() => null) : null;
      if (playback !== state) return;
      if (manifest) manifests.set(track.voice_bank, manifest);
      const isHqBank = manifest && manifest.engine === "diffsinger";
      if (isHqBank && typeof vocalAuditionMode !== "undefined" && vocalAuditionMode === "ai") {
        let planRes = await post("/api/vocal/plan", {
          notes: track.notes,
          tempo: plan.tempo,
          ppq: score.ppq,
          voice_bank: track.voice_bank,
        }).catch(() => ({ phrases: [] }));
        if (playback !== state) return;
        let phrases = Array.isArray(planRes.phrases) ? planRes.phrases : [];
        if (phrases.some((p) => !p.cached && p.end_tick > startTick)) {
          setPlaybackStatus("正在渲染 AI 人声乐句…");
          const dirtyIds = phrases.filter((p) => !p.cached && p.end_tick > startTick).map((p) => p.id);
          let renderRes = null;
          try {
            renderRes = await post("/api/vocal/render", {
              notes: track.notes,
              tempo: plan.tempo,
              ppq: score.ppq,
              voice_bank: track.voice_bank,
              phrase_ids: dirtyIds,
            });
          } catch (error) {
            if (playback !== state) return;
            missingAlias ??= `DiffSinger AI 渲染失败：${error.message}（已回退实时合成）`;
          }
          if (playback !== state) return;
          if (renderRes && Array.isArray(renderRes.phrases)) {
            phrases = renderRes.phrases;
            if (typeof refreshVocalPhrasePlan === "function") refreshVocalPhrasePlan().catch(() => {});
          }
        }
        aiPhrasePlans.set(track.id ?? track.role, phrases);
        for (const phrase of phrases) {
          if (!phrase.cached || !phrase.audio_url || phrase.end_tick <= startTick) continue;
          if (!aiPhraseBuffers.has(phrase.hash)) {
            const resp = await fetch(phrase.audio_url, { signal: state.controller.signal });
            if (resp.ok) {
              const decoded = await context.decodeAudioData(await resp.arrayBuffer());
              if (playback !== state) return;
              aiPhraseBuffers.set(phrase.hash, decoded);
            }
          }
        }
      }
    }
    const startTime = state.startTime = context.currentTime + .08;
    for (const track of score.tracks) {
      if (track.muted) continue;
      const mix = createTrackMixNode(context, master, track);
      state.trackMixNodes.set(track.role, mix);
      const trackVocalOutput = isVocalTrack(track)
        ? createVocalFxChain(context, mix.input, typeof vocalFxEnabled === "undefined" ? true : vocalFxEnabled)
        : null;
      const manifest = manifests.get(track.voice_bank);
      const isHqTrack = isVocalTrack(track) && manifest && manifest.engine === "diffsinger" && (typeof vocalAuditionMode !== "undefined" && vocalAuditionMode === "ai");
      const aiPhrases = isHqTrack ? (aiPhrasePlans.get(track.id ?? track.role) || []) : [];
      if (isHqTrack) {
        for (const phrase of aiPhrases) {
          if (!phrase.cached || phrase.end_tick <= startTick || phrase.start_tick >= playbackEndTick) continue;
          const buf = aiPhraseBuffers.get(phrase.hash);
          if (!buf) continue;
          const pStart = Math.max(phrase.start_tick, startTick);
          const pEnd = Math.min(phrase.end_tick, playbackEndTick);
          const playDur = Math.max(0, (pEnd - pStart) * secondsPerTick);
          if (playDur <= 0) continue;
          const offsetSec = Math.max(0, (pStart - phrase.start_tick) * secondsPerTick);
          const when = startTime + (pStart - startTick) * secondsPerTick;
          const src = context.createBufferSource();
          src.buffer = buf;
          src.connect(trackVocalOutput);
          src.start(when, offsetSec, playDur);
        }
      }
      for (const note of track.notes) {
        const endTick = note.tick + note.duration;
        if (endTick <= startTick || note.tick >= playbackEndTick) continue;
        const noteStart = Math.max(note.tick, startTick);
        const noteEnd = Math.min(endTick, playbackEndTick);
        const start = startTime + (noteStart - startTick) * secondsPerTick;
        const duration = (noteEnd - noteStart) * secondsPerTick;
        if (duration <= 0) continue;
        if (isVocalTrack(track)) {
          if (isHqTrack) {
            const coveredByHq = aiPhrases.some((p) => p.cached && aiPhraseBuffers.has(p.hash) && note.tick >= p.start_tick && endTick <= p.end_tick);
            if (!coveredByHq) scheduleSynthVocal(context, trackVocalOutput, track, note, start, (noteStart - note.tick) * secondsPerTick, duration);
          } else {
            scheduleSynthVocal(context, trackVocalOutput, track, note, start, (noteStart - note.tick) * secondsPerTick, duration);
          }
        } else {
          scheduleNote(context, mix.input, instrumentByTrack(track), note, start, duration, noise);
        }
      }
    }
    const baseStatus = loopRange ? "正在循环试听选段" : "正在试听";
    setPlaybackStatus(missingAlias ? `${baseStatus} · ${missingAlias}` : baseStatus);
    const animate = () => {
      if (playback !== state) return;
      const tick = playbackTick(state);
      if (tick >= playbackEndTick) {
        const keepLooping = !!loopRange
          && typeof loopRangeEnabled !== "undefined"
          && loopRangeEnabled
          && typeof selectedRange !== "undefined"
          && selectedRange
          && selectedRange[1] > selectedRange[0];
        if (keepLooping) {
          const nextStart = Math.max(0, selectedRange[0]);
          stopPlayback("");
          setPlayhead(nextStart);
          revealPlayhead(nextStart);
          startPlayback();
          return;
        }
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
  if (byId("instrument-picker-dialog")?.open || byId("new-project-dialog")?.open) return;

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

function encodeWavPcm16(audioBuffer) {
  const numChannels = audioBuffer.numberOfChannels;
  const sampleRate = audioBuffer.sampleRate;
  const length = audioBuffer.length;
  const bytesPerSample = 2;
  const dataSize = length * numChannels * bytesPerSample;
  const buffer = new ArrayBuffer(44 + dataSize);
  const view = new DataView(buffer);
  const writeStr = (offset, str) => {
    for (let i = 0; i < str.length; i++) view.setUint8(offset + i, str.charCodeAt(i));
  };
  writeStr(0, "RIFF");
  view.setUint32(4, 36 + dataSize, true);
  writeStr(8, "WAVE");
  writeStr(12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, numChannels, true);
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * numChannels * bytesPerSample, true);
  view.setUint16(32, numChannels * bytesPerSample, true);
  view.setUint16(34, 16, true);
  writeStr(36, "data");
  view.setUint32(40, dataSize, true);

  let offset = 44;
  for (let i = 0; i < length; i++) {
    for (let ch = 0; ch < numChannels; ch++) {
      const sample = Math.max(-1, Math.min(1, audioBuffer.getChannelData(ch)[i]));
      view.setInt16(offset, sample < 0 ? sample * 0x8000 : sample * 0x7fff, true);
      offset += 2;
    }
  }
  return new Blob([buffer], { type: "audio/wav" });
}

function scheduleSynthVocal(context, output, track, note, start, elapsed, duration) {
  if (duration <= 0.015) return null;
  const tuning = { ...voiceDefaults, ...note.vocal };
  const noteDuration = Math.max(0.02, elapsed + duration);
  const baseFreq = 440 * 2 ** ((note.pitch - 69) / 12);

  // Soft glottal pulse source (warm dual-detuned triangle + lowpass roll-off) instead of harsh naked sawtooth.
  const oscMain = context.createOscillator();
  oscMain.type = "triangle";
  oscMain.frequency.value = baseFreq;

  const oscWarm = context.createOscillator();
  oscWarm.type = "sawtooth";
  oscWarm.frequency.value = baseFreq;
  oscWarm.detune.value = 3.5;

  const sawMix = context.createGain();
  sawMix.gain.value = 0.22;

  const steps = 64;
  const curve = new Float32Array(steps);
  for (let i = 0; i < steps; i++) {
    const progress = (elapsed + (duration * i) / (steps - 1)) / noteDuration;
    const localTime = progress * noteDuration;
    const glide = Math.min(0.12, noteDuration / 3);
    const incoming = tuning.glide_in * Math.max(0, 1 - localTime / glide);
    const outgoing = tuning.glide_out * Math.max(0, 1 - (noteDuration - localTime) / glide);
    const vibRamp = Math.min(1, Math.max(0, (localTime - glide) / 0.08));
    const vibrato = tuning.vibrato_depth * Math.sin(2 * Math.PI * tuning.vibrato_rate * localTime) * vibRamp;
    const envVal = typeof pitchEnvelopeAt === "function" ? pitchEnvelopeAt(tuning.pitch_envelope, progress) : 0;
    curve[i] = Math.max(-1200, Math.min(1200, tuning.cents + incoming + outgoing + vibrato + envVal));
  }
  oscMain.detune.setValueCurveAtTime(curve, start, duration);
  oscWarm.detune.setValueCurveAtTime(curve.map((c) => c + 3.5), start, duration);

  const glottalLpf = context.createBiquadFilter();
  glottalLpf.type = "lowpass";
  glottalLpf.frequency.value = Math.min(3200, Math.max(1400, baseFreq * 5.5));
  glottalLpf.Q.value = 0.7;

  const f1 = context.createBiquadFilter();
  f1.type = "bandpass";
  f1.frequency.value = 620;
  f1.Q.value = 3.2;
  const f2 = context.createBiquadFilter();
  f2.type = "bandpass";
  f2.frequency.value = 1220;
  f2.Q.value = 4.2;

  const body = context.createBiquadFilter();
  body.type = "lowpass";
  body.frequency.value = 1800;
  body.Q.value = 0.6;

  const f1Gain = context.createGain();
  f1Gain.gain.value = 0.65;
  const f2Gain = context.createGain();
  f2Gain.gain.value = 0.35;
  const bodyGain = context.createGain();
  bodyGain.gain.value = 0.45;

  const envGain = context.createGain();
  const volume = Math.max(0.002, (tuning.volume / 100) * (note.velocity / 127) * 0.36);
  const fadeIn = Math.min(0.032, duration / 3);
  const fadeOut = Math.min(0.04, duration / 3);
  envGain.gain.setValueAtTime(0, start);
  envGain.gain.linearRampToValueAtTime(volume, start + fadeIn);
  envGain.gain.setValueAtTime(volume, start + duration - fadeOut);
  envGain.gain.linearRampToValueAtTime(0, start + duration);

  oscMain.connect(glottalLpf);
  oscWarm.connect(sawMix).connect(glottalLpf);
  glottalLpf.connect(f1).connect(f1Gain).connect(envGain);
  glottalLpf.connect(f2).connect(f2Gain).connect(envGain);
  glottalLpf.connect(body).connect(bodyGain).connect(envGain);
  envGain.connect(output);

  oscMain.start(start);
  oscWarm.start(start);
  oscMain.stop(start + duration);
  oscWarm.stop(start + duration);
  return oscMain;
}

function trackGainValue(track) {
  const vol = Number.isFinite(track?.volume) ? track.volume : 100;
  return Math.max(0, Math.min(1.5, vol / 100));
}

function trackPanValue(track) {
  const pan = Number.isFinite(track?.pan) ? track.pan : 0;
  return Math.max(-1, Math.min(1, pan / 100));
}

function createTrackMixNode(context, destination, track) {
  const gain = context.createGain();
  gain.gain.value = trackGainValue(track);
  let panner = null;
  if (typeof context.createStereoPanner === "function") {
    panner = context.createStereoPanner();
    panner.pan.value = trackPanValue(track);
    gain.connect(panner).connect(destination);
  } else {
    gain.connect(destination);
  }
  return { input: gain, gain, panner };
}

function updateLiveTrackMix(track) {
  const node = playback?.trackMixNodes?.get(track?.role);
  if (!node || !playback?.context) return;
  const now = playback.context.currentTime;
  node.gain.gain.setTargetAtTime(trackGainValue(track), now, 0.015);
  if (node.panner) node.panner.pan.setTargetAtTime(trackPanValue(track), now, 0.015);
}

function createVocalFxChain(context, destination, enabled = true) {
  const input = context.createGain();
  if (!enabled) {
    input.connect(destination);
    return input;
  }
  const hpf = context.createBiquadFilter();
  hpf.type = "highpass";
  hpf.frequency.value = 85;
  hpf.Q.value = 0.7;

  const air = context.createBiquadFilter();
  air.type = "highshelf";
  air.frequency.value = 3800;
  air.gain.value = 2.5;

  const comp = context.createDynamicsCompressor();
  comp.threshold.value = -18;
  comp.knee.value = 18;
  comp.ratio.value = 3;
  comp.attack.value = 0.008;
  comp.release.value = 0.14;

  const dry = context.createGain();
  dry.gain.value = 0.95;
  const wet = context.createGain();
  wet.gain.value = 0.16;

  const reverb = context.createConvolver();
  const irLen = Math.max(1, Math.floor(context.sampleRate * 0.55));
  const irBuf = context.createBuffer(1, irLen, context.sampleRate);
  const irData = irBuf.getChannelData(0);
  let seed = 1337;
  let lp1 = 0;
  let lp2 = 0;
  const preDelay = Math.floor(context.sampleRate * 0.012);
  for (let i = preDelay; i < irLen; i++) {
    seed = (seed * 16807) % 2147483647;
    const white = (seed / 1073741823.5) - 1;
    lp1 = lp1 * 0.72 + white * 0.28;
    lp2 = lp2 * 0.68 + lp1 * 0.32;
    const progress = (i - preDelay) / Math.max(1, irLen - preDelay);
    const fadeIn = Math.min(1, (i - preDelay) / Math.max(1, context.sampleRate * 0.015));
    const decay = Math.pow(1 - progress, 3.1) * fadeIn;
    irData[i] = lp2 * decay;
  }
  reverb.buffer = irBuf;

  input.connect(hpf).connect(air).connect(comp);
  comp.connect(dry).connect(destination);
  comp.connect(reverb).connect(wet).connect(destination);
  return input;
}

async function previewVocalPhraseAudio(audioUrl, statusEl, phrase = null) {
  stopPlayback();
  stopAudition();
  const Audio = window.AudioContext || window.webkitAudioContext;
  if (!Audio) throw new Error("当前浏览器不支持试听");
  const context = new Audio();
  const controller = new AbortController();
  const hasRange = Number.isFinite(phrase?.start_tick);
  const startTick = hasRange ? phrase.start_tick : playheadTick;
  const secondsPerTick = 60 / (current?.plan?.tempo ?? 120) / (current?.score?.ppq ?? 480);
  const state = playback = { context, controller, startTick, secondsPerTick, frame: 0 };
  byId("play").disabled = true;
  byId("stop").disabled = false;
  const lyricPlay = byId("lyric-play-track");
  const lyricStop = byId("lyric-stop-track");
  if (lyricPlay) lyricPlay.disabled = true;
  if (lyricStop) lyricStop.disabled = false;
  if (hasRange) {
    setPlayhead(startTick);
    if (typeof revealPlayhead === "function") revealPlayhead(startTick);
  }
  try {
    await context.resume();
    if (playback !== state) return;
    const response = await fetch(audioUrl, { signal: controller.signal });
    if (!response.ok) throw new Error("无法加载 AI 乐句音频");
    const buffer = await context.decodeAudioData(await response.arrayBuffer());
    if (playback !== state) return;
    const vocalOut = createVocalFxChain(context, context.destination, typeof vocalFxEnabled === "undefined" ? true : vocalFxEnabled);
    const src = context.createBufferSource();
    src.buffer = buffer;
    src.connect(vocalOut);
    const startTime = context.currentTime + 0.02;
    state.startTime = startTime;
    src.start(startTime);
    const stopTime = startTime + buffer.duration;
    const endTick = Number.isFinite(phrase?.end_tick)
      ? phrase.end_tick
      : Math.min(current?.score?.length_ticks ?? startTick, startTick + buffer.duration / secondsPerTick);
    if (statusEl) statusEl.textContent = "正在试听高清人声乐句…";
    const animate = () => {
      if (playback !== state) return;
      const tick = Math.min(endTick, playbackTick(state));
      setPlayhead(tick);
      if (typeof revealPlayhead === "function") revealPlayhead();
      if (context.currentTime >= stopTime + 0.03) {
        stopPlayback("乐句试听结束");
        setPlayhead(startTick);
        if (typeof revealPlayhead === "function") revealPlayhead();
        if (statusEl) statusEl.textContent = "乐句试听结束";
        return;
      }
      state.frame = requestAnimationFrame(animate);
    };
    animate();
  } catch (error) {
    if (playback === state) stopPlayback(error?.name === "AbortError" ? "已停止" : "");
    if (error?.name !== "AbortError") throw error;
  }
}

async function previewVocalNote(track, note) {
  stopPlayback();
  stopAudition();
  const Audio = window.AudioContext || window.webkitAudioContext;
  if (!Audio) throw new Error("当前浏览器不支持试听");

  const context = new Audio();
  const state = auditionState = { context, timer: 0 };
  try {
    await context.resume();
    if (auditionState !== state) return;
    const secondsPerTick = 60 / (current?.plan?.tempo ?? 120) / (current?.score?.ppq ?? 480);
    const duration = Math.max(0.25, Math.min(3.5, note.duration * secondsPerTick));
    const master = context.createGain();
    master.connect(context.destination);
    scheduleSynthVocal(context, master, track, note, context.currentTime + 0.03, 0, duration);
    state.timer = setTimeout(() => { if (auditionState === state) stopAudition(); }, (duration + 0.4) * 1000);
  } catch (error) {
    if (auditionState === state) stopAudition();
    throw error;
  }
}

async function exportVocalTrackWav(track) {
  if (!track || !isVocalTrack(track)) throw new Error("请先选中一条人声轨道");
  if (!track.notes.length) throw new Error("当前人声轨道没有音符");
  const manifest = track.voice_bank ? await voiceManifest(track.voice_bank).catch(() => null) : null;

  const Offline = window.OfflineAudioContext || window.webkitOfflineAudioContext;
  if (!Offline) throw new Error("当前浏览器不支持离线音频渲染");

  const sampleRate = 44100;
  const secondsPerTick = 60 / current.plan.tempo / current.score.ppq;
  const totalSeconds = Math.max(1, current.score.length_ticks * secondsPerTick + 0.6);
  const offline = new Offline(1, Math.ceil(totalSeconds * sampleRate), sampleRate);
  const master = offline.createGain();
  master.gain.value = trackGainValue(track);
  master.connect(offline.destination);
  const vocalOutput = createVocalFxChain(offline, master, typeof vocalFxEnabled === "undefined" ? true : vocalFxEnabled);

  if (manifest && manifest.engine === "diffsinger") {
    const renderedPhrases = await post("/api/vocal/render", {
      notes: track.notes,
      tempo: current.plan.tempo,
      ppq: current.score.ppq,
      voice_bank: track.voice_bank,
    });
    for (const phrase of renderedPhrases.phrases || []) {
      if (!phrase.audio_url) continue;
      const resp = await fetch(phrase.audio_url);
      if (!resp.ok) continue;
      const buf = await offline.decodeAudioData(await resp.arrayBuffer());
      const src = offline.createBufferSource();
      src.buffer = buf;
      src.connect(vocalOutput);
      src.start(0.05 + phrase.start_tick * secondsPerTick);
    }
  } else {
    for (const note of track.notes) {
      scheduleSynthVocal(offline, vocalOutput, track, note, 0.05 + note.tick * secondsPerTick, 0, note.duration * secondsPerTick);
    }
  }

  const rendered = await offline.startRendering();
  const blob = encodeWavPcm16(rendered);
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  const safeTitle = (project?.title || "musiccraft").replace(/[\\/:*?"<>|\x00-\x1f]/g, "_");
  const safeTrack = (track.name || track.role).replace(/[\\/:*?"<>|\x00-\x1f]/g, "_");
  link.href = url;
  link.download = `${safeTitle}-${safeTrack}.wav`;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  return { missingCount: 0 };
}
