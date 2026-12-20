// The model files the loaders read. A model is given in one of three ways:
//
//   "chibi-tts", "chibi-tts:int8"   a file of the catalog, from simulacra-inc on Hugging Face at the revision this
//                                   release was checked with, its size and SHA-256 checked against the catalog;
//   "you/your-chibi-tts[:int8]"     a repository on the Hub laid out as the catalog's (chibi-runtime/chibi-tts-int4.gguf),
//                                   at `revision`, checked against the size and hash the Hub's API gives;
//   a Uint8Array or ArrayBuffer     the file itself, read as it is.
//
// Fetched files are kept in the browser's Cache Storage by their hash, so a second visit downloads nothing.
import catalog from "./catalog.mjs";
import { fetchBytes, responseBytes } from "./load.mjs";

export { catalog };

const CACHE = "chibi-runtime";
const HUB = "https://huggingface.co";

const trimmed = (url) => String(url).replace(/\/+$/, "");

/** The catalog's model and file for a name: "chibi-asr", "chibi-asr:int4", or "chibi-yomi:words". */
export function resolve(name) {
  const [model, type] = name.split(":");
  const entry = catalog.models.find((m) => m.name === model);
  if (!entry) throw new Error(`${model} is not in chibi-runtime's catalog, which has ${catalog.models.map((m) => m.name).join(", ")}`);
  const file = entry.files.find((f) => f.type === (type ?? entry.type));
  if (!file) throw new Error(`${model} has no file of type ${type}; it has ${entry.files.map((f) => f.type).join(", ")}`);
  return { entry, file };
}

/**
 * Where a catalog name's file is fetched from: `url`; else <base>/<model>/<file>, a folder laid out as the Hugging Face
 * repositories are; else the Hub at the catalog's revision, or null while the model is not uploaded.
 */
export function urlOf(name, { url, base, hub = HUB } = {}) {
  const { entry, file } = resolve(name);
  if (url) return String(url);
  if (base) return `${trimmed(base)}/${entry.name}/${file.file}`;
  return entry.revision ? `${trimmed(hub)}/${entry.repository}/resolve/${entry.revision}/${file.file}` : null;
}

async function digest(algorithm, bytes) {
  if (!globalThis.crypto?.subtle) {
    throw new Error("checking a model file needs crypto.subtle, which a page has only in a secure context (https or localhost)");
  }
  return Array.from(new Uint8Array(await crypto.subtle.digest(algorithm, bytes)), (b) => b.toString(16).padStart(2, "0")).join("");
}

/** Git's id of a file: the SHA-1 of "blob <size>\0" and the bytes, which the Hub gives for a file not kept in LFS. */
function blobId(bytes) {
  const header = new TextEncoder().encode(`blob ${bytes.length}\0`);
  const all = new Uint8Array(header.length + bytes.length);
  all.set(header);
  all.set(bytes, header.length);
  return digest("SHA-1", all);
}

async function verify(bytes, want, where, file) {
  if (bytes.length !== want.size) throw new Error(`${where} has ${bytes.length} bytes, not the ${want.size} of ${file}`);
  const [kind, wanted, got] = want.sha256 ? ["SHA-256", want.sha256, await digest("SHA-256", bytes)]
                                          : ["git blob id", want.blob, await blobId(bytes)];
  if (got !== wanted) throw new Error(`${where} has ${kind} ${got}, not the ${wanted} of ${file}`);
}

/**
 * The bytes at `where`, checked against `want`, {size, sha256} or {size, blob} (git's id), and kept in Cache Storage by
 * that hash. `cache: false` neither reads nor keeps it there; Cache Storage exists only in a browser's secure context.
 */
async function checked(where, want, file, { progress, cache = true }) {
  const store = cache && globalThis.caches && globalThis.isSecureContext ? await caches.open(CACHE) : null;
  // Cache Storage keys are http(s) requests; this one is never fetched, and names the content.
  const key = `https://chibi-runtime.invalid/${want.sha256 ?? `git-${want.blob}`}/${file.split("/").pop()}`;
  const kept = await store?.match(key);
  if (kept) {
    try {
      const bytes = await responseBytes(kept, key, undefined, want.size);
      await verify(bytes, want, key, file);
      return bytes;
    } catch {
      await store.delete(key);
    }
  }
  const bytes = await fetchBytes(where, progress, want.size);
  await verify(bytes, want, where, file);
  await store?.put(key, new Response(bytes));
  return bytes;
}

/**
 * The bytes of a catalog name's file, checked against the catalog wherever they come from: `url`, `base` or `hub` (see
 * urlOf). `progress` gets the fraction received.
 */
export async function fetchModel(name, { url, base, hub, revision, progress, cache } = {}) {
  if (revision !== undefined) throw new Error(`the catalog pins ${name}; revision is for a repository on the Hub`);
  const { entry, file } = resolve(name);
  const where = urlOf(name, { url, base, hub });
  if (!where) throw new Error(`${entry.name} is not uploaded yet: give { url } or { base } to fetch ${file.file} from elsewhere`);
  return checked(where, file, file.file, { progress, cache });
}

/** The text of a catalog name's file, such as "chibi-yomi:words". */
export async function fetchText(name, options) {
  return new TextDecoder().decode(await fetchModel(name, options));
}

const listings = new Map();

/** A repository on the Hub at `revision`, by its API: the commit, and each file's size and hash. */
function listing(repository, revision, hub) {
  const key = `${hub} ${repository} ${revision}`;
  if (!listings.has(key)) {
    listings.set(key, (async () => {
      const response = await fetch(`${hub}/api/models/${repository}/revision/${encodeURIComponent(revision)}?blobs=true`);
      if (!response.ok) throw new Error(`${repository} at ${revision} on ${hub}: ${response.status} ${response.statusText}`);
      const api = await response.json();
      const files = new Map(api.siblings.map((s) => [s.rfilename, s.lfs ? { size: s.lfs.size, sha256: s.lfs.sha256 }
                                                                         : { size: s.size, blob: s.blobId }]));
      return { commit: api.sha, files };
    })().catch((error) => {
      listings.delete(key);
      throw error;
    }));
  }
  return listings.get(key);
}

/** The bytes of `file` in a repository on the Hub at `revision` (main by default), or null if it has no such file. */
export async function repositoryFile(repository, file, { url, base, hub = HUB, revision = "main", progress, cache } = {}) {
  if (url !== undefined || base !== undefined) throw new Error(`url and base are for the catalog's names, not ${repository}`);
  const { commit, files } = await listing(repository, revision, trimmed(hub));
  const want = files.get(file);
  return want ? checked(`${trimmed(hub)}/${repository}/resolve/${commit}/${file}`, want, file, { progress, cache }) : null;
}

/**
 * The model file a loader of the catalog model `family` ("chibi-tts") is given: a name of the catalog, a repository on
 * the Hub laid out as the catalog's, or the file itself.
 */
export async function modelFile(family, model, options = {}) {
  if (model instanceof Uint8Array) return model;
  if (model instanceof ArrayBuffer) return new Uint8Array(model);
  if (typeof model !== "string") throw new TypeError(`a ${family} model is a name, a repository on the Hub, or the file's bytes`);
  const [id, type] = model.split(":");
  if (!id.includes("/")) {
    if (id !== family) throw new Error(`${id} is not ${family}; give "${family}", a repository such as "you/your-${family}", or the file's bytes`);
    return fetchModel(model, options);
  }
  const file = `chibi-runtime/${family}-${type ?? resolve(family).entry.type}.gguf`;
  const bytes = await repositoryFile(id, file, options);
  if (bytes) return bytes;
  const { commit, files } = await listing(id, options.revision ?? "main", trimmed(options.hub ?? HUB));
  const has = [...files.keys()].filter((f) => f.startsWith("chibi-runtime/"));
  throw new Error(`${id} has no ${file} at ${commit}; ${has.length ? `it has ${has.join(", ")}` : "it has no chibi-runtime/ folder"}`);
}
