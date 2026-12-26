import React, { useState } from "react";
import { Badge, Btn } from "../ui";

const names = { source: "源码", git: "版本管理", process: "执行进程", build: "构建目录",
  simulator: "模拟器", hardware: "真机" };
const labels = { verified: "已核验", pending: "待处理", review: "需人工检查", failed: "失败",
  quarantined: "恢复失败，已隔离", not_applicable: "未涉及", not_run: "未复测",
  passed: "复测通过，待审核", error: "执行异常", timeout: "超时", cancelled: "已取消",
  corrupt: "归档损坏", ready: "可下载", review_required: "待人工复核" };

export function Recovery({ data }) {
  if (!data?.phase && !data?.error) return null;
  return <section className="my-3 space-y-2 text-xs">
    <div className="flex flex-wrap items-center gap-2">
      <strong>诊断补丁 · {data.count} 份</strong>
      {Object.entries(data.resources).map(([key, state]) =>
        <Badge key={key} tone={state === "verified" ? "pass" :
          ["review", "failed", "quarantined"].includes(state) ? "fail" : "neutral"}>
          {names[key]} · {labels[state] || state}
        </Badge>)}
    </div>
    {data.error && <div role="alert" className="rounded-md bg-red-50 p-2 font-medium text-red-800">
      任务异常 · {data.error}。请核对上方各项恢复状态。
    </div>}
  </section>;
}

export function Preview({ detail }) {
  return <>
    {detail.truncated && <p className="text-amber-800">仅展示部分差异，复制和下载使用完整补丁。</p>}
    <pre className="mono max-h-64 overflow-auto rounded border bg-slate-50 p-2 text-xs">
      {detail.preview.split("\n").map((line, index) =>
        <span className={"block min-h-4 " + (line.startsWith("+") ? "bg-emerald-100 text-emerald-900"
          : line.startsWith("-") ? "bg-red-100 text-red-900" : "")} key={index}>{line}</span>)}
    </pre>
  </>;
}

export async function copyFull(url) {
  const response = await fetch(url + "/download", { cache: "no-store" });
  if (!response.ok) throw new Error("补丁不可用");
  await navigator.clipboard.writeText(await response.text());
}

function Patch({ runId, patch }) {
  const [preview, show] = useState(null);
  const [notice, notify] = useState("");
  const url = `/api/agent/runs/${encodeURIComponent(runId)}/patches/${patch.patch_id}`;
  async function toggle() {
    if (preview) return show(null);
    try {
      const res = await fetch(url);
      if (!res.ok) throw new Error();
      show(await res.json());
    } catch { notify("预览失败，请检查授权和归档状态"); }
  }
  async function copy() {
    try { await copyFull(url); notify("已复制完整补丁"); }
    catch { notify("复制失败，请直接下载补丁"); }
  }
  return <div className="space-y-2 border-t pt-2">
    <div className="flex flex-wrap items-center gap-2">
      <strong>{patch.target === "case" ? "用例" : "固件"}</strong>
      <span className="mono break-all">{patch.files.join("、")}</span>
      <span className="text-emerald-700">+{patch.added}</span>
      <span className="text-red-700">−{patch.removed}</span>
      <Btn onClick={toggle}>{preview ? "收起" : "查看差异"}</Btn>
      <Btn onClick={copy}>复制完整 Diff</Btn>
      <a className="text-[var(--accent)] underline" href={url + "/download"} download>下载 .patch</a>
    </div>
    <div className="mono break-all text-gray-500">SHA-256 {patch.sha256}</div>
    <div role="status">{notice}</div>
    {preview && <Preview detail={preview} />}
  </div>;
}

export default function DiagnosticPatches({ run, name }) {
  const data = run.diagnostics;
  if (!data?.phase) return null;
  return <section className="mt-4 border-t pt-2 text-xs">
    <Recovery data={data} />
    {data.attempts.filter(a => a.case_id === name).map((a, i) =>
      <article key={a.attempt_id} className="mb-3 space-y-2 rounded-md border p-3">
        <div className="flex flex-wrap items-center gap-2">
          <strong>尝试 {i + 1}　{a.purpose}</strong>
          <Badge tone={a.verdict}>{a.verdict === "failed" ? "复测失败" : labels[a.verdict] || a.verdict}</Badge>
          <Badge tone={a.archive === "ready" ? "neutral" : "warn"}>{labels[a.archive] || a.archive}</Badge>
        </div>
        <div className="mono break-all text-gray-500">基线 {a.baseline_id}</div>
        {a.evidence?.image && <details>
          <summary className="cursor-pointer">复测证据</summary>
          <pre className="whitespace-pre-wrap break-all">{JSON.stringify(a.evidence, null, 2)}</pre>
        </details>}
        {a.archive === "ready" && a.patches.map(p =>
          <Patch key={p.patch_id} patch={p} runId={run.run_id} />)}
      </article>)}
  </section>;
}
