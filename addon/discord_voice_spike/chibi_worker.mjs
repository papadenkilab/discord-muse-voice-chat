#!/usr/bin/env node
// chibi-tts 常駐ワーカー (JSON Lines)。
// 起動時にモデルをロードして {"type":"ready",...} を1行出し、
// 以後 stdin の {"type":"synthesize","id":..,"text":..,"voice":"mio"}
// ごとに {"type":"end","id":..,"sample_rate":24000,"pcm":"<base64>"} を返す。
// pcm は 16bit LE モノラル。失敗時は {"type":"error","id":..,"error":..}。
// モデル配置: <CHIBI_MODEL_DIR>/chibi-tts/chibi-runtime/chibi-tts-int4.gguf
//             <CHIBI_MODEL_DIR>/chibi-yomi/chibi-runtime/chibi-yomi-int4.gguf
//             <CHIBI_MODEL_DIR>/chibi-yomi/words.tsv
import { load } from "chibi-runtime/tts";
import { pathToFileURL } from "node:url";
import { resolve } from "node:path";

const modelDir = resolve(
  process.env.CHIBI_MODEL_DIR ||
    new URL("./models/chibi", import.meta.url).pathname,
);
const base = pathToFileURL(modelDir + "/").href;

let speaker;
try {
  const t0 = performance.now();
  speaker = await load("chibi-tts", { base });
  process.stdout.write(
    JSON.stringify({
      type: "ready",
      voices: speaker.voices,
      sample_rate: speaker.sampleRate,
      load_ms: Math.round(performance.now() - t0),
    }) + "\n",
  );
} catch (e) {
  process.stdout.write(
    JSON.stringify({ type: "fatal", error: String(e?.message ?? e) }) + "\n",
  );
  process.exit(1);
}

function pcmBase64(audio) {
  const buf = Buffer.alloc(audio.length * 2);
  for (let i = 0; i < audio.length; i++) {
    const v = Math.max(-1, Math.min(1, audio[i]));
    buf.writeInt16LE(Math.round(v * 32767), i * 2);
  }
  return buf.toString("base64");
}

// 入力上限: 1行 (JSON) と text の長さ。readline は改行が来るまで
// 無制限に溜めるため使わず、チャンク単位で読みながら上限を超えた行は
// 改行まで読み捨てる。text 上限はワーカー側 max_reply_chars の
// 設定上限 (20000) と同じ。
const MAX_LINE_BYTES = 256 * 1024;
const MAX_TEXT_CHARS = 20000;

async function* readLinesCapped(stream) {
  let buf = Buffer.alloc(0);
  let discarding = false; // 上限超過行を改行まで読み捨て中
  for await (const chunk of stream) {
    buf = buf.length ? Buffer.concat([buf, chunk]) : chunk;
    for (;;) {
      const nl = buf.indexOf(0x0a);
      if (discarding) {
        if (nl < 0) {
          buf = Buffer.alloc(0);
          break;
        }
        buf = buf.subarray(nl + 1);
        discarding = false;
        continue;
      }
      if (nl < 0) {
        if (buf.length > MAX_LINE_BYTES) {
          discarding = true;
          buf = Buffer.alloc(0);
        }
        break;
      }
      const line = buf.subarray(0, nl);
      buf = buf.subarray(nl + 1);
      if (line.length <= MAX_LINE_BYTES) yield line;
      // 上限超過行は黙って捨てる (id が読めないため応答もしない。
      // 正規の親は上限内で送るので、超過は異常入力として扱う)
    }
  }
  if (!discarding && buf.length && buf.length <= MAX_LINE_BYTES) {
    yield buf;
  }
}

for await (const lineBuf of readLinesCapped(process.stdin)) {
  const line = lineBuf.toString("utf8").replace(/\r$/, "");
  if (!line.trim()) continue;
  let req;
  try {
    req = JSON.parse(line);
  } catch {
    continue;
  }
  // "null" や数値・配列等の行で落ちない (オブジェクト以外は無視)
  if (!req || typeof req !== "object" || Array.isArray(req)) continue;
  if (req.type !== "synthesize") continue;
  const text = typeof req.text === "string" ? req.text : "";
  if (text.length > MAX_TEXT_CHARS) {
    process.stdout.write(
      JSON.stringify({
        type: "error",
        id: req.id,
        error: `text が上限 ${MAX_TEXT_CHARS} 文字を超えています`,
      }) + "\n",
    );
    continue;
  }
  try {
    const result = speaker.speak(text, {
      voice: typeof req.voice === "string" && req.voice ? req.voice : "mio",
    });
    process.stdout.write(
      JSON.stringify({
        type: "end",
        id: req.id,
        sample_rate: result.sampleRate,
        pcm: pcmBase64(result.audio),
      }) + "\n",
    );
  } catch (e) {
    process.stdout.write(
      JSON.stringify({
        type: "error",
        id: req.id,
        error: String(e?.message ?? e),
      }) + "\n",
    );
  }
}
