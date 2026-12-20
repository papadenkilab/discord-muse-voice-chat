// chibi-tts from the npm package: its build for this browser, a model file, and a Speaker that reads Japanese
// text with chibi-yomi and speaks it, sentence by sentence, as chibi-tts's demo does.
import { modelFile } from "./fetch.mjs";
import { finished, reader as symbolReader, sentences, shorter } from "./frontend.js";
import { initialised, place, relaxed } from "./load.mjs";
import { load as loadReader } from "./yomi.mjs";

/** chibi-tts's wasm-bindgen module, built with relaxed SIMD where the browser has it and with SIMD elsewhere. */
export const runtime = async () => relaxed
  ? initialised(await import("../dist/tts/web/relaxed/chibi_tts.js"), new URL("../dist/tts/web/relaxed/chibi_tts_bg.wasm", import.meta.url))
  : initialised(await import("../dist/tts/web/simd/chibi_tts.js"), new URL("../dist/tts/web/simd/chibi_tts_bg.wasm", import.meta.url));

const PITCH = ["", "L", "H", "F"];
// The model sometimes peaks above 1.0, which would clip in a 16-bit file; the whole clip is then scaled down.
const PEAK = 0.99;

export { layer1 } from "./layer1.mjs";

// A reader's layer 1 that is not of the layout would be spoken all the same, as other sounds than the text's.
function checked(layer) {
  const { symbols, pitch } = layer;
  if (!Array.isArray(symbols) || !Array.isArray(pitch) || symbols.length !== pitch.length) {
    throw new Error(`the reader's layer 1 needs as many pitch values as symbols; it has ${symbols?.length} symbols and ${pitch?.length} pitch values`);
  }
  if (symbols[0] !== "<bos>" || symbols[symbols.length - 1] !== "<eos>") {
    throw new Error("the reader's layer 1 starts with <bos> and ends with <eos>");
  }
  const wrong = pitch.find((value) => !Number.isInteger(value) || value < 0 || value >= PITCH.length);
  if (wrong !== undefined) throw new Error(`the reader's layer 1 has the pitch value ${wrong}; a pitch value is 0, 1, 2 or 3`);
  return layer;
}

export class Speaker {
  /**
   * `synthesizer` is chibi-tts's Synthesizer. `reader` reads a sentence: chibi-yomi's Reader with its dictionary set,
   * or any object whose read_layer1(sentence) gives layer 1 of layout ja-l1-1, {symbols, pitch}, or its JSON.
   */
  constructor(synthesizer, reader) {
    this.synthesizer = synthesizer;
    this.reader = reader;
    this.voices = synthesizer.voices();
    this.sampleRate = synthesizer.sample_rate();
    this.maxTokens = synthesizer.max_tokens();
    this.pitchValues = synthesizer.pitch_values();
    this.frontend = symbolReader(synthesizer.symbols());
  }

  /** A sentence's utterances, {ids, stress, text}: one, or more where it has more phonemes than the model takes. */
  utterances(sentence) {
    const read = this.reader.read_layer1(sentence.normalize("NFKC").trim());
    const layer = typeof read === "string" ? JSON.parse(read) : read;
    // chibi-yomi gives no symbols for a sentence it cannot read.
    const result = layer.symbols.length ? this.frontend.fromLayer1(checked(layer).symbols, layer.pitch, this.pitchValues) : null;
    if (!result) return [];
    if (result.ids.length <= this.maxTokens - 12) {
      return [{ ids: result.ids, stress: result.stress, text: result.symbols.map((s, i) => s + PITCH[result.stress[i]]).join(" ") }];
    }
    return shorter(sentence).flatMap((part) => this.utterances(part));
  }

  /** The samples of one utterance. `voice` is a name of `voices` or its index. */
  synthesize(utterance, { voice = 0, speed = 1 } = {}) {
    const index = typeof voice === "number" ? voice : this.voices.indexOf(voice);
    if (index < 0 || index >= this.voices.length) throw new Error(`no voice ${voice}; the voices are ${this.voices.join(", ")}`);
    return this.synthesizer.synthesize(Uint32Array.from(utterance.ids), Uint32Array.from(utterance.stress), index, speed, 0, 1, 0,
                                       new Float32Array(0), new Float32Array(0));
  }

  /** Text, split into sentences, as {audio (Float32Array), sampleRate, phonemes: [{sentence, text}]}. */
  speak(text, options = {}) {
    const chunks = [];
    const phonemes = [];
    for (const sentence of sentences(finished(text))) {
      for (const utterance of this.utterances(sentence)) {
        chunks.push(this.synthesize(utterance, options));
        phonemes.push({ sentence, text: utterance.text });
      }
    }
    if (!chunks.length) throw new Error("chibi-tts reads Japanese sentences only.");
    const audio = new Float32Array(chunks.reduce((sum, c) => sum + c.length, 0));
    let offset = 0;
    for (const chunk of chunks) {
      audio.set(chunk, offset);
      offset += chunk.length;
    }
    limitPeak(audio);
    return { audio, sampleRate: this.sampleRate, phonemes };
  }
}

/** Scales the whole clip down where it peaks above PEAK. */
export function limitPeak(audio) {
  let loudest = 0;
  for (const v of audio) loudest = Math.max(loudest, Math.abs(v));
  if (loudest > PEAK) for (let i = 0; i < audio.length; i++) audio[i] *= PEAK / loudest;
}

/**
 * A Speaker of `model`: "chibi-tts" or "chibi-tts:int8", a repository on the Hub laid out as chibi-tts's, or the file's
 * bytes. `reader` reads the text, as Speaker's does; by default chibi-yomi int4 with its dictionary, from `base` or
 * `hub` as the voice model is, and with a `reader` given chibi-yomi is not fetched. The other options say where the
 * voice model comes from.
 */
export async function load(model = "chibi-tts", { reader, ...options } = {}) {
  const { base, hub, cache } = options;
  const [tts, chosen, bytes] = await Promise.all([runtime(), reader ?? loadReader("chibi-yomi", { base, hub, cache }),
                                                  modelFile("chibi-tts", model, options)]);
  place(tts, bytes);
  return new Speaker(tts.Synthesizer.from_reserved(), chosen);
}
