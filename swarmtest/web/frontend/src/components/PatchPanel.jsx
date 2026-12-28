import React, { useState } from "react";
import {
  AlertTriangle, Check, ChevronDown, ChevronRight, Download, FileText, Play,
} from "lucide-react";
import { downloadApi, api } from "../api";
import { Badge, Btn } from "../ui";

function DiffView({ text }) {
  const lines = String(text || "").split("\n");
  return (
    <pre className="mono max-h-[360px] overflow-auto rounded-md border border-[var(--border)] bg-[#fcfcfd] text-[11px] leading-5">
      {lines.map((line, i) => {
        const cls = line.startsWith("+++") || line.startsWith("---")
          ? "bg-gray-100 text-gray-500"
          : line.startsWith("+")
          ? "bg-emerald-50 text-emerald-800"
          : line.startsWith("-")
          ? "bg-red-50 text-red-800"
          : line.startsWith("@@")
          ? "bg-[var(--accent-soft)] text-[var(--accent)]"
          : "text-gray-600";
        return <div key={i} className={`whitespace-pre px-2 ${cls}`}>{line || " "}</div>;
      })}
    </pre>
  );
}

const ACTION_LABEL = { modified: "修改", added: "新增", deleted: "删除" };
const KIND_LABEL = { workspace: "项目工作区", firmware: "固件代码", mixed: "混合" };

/** Render captured run patches with restore status, file list, diff viewer and download. */
export default function PatchPanel({ runId, patches }) {
  const [open, setOpen] = useState({});
  const [diffs, setDiffs] = useState({});
  const [errors, setErrors] = useState({});
  const [loading, setLoading] = useState({});
  const [applying, setApplying] = useState({});
  const [applied, setApplied] = useState({});

  if (!patches || patches.length === 0) return null;

  async function toggleDiff(p) {
    const id = p.patch_id;
    if (open[id]) {
      setOpen(prev => ({ ...prev, [id]: false }));
      return;
    }
    setOpen(prev => ({ ...prev, [id]: true }));
    if (diffs[id] !== undefined || loading[id]) return;
    setLoading(prev => ({ ...prev, [id]: true }));
    setErrors(prev => ({ ...prev, [id]: "" }));
    try {
      const data = await api(`/api/agent/runs/${encodeURIComponent(runId)}/patches/${encodeURIComponent(id)}`);
      setDiffs(prev => ({ ...prev, [id]: data.patch?.diff || "" }));
    } catch (e) {
      setErrors(prev => ({ ...prev, [id]: e.message || "加载 diff 失败" }));
    } finally {
      setLoading(prev => ({ ...prev, [id]: false }));
    }
  }

  async function applyPatch(p) {
    const id = p.patch_id;
    if (applying[id]) return;
    if (!confirm(`确认将补丁 ${id} 应用到工作区？\n应用前会校验文件基线 hash，文件已被修改时会拒绝。`)) return;
    setApplying(prev => ({ ...prev, [id]: true }));
    setErrors(prev => ({ ...prev, [id]: "" }));
    try {
      const data = await api(`/api/agent/runs/${encodeURIComponent(runId)}/patches/${encodeURIComponent(id)}/apply`, {
        method: "POST",
      });
      setApplied(prev => ({ ...prev, [id]: data }));
    } catch (e) {
      setErrors(prev => ({ ...prev, [id]: e.message || "应用补丁失败" }));
    } finally {
      setApplying(prev => ({ ...prev, [id]: false }));
    }
  }

  async function downloadPatch(p) {
    try {
      await downloadApi(
        `/api/agent/runs/${encodeURIComponent(runId)}/patches/${encodeURIComponent(p.patch_id)}/download`,
        `${p.patch_id}.patch`,
      );
    } catch (e) {
      setErrors(prev => ({ ...prev, [p.patch_id]: e.message || "下载失败" }));
    }
  }

  return (
    <div className="space-y-2">
      {patches.map(p => {
        const id = p.patch_id;
        const files = p.files || [];
        const backupPath = `runs/${runId}/patches/${p.patch_file || `${id}.patch`}`;
        const isOpen = !!open[id];
        return (
          <div key={id} className={`rounded-md border px-3 py-2 ${p.restored ? "border-[var(--border)]" : "border-red-300 bg-red-50/40"}`}>
            <div className="flex flex-wrap items-center gap-2">
              <Badge tone={p.restored ? "pass" : "fail"} dot>
                {p.restored ? "已还原" : "恢复失败"}
              </Badge>
              <span className="mono text-[12px] font-semibold">{p.case_name || "run"}</span>
              <span className="text-[11px] text-gray-400">{KIND_LABEL[p.kind] || p.kind || "-"}</span>
              <span className="text-[11px] text-gray-500">{files.length} 个文件</span>
              <span className="mono text-[11px] text-emerald-600">+{p.additions ?? 0}</span>
              <span className="mono text-[11px] text-red-600">-{p.deletions ?? 0}</span>
              {p.truncated && <Badge tone="warn">diff 已截断</Badge>}
              <span className="flex-1" />
              <Btn onClick={() => toggleDiff(p)} className="px-2 py-1 text-[11px]">
                {isOpen ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
                {loading[id] ? "加载中…" : "查看 diff"}
              </Btn>
              <Btn onClick={() => downloadPatch(p)} className="px-2 py-1 text-[11px]">
                <Download size={12} /> 下载补丁
              </Btn>
              {!p.applied_at && (
                <Btn onClick={() => applyPatch(p)} disabled={!!applying[id] || !!p.truncated || files.some(f => f.binary)}
                  className="px-2 py-1 text-[11px]">
                  {applied[id] ? <Check size={12} /> : <Play size={12} />}
                  {applying[id] ? "应用中…" : "应用补丁"}
                </Btn>
              )}
            </div>

            <div className="mt-1.5 flex flex-wrap gap-x-3 gap-y-1">
              {files.map((f, i) => (
                <span key={`${f.display}-${i}`} className="inline-flex items-center gap-1 text-[11px] text-gray-600">
                  <FileText size={11} className="text-gray-400" />
                  <span className={`rounded px-1 ${f.action === "added" ? "bg-emerald-50 text-emerald-700"
                    : f.action === "deleted" ? "bg-red-50 text-red-700" : "bg-amber-50 text-amber-700"}`}>
                    {ACTION_LABEL[f.action] || f.action}
                  </span>
                  <span className="mono break-all">{f.display || f.path}</span>
                  {f.binary && <Badge tone="neutral">binary</Badge>}
                </span>
              ))}
            </div>

            <div className="mt-1 text-[11px] text-gray-400">
              备份文件：<span className="mono">{backupPath}</span>
            </div>

            {(p.applied_at || applied[id]) && (
              <div className="mt-1 text-[11px] text-emerald-700">
                {applied[id]
                  ? `已应用到工作区：${applied[id].files} 个文件（${(applied[id].applied || []).join(", ")}）`
                  : `已人工应用到工作区（${p.applied_at}）`}
              </div>
            )}

            {!p.restored && (
              <div className="mt-2 flex items-start gap-1.5 rounded border border-red-200 bg-red-50 px-2 py-1.5 text-[11px] text-red-700">
                <AlertTriangle size={12} className="mt-0.5 flex-none" />
                <span className="break-all">
                  现场恢复失败：{p.restore_error || "存在未恢复的修改"}；原修改已备份到 <span className="mono">{backupPath}</span>
                </span>
              </div>
            )}

            {errors[id] && (
              <div className="mt-2 text-[11px] text-red-600">补丁读取/下载失败：{errors[id]}</div>
            )}

            {isOpen && (
              <div className="mt-2">
                {loading[id] ? (
                  <div className="text-[11px] text-gray-400">正在读取补丁文件…</div>
                ) : diffs[id] !== undefined ? (
                  <DiffView text={diffs[id]} />
                ) : (
                  <div className="text-[11px] text-red-500">无法读取补丁内容</div>
                )}
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}
