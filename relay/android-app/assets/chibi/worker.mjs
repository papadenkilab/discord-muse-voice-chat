// Androidアプリ内の接続用コード (chibi-runtime 公式配布物ではない)。
// 不可視WebView内のWorkerとして動き、APK同梱モデルだけで合成する。
// 入力文は端末外へ送らない (fetch先はアプリ内アセットのみ)。
import { load } from "./js/tts.mjs";

const base = new URL("./models/", import.meta.url).href;
let speaker = null;

try {
  speaker = await load("chibi-tts", { base, cache: false });
  self.postMessage({ type: "ready", sampleRate: speaker.sampleRate, voices: speaker.voices });
} catch (error) {
  self.postMessage({ type: "init-error", error: String(error?.message || error) });
}

self.onmessage = (event) => {
  const message = event.data || {};
  if (message.type !== "speak") return;
  try {
    if (!speaker) throw new Error("chibi-ttsの初期化に失敗しました");
    const result = speaker.speak(message.text, {
      voice: message.voice,
      speed: message.speed,
    });
    if (!result.audio.length) throw new Error("音声を生成できませんでした");
    const pcm = new Int16Array(result.audio.length);
    for (let i = 0; i < result.audio.length; i++) {
      const sample = Math.max(-1, Math.min(1, result.audio[i]));
      pcm[i] = sample < 0 ? Math.round(sample * 32768) : Math.round(sample * 32767);
    }
    self.postMessage({
      type: "audio",
      id: message.id,
      sampleRate: result.sampleRate,
      samples: pcm.length,
      pcm: pcm.buffer,
    }, [pcm.buffer]);
  } catch (error) {
    self.postMessage({ type: "speak-error", id: message.id, error: String(error?.message || error) });
  }
};
