import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import ts from "typescript";

const source = await readFile(new URL("../src/lib/request-origin.ts", import.meta.url), "utf8");
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
}).outputText;
const moduleUrl = `data:text/javascript;base64,${Buffer.from(compiled).toString("base64")}`;
const { hasSameRequestOrigin } = await import(moduleUrl);

function request({ origin = "https://app.example", host = "app.example", protocol = "https", url = "http://internal:3000/path" } = {}) {
  const headers = new Headers();
  if (origin !== null) headers.set("origin", origin);
  if (host !== null) headers.set("host", host);
  if (protocol !== null) headers.set("x-forwarded-proto", protocol);
  return new Request(url, { headers });
}

test("accepts matching external HTTPS origin behind an internal proxy", () => {
  assert.equal(hasSameRequestOrigin(request()), true);
});

test("accepts matching host case-insensitively", () => {
  assert.equal(hasSameRequestOrigin(request({ origin: "https://APP.EXAMPLE", host: "app.example" })), true);
});

test("rejects absent origin or host", () => {
  assert.equal(hasSameRequestOrigin(request({ origin: null })), false);
  assert.equal(hasSameRequestOrigin(request({ host: null })), false);
});

test("rejects a different host or protocol", () => {
  assert.equal(hasSameRequestOrigin(request({ origin: "https://attacker.example" })), false);
  assert.equal(hasSameRequestOrigin(request({ origin: "http://app.example" })), false);
});

test("rejects origins containing credentials, path, query, or fragment", () => {
  for (const origin of [
    "https://user:pass@app.example",
    "https://app.example/path",
    "https://app.example/?x=1",
    "https://app.example/#fragment",
  ]) assert.equal(hasSameRequestOrigin(request({ origin })), false, origin);
});

test("rejects ambiguous, empty, or unsupported forwarded protocols", () => {
  for (const protocol of ["http,https", "", " ", "ftp", "https://"]) {
    assert.equal(hasSameRequestOrigin(request({ protocol })), false, protocol);
  }
});

test("uses request URL protocol when forwarded protocol is absent", () => {
  assert.equal(hasSameRequestOrigin(request({ protocol: null, url: "https://app.example/path" })), true);
  assert.equal(hasSameRequestOrigin(request({ protocol: null, url: "http://app.example/path" })), false);
});
