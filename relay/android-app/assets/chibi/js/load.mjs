// What every page, worker and model module does to start a runtime: choose the build, fetch a model file, and write it
// into the wasm.

// A function with one relaxed SIMD instruction (i8x16.relaxed_swizzle) validates only where the browser has relaxed SIMD.
export const relaxed = (() => {
  try {
    return WebAssembly.validate(new Uint8Array([0, 97, 115, 109, 1, 0, 0, 0, 1, 5, 1, 96, 0, 1, 123, 3, 2, 1, 0, 10, 15, 1, 13, 0,
      65, 1, 253, 15, 65, 2, 253, 15, 253, 128, 2, 11]));
  } catch {
    return false;
  }
})();

export const build = relaxed ? "relaxed" : "simd";

/** The wasm-bindgen module of a crate's web build, initialised. `root` is where dist/ is served. */
export async function runtime(crate, root = "/dist") {
  const lib = `chibi_${crate}`;
  const module = await import(`${root}/${crate}/web/${build}/${lib}.js`);
  await module.default({ module_or_path: `${root}/${crate}/web/${build}/${lib}_bg.wasm` });
  return module;
}

/** A wasm-bindgen module of a web build, initialised with its .wasm file: fetched in a browser, read in Node. */
export async function initialised(module, wasm) {
  await module.default({ module_or_path: wasm.protocol === "file:" ? await readFile(wasm) : wasm });
  return module;
}

// Node's fetch takes no file: URL. The module's name is a variable so that a bundler for the browser leaves it alone.
async function readFile(url) {
  const name = "node:fs/promises";
  const fs = await import(/* webpackIgnore: true */ /* @vite-ignore */ name);
  return new Uint8Array(await fs.readFile(url));
}

/** The bytes at `url`, telling `progress` the fraction received where the length is known. */
export async function fetchBytes(url, progress, limit = Infinity) {
  if (String(url).startsWith("file:")) return readFile(new URL(url));
  return responseBytes(await fetch(url), url, progress, limit);
}

export async function responseBytes(response, url, progress, limit) {
  if (!response.ok || !response.body) throw new Error(`${url}: ${response.status} ${response.statusText}`);
  const total = Number(response.headers.get("Content-Length")) || 0;
  const reader = response.body.getReader();
  const chunks = [];
  let received = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    received += value.length;
    if (received > limit) {
      await reader.cancel();
      throw new Error(`${url} exceeds the expected ${limit} bytes`);
    }
    chunks.push(value);
    if (total && progress) progress(received / total);
  }
  const bytes = new Uint8Array(received);
  let at = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, at);
    at += chunk.length;
  }
  return bytes;
}

/** Writes a model file where the runtime's `reserve` points, for its `from_reserved` to read. */
export function place(module, bytes) {
  const pointer = module.reserve(bytes.length);
  new Uint8Array(module.wasm_memory().buffer, pointer, bytes.length).set(bytes);
}

export const memoryMB = (module) => module.wasm_memory().buffer.byteLength / 1e6;
