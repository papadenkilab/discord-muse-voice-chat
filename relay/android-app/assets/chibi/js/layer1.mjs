// A reading written in kana -> layer 1 of chibi-tts's layout ja-l1-1, what a Speaker's reader gives for a sentence.
// A port of crates/yomi/src/layer1.rs, which makes chibi-yomi's readings into the same; keep the two alike
// (test/layer1.test.mjs compares them on what the runtime gave).

const SMALL = "ァィゥェォャュョヮ";

const ONE = {
  ア: "a", イ: "i", ウ: "u", エ: "e", オ: "o",
  カ: "k a", キ: "k i", ク: "k u", ケ: "k e", コ: "k o",
  ガ: "g a", ギ: "g i", グ: "g u", ゲ: "g e", ゴ: "g o",
  サ: "s a", シ: "sh i", ス: "s u", セ: "s e", ソ: "s o",
  ザ: "z a", ジ: "j i", ズ: "z u", ゼ: "z e", ゾ: "z o",
  タ: "t a", チ: "ch i", ツ: "ts u", テ: "t e", ト: "t o",
  ダ: "d a", ヂ: "j i", ヅ: "z u", デ: "d e", ド: "d o",
  ナ: "n a", ニ: "n i", ヌ: "n u", ネ: "n e", ノ: "n o",
  ハ: "h a", ヒ: "h i", フ: "f u", ヘ: "h e", ホ: "h o",
  バ: "b a", ビ: "b i", ブ: "b u", ベ: "b e", ボ: "b o",
  パ: "p a", ピ: "p i", プ: "p u", ペ: "p e", ポ: "p o",
  マ: "m a", ミ: "m i", ム: "m u", メ: "m e", モ: "m o",
  ヤ: "y a", ユ: "y u", ヨ: "y o",
  ラ: "r a", リ: "r i", ル: "r u", レ: "r e", ロ: "r o",
  ワ: "w a", ヰ: "i", ヱ: "e", ヲ: "o", ン: "N", ッ: "cl", ヴ: "v u",
  ヷ: "v a", ヸ: "v i", ヹ: "v e", ヺ: "v o",
  ァ: "a", ィ: "i", ゥ: "u", ェ: "e", ォ: "o", ャ: "y a", ュ: "y u", ョ: "y o", ヮ: "w a",
};

const PALATAL = { キ: "ky", ギ: "gy", シ: "sh", ジ: "j", チ: "ch", ニ: "ny", ヒ: "hy", ビ: "by", ピ: "py", ミ: "my", リ: "ry", ヂ: "j" };
const PALATAL_VOWEL = { ャ: "a", ュ: "u", ョ: "o", ェ: "e" };
const TWO = {
  ファ: "f a", フィ: "f i", フェ: "f e", フォ: "f o", フュ: "fy u", フャ: "fy a", フョ: "fy o",
  ティ: "t i", ディ: "d i", トゥ: "t u", ドゥ: "d u", テュ: "ty u", デュ: "dy u",
  テャ: "ty a", テョ: "ty o", デャ: "dy a", デョ: "dy o",
  ウィ: "w i", ウェ: "w e", ウォ: "w o",
  ヴァ: "v a", ヴィ: "v i", ヴェ: "v e", ヴォ: "v o",
  ツァ: "ts a", ツィ: "ts i", ツェ: "ts e", ツォ: "ts o",
  スィ: "s i", ズィ: "z i", イェ: "y e",
  クァ: "kw a", クィ: "kw i", クェ: "kw e", クォ: "kw o", クヮ: "kw a",
  グァ: "gw a", グィ: "gw i", グェ: "gw e", グォ: "gw o", グヮ: "gw a",
};

function two(head, small) {
  if (head in PALATAL) return small in PALATAL_VOWEL ? `${PALATAL[head]} ${PALATAL_VOWEL[small]}` : null;
  return TWO[head + small] ?? null;
}

const isVowel = (p) => p === "a" || p === "i" || p === "u" || p === "e" || p === "o";
const vowel = (mora) => mora.findLast(isVowel);

/** The phones of each mora of `kana` (katakana); an Error for a character that is not kana. */
export function morasOf(kana) {
  const chars = [...kana];
  const out = [];
  let i = 0;
  while (i < chars.length) {
    if (i + 1 < chars.length && SMALL.includes(chars[i + 1])) {
      const phones = two(chars[i], chars[i + 1]);
      if (phones) {
        out.push(phones.split(" "));
        i += 2;
        continue;
      }
    }
    const c = chars[i];
    if (c === "ー") {
      const before = out[out.length - 1];
      if (before && before.length === 1 && before[0] === "N") {
        out.push(["N"]);
      } else {
        const last = out.flat().findLast(isVowel);
        if (!last) throw new Error("ー with no vowel before it");
        out.push([last]);
      }
    } else if (Object.hasOwn(ONE, c)) {
      out.push(ONE[c].split(" "));
    } else {
      throw new Error(`not a kana: ${c}`);
    }
    i += 1;
  }
  return out;
}

// Hiragana to katakana: the tables are katakana, as chibi-yomi writes its readings.
const katakana = (text) => text.replace(/[\u3041-\u3096]/g, (c) => String.fromCharCode(c.charCodeAt(0) + 0x60));

/**
 * Layer 1, {symbols, pitch}, of a sentence's `reading`: kana with ' after the mora where the pitch falls in its accent
 * phrase (none for a flat phrase, at the phrase's end for a fall after it), / between accent phrases and _ at a pause,
 * such as ハ'シオ/モッテ_ハシ'オ/ワタル. `sentence` is the text, for its final mark; `long` says of each mora whether
 * it is long, which makes ウ after an o-row mora and イ after an e-row mora the vowel before them, as ー does.
 */
export function layer1(reading, { sentence = "", long = [] } = {}) {
  const phrases = [];
  let current = "";
  for (const c of katakana(reading)) {
    if (c === "/" || c === "_") {
      phrases.push([current, c]);
      current = "";
    } else if (c !== "？") {
      current += c;
    }
  }
  phrases.push([current, " "]);
  const moras = [], high = [], breaks = [], fallsAtEnd = [];
  for (const [phrase, separator] of phrases) {
    const plain = phrase.replaceAll("'", "");
    if (!plain) continue;
    const morae = morasOf(plain);
    const n = morae.length;
    const at = phrase.indexOf("'");
    let nucleus = at > 0 ? morasOf(phrase.slice(0, at)).length : n;
    if (nucleus >= n) nucleus = 0;
    for (let j = 0; j < n; j++) {
      high.push(nucleus === 1 ? j === 0 : j > 0 && (nucleus === 0 || j < nucleus));
      breaks.push(null);
      fallsAtEnd.push(false);
    }
    moras.push(...morae);
    if (phrase.endsWith("'")) fallsAtEnd[fallsAtEnd.length - 1] = true;
    if (separator !== " ") breaks[breaks.length - 1] = separator;
  }
  if (!moras.length) throw new Error("nothing to read");
  breaks[breaks.length - 1] = null;
  const spoken = [];
  moras.forEach((mora, j) => {
    const before = spoken.length ? vowel(spoken[spoken.length - 1]) : undefined;
    const candidate = mora.length === 1 && ((before === "o" && mora[0] === "u") || (before === "e" && mora[0] === "i"));
    spoken.push(candidate && long.length === moras.length && long[j] ? [before] : mora);
  });
  const symbols = ["<bos>"], pitch = [0];
  spoken.forEach((mora, j) => {
    const lastOfPhrase = breaks[j] !== null || j + 1 === spoken.length;
    let value = !high[j] ? 1 : !lastOfPhrase && !high[j + 1] ? 3 : 2;
    if (fallsAtEnd[j]) value = 3;
    for (const p of mora) {
      symbols.push(p);
      pitch.push(value);
    }
    if (breaks[j] !== null) {
      symbols.push(breaks[j] === "/" ? "<sp>" : "_");
      pitch.push(0);
    }
  });
  // The mark after the sentence's last word: ? for ？, ! for ！, _ for any other mark.
  const chars = [...sentence.normalize("NFKC").trim()];
  let start = chars.length;
  while (start > 0 && !/[\p{Alphabetic}\p{N}_]/u.test(chars[start - 1])) start -= 1;
  const trailing = chars.slice(start).join("");
  const end = trailing.includes("?") ? "?" : trailing.includes("!") ? "!" : trailing.trim() ? "_" : "";
  if (end) {
    symbols.push(end);
    pitch.push(0);
  }
  symbols.push("<eos>");
  pitch.push(0);
  return { symbols, pitch };
}
