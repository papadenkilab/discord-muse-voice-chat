// chibi-yomi from the npm package: its build for this browser, a model file, and a Reader of it.
import { fetchText, modelFile, repositoryFile } from "./fetch.mjs";
import { initialised, place, relaxed } from "./load.mjs";

/** chibi-yomi's wasm-bindgen module, built with relaxed SIMD where the browser has it and with SIMD elsewhere. */
export const runtime = async () => relaxed
  ? initialised(await import("../dist/yomi/web/relaxed/chibi_yomi.js"), new URL("../dist/yomi/web/relaxed/chibi_yomi_bg.wasm", import.meta.url))
  : initialised(await import("../dist/yomi/web/simd/chibi_yomi.js"), new URL("../dist/yomi/web/simd/chibi_yomi_bg.wasm", import.meta.url));

/**
 * The English word dictionary for `model`: a Hub repository's own words.tsv where it has one, and the catalog's
 * otherwise, from `base` or `hub` as the model file is.
 */
async function wordsFor(model, { base, hub, revision, cache }) {
  if (typeof model === "string" && model.includes("/")) {
    const own = await repositoryFile(model.split(":")[0], "words.tsv", { hub, revision, cache });
    if (own) return new TextDecoder().decode(own);
  }
  return fetchText("chibi-yomi:words", { base, hub, cache });
}

/**
 * A Reader of `model` with the English word dictionary: "chibi-yomi" or "chibi-yomi:int8", a repository on the Hub laid
 * out as chibi-yomi's, or the file's bytes. `words` is the dictionary's text instead, or false for none; the other
 * options say where the files come from (`url` the model file only).
 */
export async function load(model = "chibi-yomi", { words, ...options } = {}) {
  const yomi = await runtime();
  const [bytes, dictionary] = await Promise.all([
    modelFile("chibi-yomi", model, options),
    words === undefined ? wordsFor(model, options) : words,
  ]);
  place(yomi, bytes);
  const reader = yomi.Reader.from_reserved();
  if (dictionary) reader.set_dictionary(dictionary);
  return reader;
}
