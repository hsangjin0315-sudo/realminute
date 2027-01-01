const SYNTH_SCRIPT = `(() => {
  const entries = [];
  const counts = { getUserMediaCalls: 0, streamsReturned: 0, tracksReleased: 0, failures: 0, enumerateCalls: 0 };
  const md = navigator.mediaDevices;
  const fail = () => {
    counts.failures += 1;
    throw new DOMException("synthetic microphone unavailable", "NotSupportedError");
  };
  async function syntheticGetUserMedia() {
    counts.getUserMediaCalls += 1;
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!md || !AC) fail();
    let ctx = null;
    try {
      ctx = new AC();
      const osc = ctx.createOscillator();
      osc.frequency.value = 440;
      const dest = ctx.createMediaStreamDestination();
      osc.connect(dest);
      osc.start();
      const stream = dest.stream;
      for (const track of stream.getTracks()) {
        const stop = track.stop.bind(track);
        let done = false;
        track.stop = () => {
          if (!done) {
            done = true;
            counts.tracksReleased += 1;
          }
          stop();
        };
      }
      entries.push({ ctx, osc, stream });
      counts.streamsReturned += 1;
      return stream;
    } catch (err) {
      try {
        if (ctx) ctx.close();
      } catch (ignored) {}
      fail();
    }
  }
  async function syntheticEnumerateDevices() {
    counts.enumerateCalls += 1;
    return [{ kind: "audioinput", deviceId: "caption-preview-synth", groupId: "caption-preview-synth", label: "Caption preview synthetic microphone" }];
  }
  function syntheticDescribe() {
    return {
      installed: true,
      origin: "caption-preview-host",
      getUserMediaCalls: counts.getUserMediaCalls,
      streamsReturned: counts.streamsReturned,
      tracksReleased: counts.tracksReleased,
      failures: counts.failures,
      enumerateCalls: counts.enumerateCalls,
      streams: entries.map((entry, index) => ({
        id: index + 1,
        tracks: entry.stream.getTracks().map((track) => ({ kind: track.kind, readyState: track.readyState, muted: track.muted })),
      })),
    };
  }
  function syntheticDispose() {
    let stopped = 0;
    let closed = 0;
    for (const entry of entries) {
      try {
        entry.osc.stop();
      } catch (ignored) {}
      for (const track of entry.stream.getTracks()) {
        if (track.readyState === "live") {
          try {
            track.stop();
            stopped += 1;
          } catch (ignored) {}
        }
      }
      try {
        entry.ctx.close();
        closed += 1;
      } catch (ignored) {}
    }
    return { stopped, closed };
  }
  if (md) {
    md.getUserMedia = syntheticGetUserMedia;
    md.enumerateDevices = syntheticEnumerateDevices;
  }
  Object.defineProperty(window, "__captionSynth", {
    value: { installed: !!md, origin: "caption-preview-host", describe: syntheticDescribe, dispose: syntheticDispose },
    writable: false,
    configurable: false,
  });
})();`;

module.exports = { SYNTH_SCRIPT, SYNTH_PROVENANCE_PROPERTY: "__captionSynth" };
