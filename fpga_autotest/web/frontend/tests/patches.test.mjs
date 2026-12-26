import { test } from "node:test";
import assert from "node:assert/strict";
import { build } from "esbuild";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createRequire } from "node:module";

const bundle = await build({ entryPoints: ["src/components/DiagnosticPatches.jsx"],
  bundle: true, format: "cjs", platform: "node", external: ["react"], write: false });
const mod = { exports: {} };
new Function("module", "require", bundle.outputFiles[0].text)(mod, createRequire(import.meta.url));
const { default: Patches, Preview, Recovery, copyFull } = mod.exports;
const render = (component, props) => renderToStaticMarkup(React.createElement(component, props));

test("T16 多轮结果与恢复异常独立，转义 HTML", () => {
  const diagnostics = { phase: "quarantined", resources: { simulator: "quarantined" },
    count: 0, attempts: [], error: "SIMULATOR_QUARANTINED" };
  assert.match(render(Recovery, { data: diagnostics }), /恢复失败，已隔离/);
  diagnostics.attempts = ["failed", "passed"].map((verdict, i) => ({
    case_id: "case", verdict, attempt_id: i, purpose: "改动", archive: "ready",
    patches: [{ patch_id: "test" + i, files: ["demo.py"] }]
  }));
  const html = render(Patches, { run: { run_id: "good", diagnostics }, name: "case" });
  for (const part of ["尝试 1", "尝试 2", "复测失败", "复测通过，待审核", "test1/download"]) {
    assert.ok(html.includes(part));
  }
  const preview = render(Preview, { detail: { preview: "+<script>alert(1)</script>", truncated: true } });
  assert.ok(preview.includes("&lt;script&gt;") && !preview.includes("<script>") && preview.includes("部分差异"));
});

test("T16 复制请求完整下载，拒绝时不覆盖剪贴板", async () => {
  let copied;
  Object.defineProperty(globalThis, "navigator", { value: { clipboard: { writeText: t => { copied = t; } } } });
  globalThis.fetch = async url => ({ ok: url === "/good/download", text: async () => "完整内容\n" });
  await copyFull("/good");
  assert.equal(copied, "完整内容\n");
  await assert.rejects(copyFull("/bad"));
  assert.equal(copied, "完整内容\n");
});
