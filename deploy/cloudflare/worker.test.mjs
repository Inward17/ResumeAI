// Run: node deploy/cloudflare/worker.test.mjs
import http from "node:http"; import assert from "node:assert"; import fs from "node:fs";
const src = fs.readFileSync(new URL("./worker.js", import.meta.url), "utf8");
const fresh = async (n) => (await import("data:text/javascript," + encodeURIComponent(src + `//${n}`))).default;
const seen = { a: [], b: [] }, pings = { a: 0, b: 0 };
const start = (name, port) => new Promise((ok) => { const s = http.createServer((q, r) => { let body = ""; q.on("data", (d) => body += d); q.on("end", () => {
  if (q.url === "/health") pings[name]++; else seen[name].push({ m: q.method, u: q.url, body, h: q.headers });
  if (q.url === "/busy") { r.statusCode = 503; } if (q.url === "/bad") r.statusCode = name === "a" ? 502 : 200;
  if (q.url === "/redir") { r.statusCode = 303; r.setHeader("location", "https://example.com/"); } r.end(name); }); }).listen(port, "127.0.0.1", () => ok(s)); });
const stop = (s) => new Promise((ok) => { s.closeAllConnections(); s.close(ok); });
const env = { PRIMARY: "http://127.0.0.1:8131", STANDBY: "http://127.0.0.1:8132", ORIGIN_KEY: "k" };
const req = (p, o = {}) => new Request("https://w.dev" + p, { ...o, headers: { "CF-Connecting-IP": "9.9.9.9", "X-Client-IP": "1.1.1.1", "X-Origin-Key": "guess" }, ...(o.body ? { duplex: "half" } : {}) });
let a = await start("a", 8131), b = await start("b", 8132), w = await fresh(1);
const text = async (p, o) => { const r = await w.fetch(req(p, o), env); return [r.status, await r.text()]; };
assert.deepEqual(await text("/x?q=1"), [200, "a"]);
assert.equal(seen.a[0].u, "/x?q=1"); assert.equal(seen.a[0].h["x-client-ip"], "9.9.9.9"); assert.equal(seen.a[0].h["x-origin-key"], "k");
assert.deepEqual(await text("/p", { method: "POST", body: "hello" }), [200, "a"]); assert.equal(seen.a[1].body, "hello");
assert.deepEqual(await text("/busy"), [503, "a"]);                       // the app's own 503 is passed on
assert.equal((await text("/redir"))[0], 303);                            // redirects go to the browser
assert.deepEqual(await text("/bad"), [200, "b"]);                        // a read is retried on the standby
assert.equal(seen.b.at(-1).h["x-origin-key"], undefined);                // which never sees the key
w = await fresh(2); await text("/x"); await stop(a); seen.b.length = 0;  // primary dies between health checks
assert.equal((await text("/p", { method: "POST", body: "z" }))[0], 502); assert.equal(seen.b.length, 0); // a write is not repeated
assert.deepEqual(await text("/p", { method: "POST", body: "z" }), [200, "b"]);                          // the next one goes to the standby
a = await start("a", 8131); w = await fresh(3); assert.deepEqual(await text("/x"), [200, "a"]);         // primary is used again
pings.a = pings.b = 0; await w.scheduled({}, { ...env, MODELS: "http://127.0.0.1:1" }); assert.deepEqual(pings, { a: 1, b: 1 }); // one dead host is fine
await stop(a); await stop(b); w = await fresh(4); assert.equal((await text("/x"))[0], 502);
console.log("worker: all checks pass"); process.exit(0);
