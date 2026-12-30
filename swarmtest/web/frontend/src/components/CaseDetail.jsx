import React, { useState } from "react";
import { Download, AlertTriangle, Lightbulb, Terminal, BookOpen } from "lucide-react";
import { Badge, Btn, Panel } from "../ui";
import PatchPanel from "./PatchPanel";

function Tabs({ tab, setTab, counts }) {
  const items = [
    ["all", "全部"],
    ["checks", `验证检查点 (${counts.checks})`],
    ["logs", `执行日志 (${counts.logs})`],
    ["diag", "问题定位"],
  ];
  return (
    <div className="mb-3 flex gap-1 border-b border-[var(--border)]">
      {items.map(([id, label]) => (
        <button key={id} onClick={() => setTab(id)}
          className={tab === id
            ? "border-b-2 border-[var(--accent)] px-3 py-1.5 text-[12px] font-semibold text-[var(--accent)]"
            : "px-3 py-1.5 text-[12px] text-gray-500 hover:text-gray-800"}>
          {label}
        </button>
      ))}
    </div>
  );
}

export default function CaseDetail({ run, caseData, patches = [] }) {
  const [tab, setTab] = useState("all");
  if (!caseData) return null;
  const ck = caseData.checks || {};
  const checks = ck.checks || [];
  const diag = caseData.diagnosis;
  const logs = Array.isArray(caseData.logs) ? caseData.logs : [];
  const casePatches = (patches || []).filter(p => p.case_name === caseData.case_name);

  return (
    <Panel className="p-4">
      <div className="flex items-center gap-2">
        <strong className="mono text-[13px]">{caseData.case_name}</strong>
        <Badge tone={caseData.status} dot>{caseData.status}</Badge>
        <span className="mono text-[12px] text-gray-400">{Number(caseData.duration_s || 0).toFixed(2)}s</span>
        <span className="flex-1" />
        <a className="mono flex items-center gap-1 text-[12px] text-gray-500 hover:text-[var(--accent)]"
           href={`/api/agent/runs/${encodeURIComponent(run.run_id)}/cases/${encodeURIComponent(caseData.case_name)}/logs`}
           target="_blank" rel="noreferrer">
          <Download size={12} /> 下载日志
        </a>
      </div>

      {caseData.error && (
        <div className="mt-3 flex items-start gap-2 rounded-md border border-red-200 bg-red-50 px-3 py-2 text-[12px] text-red-700">
          <AlertTriangle size={14} className="mt-0.5 flex-none" />
          <span className="mono break-all">{caseData.error}</span>
        </div>
      )}

      <div className="mt-3">
        <Tabs tab={tab} setTab={setTab} counts={{ checks: checks.length, logs: logs.length }} />
      </div>

      {(tab === "all" || tab === "logs") && (
        <div className="mb-4">
          <h4 className="mb-1.5 mb-2 flex items-center gap-1.5 text-[12px] font-semibold text-gray-500">
            <Terminal size={13} /> 执行日志
          </h4>
          {logs.length ? (
            <div className="max-h-[360px] overflow-y-auto rounded-md border border-[var(--border)] bg-[#fcfcfd] p-2.5">
              {logs.map((ev, i) => {
                const lvl = String(ev.level || "info").toLowerCase();
                const color = lvl === "error" ? "text-red-600" : lvl === "warn" ? "text-amber-600"
                  : String(ev.kind || "") === "step" ? "text-[var(--accent)]" : "text-gray-700";
                return (
                  <div key={i} className="mono flex gap-2 whitespace-pre-wrap break-words text-[12px] leading-5">
                    <span className="flex-none text-gray-400">{String(ev.ts || "").slice(11, 23)}</span>
                    <span className={color}>{ev.message ?? ""}</span>
                  </div>
                );
              })}
            </div>
          ) : <div className="text-[13px] text-gray-400">暂无日志（历史运行或未捕获日志）</div>}
        </div>
      )}

      {(tab === "all" || tab === "checks") && checks.length > 0 && (
        <div className="mb-4">
          <h4 className="mb-2 text-[12px] font-semibold text-gray-500">验证检查点</h4>
          <div className="overflow-x-auto rounded-md border border-[var(--border)]">
            <table className="w-full border-collapse text-[12px]">
              <thead>
                <tr className="bg-gray-50 text-left text-gray-500">
                  {["步骤", "检查点", "预期", "实际", "结果", "说明"].map(h => (
                    <th key={h} className="border-b border-[var(--border)] px-2.5 py-1.5 font-medium">{h}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {checks.map((chk, i) => (
                  <tr key={i} className="border-b border-[var(--border)] last:border-0 align-top">
                    <td className="mono px-2.5 py-1.5">{chk.step || ""}</td>
                    <td className="px-2.5 py-1.5">{chk.name || ""}</td>
                    <td className="mono px-2.5 py-1.5 break-all">{typeof chk.expected === "object" ? JSON.stringify(chk.expected) : (chk.expected ?? "")}</td>
                    <td className="mono px-2.5 py-1.5 break-all">{typeof chk.actual === "object" ? JSON.stringify(chk.actual) : (chk.actual ?? "")}</td>
                    <td className={`px-2.5 py-1.5 font-semibold ${chk.passed ? "text-emerald-600" : "text-red-600"}`}>
                      {chk.passed ? "PASS" : "FAIL"}
                    </td>
                    <td className="px-2.5 py-1.5 text-gray-500">{chk.detail || ""}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {diag && (tab === "all" || tab === "diag") && (
        <div>
          <h4 className="mb-2 text-[12px] font-semibold text-gray-500">问题定位</h4>
          <div className="grid grid-cols-[88px_1fr] gap-x-3 gap-y-1.5 text-[13px]">
            <div className="text-gray-400">根因</div>
            <div className="font-medium">{diag.root_cause || "-"}</div>
            <div className="text-gray-400">摘要</div>
            <div className="text-gray-600">{diag.summary || "-"}</div>
            <div className="text-gray-400">定位方式</div>
            <div className="text-gray-600">
              {diag.llm_used
                ? "LLM Agent" + (diag.llm_error ? `（回退规则：${diag.llm_error}）` : "")
                : "规则 + 探针（未配置/未启用 LLM）"}
            </div>
          </div>

          {(diag.hypotheses || []).length > 0 && (
            <div className="mt-4">
              <h4 className="mb-2 flex items-center gap-1.5 text-[12px] font-semibold text-gray-500">
                <Lightbulb size={13} /> 假设与建议
              </h4>
              <div className="space-y-2">
                {diag.hypotheses.map((h, i) => (
                  <div key={i} className="rounded-md border border-[var(--border)] bg-[var(--surface-2)] px-3 py-2 text-[12px]">
                    <div className="flex items-center gap-2">
                      <Badge tone={h.confidence === "high" ? "fail" : h.confidence === "low" ? "neutral" : "warn"}>
                        {h.confidence || "medium"}
                      </Badge>
                      <strong>{h.cause || ""}</strong>
                    </div>
                    {h.evidence && <div className="mono mt-1 text-gray-500">证据：{h.evidence}</div>}
                    {h.suggestion && <div className="mt-1">建议：{h.suggestion}</div>}
                  </div>
                ))}
              </div>
            </div>
          )}

          {(diag.probes || []).length > 0 && (
            <div className="mt-4">
              <h4 className="mb-2 text-[12px] font-semibold text-gray-500">现场探针</h4>
              {diag.probes.map((p, i) => (
                <div key={i} className="mb-2 rounded-md border border-[var(--border)] px-3 py-2 text-[12px]">
                  <span className="mono text-[var(--accent)]">{p.command || ""}</span>
                  <pre className="mono mt-1 whitespace-pre-wrap break-words text-gray-600">{String(p.output || "").slice(0, 1200)}</pre>
                </div>
              ))}
            </div>
          )}

          {(diag.knowledge_hits || []).length > 0 && (
            <div className="mt-4">
              <h4 className="mb-2 flex items-center gap-1.5 text-[12px] font-semibold text-gray-500">
                <BookOpen size={13} /> 知识库命中
              </h4>
              <div className="space-y-1">
                {diag.knowledge_hits.slice(0, 8).map((h, i) => (
                  <div key={i} className="text-[12px]">
                    <span className="mono mr-2 text-[var(--accent)]">{h.kind || ""}</span>
                    <span className="mono">{h.name || h.snippet || ""}</span>
                  </div>
                ))}
              </div>
            </div>
          )}

          {diag.analysis && (
            <div className="mt-4">
              <h4 className="mb-2 text-[12px] font-semibold text-gray-500">定位思路</h4>
              <pre className="mono whitespace-pre-wrap break-words rounded-md bg-[var(--surface-2)] p-3 text-[12px] leading-5">
                {diag.analysis}
              </pre>
            </div>
          )}
        </div>
      )}

      {(tab === "all" || tab === "diag") && casePatches.length > 0 && (
        <div className={diag ? "mt-4" : ""}>
          <h4 className="mb-2 text-[12px] font-semibold text-gray-500">
            代码修改备份{casePatches.every(p => p.restored) ? "（已还原）" : "（存在恢复异常）"}
          </h4>
          <PatchPanel runId={run?.run_id} patches={casePatches} />
        </div>
      )}
    </Panel>
  );
}
