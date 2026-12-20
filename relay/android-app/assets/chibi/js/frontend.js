// Japanese front end for the browser: layer 1 of layout ja-l1-1 (from chibi-yomi, or from Haqumei's Numeric
// prosody marks and NJD words) -> what a model reads. A line-for-line port of chibi_tts.text (Python: tokenize,
// nucleus_flags, falls_within_phrases, mark_nuclei, devoice, model_input); keep the two alike. An ES module copy of
// chibi-tts's web/public/frontend.js, with the same functions and behaviour.

const PAD = "<pad>", BOS = "<bos>", EOS = "<eos>", SP = "<sp>", UNK = "<unk>";
const PUNCTUATION = ["_", "?", "!"];
const BOUNDARY_MARKS = { "#": SP, "sp": SP, "_": "_", "pau": "_", "?": "?", "!": "!" };
const IGNORED_MARKS = new Set(["{", "}", "^", "$"]);
const ALLOPHONES = { Nd: "N", Ng: "N", Nm: "N", Npl: "N", Nq: "N", Nr: "N",
                     clk: "cl", clp: "cl", clq: "cl", cls: "cl", clt: "cl", clv: "cl" };
const PITCH = { "0": 1, "1": 2 };
// Of two boundary tokens in a row only the stronger is kept: 「そう、？」 keeps its question.
const RANK = { [SP]: 0, "_": 1, "?": 2, "!": 2 };

// symbols: the model's inventory in id order (the model file's input.symbols).
function tokenizer(symbols) {
  const id = new Map(symbols.map((symbol, index) => [symbol, index]));
  const specials = new Set([PAD, BOS, EOS, SP, UNK, ...PUNCTUATION]);
  const phones = new Set(symbols.filter((symbol) => !specials.has(symbol)));

  return function tokenize(marks) {
    const out = [BOS], stress = [0], unknown = [];
    const boundary = (token) => {
      const last = out[out.length - 1];
      if (last === BOS) return;
      if (last === SP || PUNCTUATION.includes(last)) {
        if (RANK[token] > RANK[last]) out[out.length - 1] = token;
        return;
      }
      out.push(token);
      stress.push(0);
    };
    for (let mark of marks) {
      if (IGNORED_MARKS.has(mark)) continue;
      if (mark in BOUNDARY_MARKS) { boundary(BOUNDARY_MARKS[mark]); continue; }
      const colon = mark.lastIndexOf(":");
      let phone = colon > 0 ? mark.slice(0, colon) : mark;
      const level = colon > 0 ? mark.slice(colon + 1) : "";
      phone = ALLOPHONES[phone] || phone;
      if (!phones.has(phone)) { unknown.push(phone); phone = UNK; }
      out.push(phone);
      stress.push(PITCH[level] || 0);
    }
    while (out[out.length - 1] === SP) { out.pop(); stress.pop(); }
    out.push(EOS);
    stress.push(0);
    if (!out.some((s) => phones.has(s) || s === UNK)) return null;     // nothing to pronounce
    return { symbols: out, ids: out.map((s) => id.get(s)), stress, unknown };
  };
}

// Layer 1 (chibi_tts.text): pitch 3 is a high mora with a fall after it; vowels are devoiced by rule.
const LOW = 1, HIGH = 2, FALL = 3;
const MORA_END = new Set(["a", "i", "u", "e", "o", "A", "I", "U", "E", "O", "N", "cl"]);
const FOLD = { A: "a", I: "i", U: "u", E: "e", O: "o" };
const VOICELESS_ONSETS = new Set(["k", "s", "t", "h", "p", "f", "sh", "ch", "ts", "ky", "hy", "py", "fy", "ty", "kw"]);
const FRICATIVES = new Set(["s", "sh", "h", "f", "hy", "fy"]);
const FINAL = new Set(["_", "?", "!", EOS]);
const PAUSE_READINGS = new Set(["、", "？", "?", "！", "!"]);

// Haqumei's NJD words (Phonemizer.words: reading, pronunciation, accent type, morae and chain flag, one word a
// line) -> whether each mora is the nucleus of its accent phrase. A phrase starts at a word not chained to the one
// before or after a pause; its accent type is its first word's: 0 is flat, k puts the nucleus on its k-th mora.
function nucleusFlags(words) {
  const phrases = [];
  let pause = false;
  for (const line of words.split("\n")) {
    if (!line) continue;
    const [read, pron, accent, morae, chain] = line.split("\t");
    if (Number(morae) === 0) {
      pause = pause || PAUSE_READINGS.has(read) || PAUSE_READINGS.has(pron);
      continue;
    }
    if (phrases.length && Number(chain) === 1 && !pause) phrases[phrases.length - 1][0] += Number(morae);
    else phrases.push([Number(morae), Number(accent)]);
    pause = false;
  }
  return phrases.flatMap(([morae, accent]) => Array.from({ length: morae }, (_, k) => k + 1 === accent));
}

// When the words cannot be matched to the morae: a high mora followed by a low one in its phrase.
function fallsWithinPhrases(phones) {
  const flags = [];
  let phrase = [];
  phones.symbols.forEach((s, i) => {
    if (MORA_END.has(s)) phrase.push(phones.stress[i]);
    else if (s === SP || s === EOS || PUNCTUATION.includes(s)) {
      for (let k = 0; k + 1 < phrase.length; k++) flags.push(phrase[k] === HIGH && phrase[k + 1] === LOW);
      if (phrase.length) flags.push(false);
      phrase = [];
    }
  });
  return flags;
}

// symbols: the model's inventory in id order. read(marks, words, pitchLevels) gives what that model reads of
// Haqumei's output, or null when there is nothing to pronounce; read.layer1(marks, words) gives layer 1 of it, and
// read.fromLayer1(symbols, pitch, pitchLevels) what the model reads of any front end's layer 1 (chibi-yomi's).
function reader(symbols) {
  const tokenize = tokenizer(symbols);
  const id = new Map(symbols.map((symbol, index) => [symbol, index]));
  const specials = new Set([PAD, BOS, EOS, SP, UNK, ...PUNCTUATION]);
  const phones = new Set(symbols.filter((symbol) => !specials.has(symbol)));
  const result = (symbols, stress, unknown) => ({ symbols, ids: symbols.map((s) => id.get(s)), stress, unknown });

  function markNuclei(tokens, flags) {
    const morae = [];
    let onset = [];
    tokens.symbols.forEach((s, i) => {
      if (MORA_END.has(s)) { morae.push([...onset, i]); onset = []; }
      else if (phones.has(s) || s === UNK) onset.push(i);
    });
    if (morae.length !== flags.length) return null;
    const stress = tokens.stress.slice();
    morae.forEach((mora, k) => { if (flags[k]) for (const i of mora) if (stress[i] === HIGH) stress[i] = FALL; });
    return result(tokens.symbols.map((s) => FOLD[s] || s), stress, tokens.unknown);
  }

  // Rule devoice-v2: chibi_tts.text.devoice.
  function devoice(symbols, stress) {
    const morae = [];
    let onset = [];
    symbols.forEach((s, i) => {
      if (s === SP || s === EOS || PUNCTUATION.includes(s)) {
        const last = morae[morae.length - 1];
        if (last && (last.after === "" || last.after === SP)) last.after = s;
        return;
      }
      if (MORA_END.has(s)) { morae.push({ onset, end: i, pitch: stress[i], after: "" }); onset = []; }
      else if (phones.has(s)) onset.push(s);
    });
    const out = symbols.slice();
    const done = morae.map(() => false);
    const candidate = (m) => (out[m.end] === "i" || out[m.end] === "u") && m.onset.length > 0
      && VOICELESS_ONSETS.has(m.onset[m.onset.length - 1]);
    const canGo = (k) => {
      const m = morae[k];
      if (FINAL.has(m.after) || k + 1 === morae.length) return m.onset[m.onset.length - 1] === "s" && out[m.end] === "u";
      const next = morae[k + 1];
      return m.pitch !== FALL && symbols[next.end] !== "cl" && next.onset.length > 0 && VOICELESS_ONSETS.has(next.onset[0]);
    };
    let k = 0;
    while (k < morae.length) {
      if (!candidate(morae[k]) || (k && done[k - 1]) || !canGo(k)) { k += 1; continue; }
      const next = k + 1 < morae.length ? morae[k + 1] : null;
      if (next && !FINAL.has(morae[k].after) && FRICATIVES.has(next.onset[0]) && candidate(next) && canGo(k + 1)) {
        done[k + 1] = true;
        k += 2;
        continue;
      }
      done[k] = true;
      k += 1;
    }
    morae.forEach((m, j) => { if (done[j]) out[m.end] = out[m.end].toUpperCase(); });
    return out;
  }

  // Layer 1 -> what a model with `pitchLevels` pitch values reads: devoiced by rule, a fall read as high by a model
  // with three (chibi_tts.text.model_input).
  function modelInput(layer, pitch, pitchLevels, unknown) {
    const stress = pitchLevels === 4 ? pitch.slice() : pitch.map((s) => (s === FALL ? HIGH : s));
    return result(devoice(layer, pitch), stress, unknown);
  }

  function layer1(marks, words) {
    const tokens = tokenize(marks);
    if (!tokens) return null;
    return markNuclei(tokens, nucleusFlags(words)) || markNuclei(tokens, fallsWithinPhrases(tokens));
  }

  function read(marks, words, pitchLevels) {
    const layer = layer1(marks, words);
    return layer && modelInput(layer.symbols, layer.stress, pitchLevels, layer.unknown);
  }
  read.layer1 = layer1;
  // Symbol names the model does not have become <unk>, as the tokenizer makes them.
  read.fromLayer1 = (layer, pitch, pitchLevels) => {
    const unknown = [];
    const named = layer.map((s) => (id.has(s) ? s : (unknown.push(s), UNK)));
    if (!named.some((s) => phones.has(s) || s === UNK)) return null;     // nothing to pronounce
    return modelInput(named, pitch, pitchLevels, unknown);
  };
  return read;
}

const ENDS = "。．！？!?…";
const OPENING = "「『（(【〈《“‘";
const CLOSING = "」』）)】〉》\"'”’";
const SPACE = /[\s﻿]+/g;

// A full-width ． between two digits (１．５) is a decimal point, not the end of a sentence.
const decimalPoint = (chars, i) => chars[i] === "．" && i > 0 && i < chars.length - 1
  && /\p{Nd}/u.test(chars[i - 1]) && /\p{Nd}/u.test(chars[i + 1]);

// Sentences end after 。！？ (or ． ! ? …) outside brackets, together with the closing
// brackets and marks right after them; line breaks end one too.
// chibi_tts.speak.sentences splits the same way; keep the two alike.
function sentences(text) {
  const parts = [];
  for (const line of text.split(/[\r\n]+/)) {
    const chars = [...line.replace(SPACE, " ").trim()];
    let current = "", depth = 0, ended = false;
    chars.forEach((char, i) => {
      if (ended && (CLOSING.includes(char) || ENDS.includes(char))) {
        parts[parts.length - 1] += char;             // 行こう！」 keeps its bracket, ！？ stays together
        return;
      }
      ended = false;
      current += char;
      if (OPENING.includes(char)) depth += 1;
      else if (CLOSING.includes(char) && depth) depth -= 1;
      else if (ENDS.includes(char) && !depth && !decimalPoint(chars, i)) { parts.push(current); current = ""; ended = true; }
    });
    if (current.trim()) parts.push(current);
  }
  const merged = [];
  for (const part of parts) {
    if (merged.length && !/[\p{L}\p{N}]/u.test(part)) merged[merged.length - 1] += part;
    else merged.push(part);
  }
  return merged.filter((part) => /[\p{L}\p{N}]/u.test(part)).map((part) => part.trim());
}

// 。 is added when the text ends without a final mark. chibi_tts.speak.finished does the same.
function finished(text) {
  const body = text.replace(/[\s﻿]+$/, "");
  if (!body) return text;
  let end = body.length;
  while (end > 0 && CLOSING.includes(body[end - 1])) end -= 1;
  const last = body.slice(end - 1, end);
  return (ENDS + "、，,").includes(last) && last ? text : body + "。";
}

// Smaller pieces: after 、 and the like, else two halves by characters. chibi_tts.speak.shorter does the same.
function shorter(text) {
  const pieces = text.split(/(?<=[、，,；;：:])/).filter((piece) => piece);
  if (pieces.length > 1) return pieces;
  const chars = [...text];
  if (chars.length < 2) return [];
  const half = Math.ceil(chars.length / 2);
  return [chars.slice(0, half).join(""), chars.slice(half).join("")];
}

export { tokenizer, reader, nucleusFlags, sentences, finished, shorter };
