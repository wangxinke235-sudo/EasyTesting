import React, { useEffect, useMemo, useState } from "react";
import {
  ArrowLeft, Play, Clock, CheckCircle2, XCircle, FileText, ListChecks,
  Terminal, BookOpen, History, Info, ChevronRight, RefreshCw, Pencil, Check, X, Upload } from "lucide-react";
import { api } from "../api";
import { Badge, Btn, Panel, SectionTitle } from "../ui";

function KeyValue({ label, children, mono = false }) {
  return (
    <div className="grid grid-cols-[112px_1fr] gap-x-3 gap-y-1 text-[13px]">
      <div className="text-gray-400">{label}</div>
      <div className={mono ? "mono break-all text-[12px]" : "break-words"}>{children ?? "-"}</div>
    </div>
  );
}

function BulletList({ items, tone = "neutral" }) {
  if (!items || items.length === 0) return <span className="text-gray-400">-</span>;
  return (
    <ul className="space-y-1">
      {items.map((it, i) => (
        <li key={i} className="flex items-start gap-1.5 text-[13px]">
          <span className={`mt-1.5 h-1 w-1 flex-none rounded-full ${tone === "accent" ? "bg-[var(--accent)]" : "bg-gray-400"}`} />
          <span className="break-words">{it}</span>
        </li>
      ))}
    </ul>
  );
}

/** Split a free-form form step text like "1、a\n2、b" / "1. a 2. b" into items. */
function splitSteps(text) {
  if (!text) return [];
  const src = String(text).replace(/\r/g, "").trim();
  if (!src) return [];
  let parts = src.split(/\n+/).map(s => s.trim()).filter(Boolean);
  if (parts.length <= 1) {
    parts = src.split(/(?=(?:^|\s)\d+[、.．)）]\s*)/).map(s => s.trim()).filter(Boolean);
  }
  return parts.map(s => s.replace(/^\d+[、.．)）]\s*/, "").trim()).filter(Boolean);
}

function splitCriteria(text) {
  if (!text) return [];
  return String(text).replace(/\r/g, "").split(/\n+/).map(s => s.trim()).filter(Boolean)
    .map(s => s.replace(/^[-*•]\s*/, ""));
}

const PY_KEYWORDS = new Set([
  "def", "class", "async", "await", "return", "import", "from", "if", "elif", "else",
  "for", "while", "in", "not", "and", "or", "is", "None", "True", "False", "try",
  "except", "finally", "with", "as", "pass", "break", "continue", "raise", "lambda",
  "yield", "global", "nonlocal", "assert", "del",
]);
const PY_TOKEN_RE = /("""[\s\S]*?"""|'''[\s\S]*?'''|#[^\n]*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|@[A-Za-z_][\w.]*|\b0[xX][0-9a-fA-F]+\b|\b\d+(?:\.\d+)?\b|\b[A-Za-z_][A-Za-z0-9_]*\b)/g;

function highlightPython(code) {
  const out = [];
  let last = 0;
  let m;
  PY_TOKEN_RE.lastIndex = 0;
  while ((m = PY_TOKEN_RE.exec(code))) {
    if (m.index > last) out.push({ text: code.slice(last, m.index), cls: "" });
    const tok = m[0];
    let cls = "";
    if (tok.startsWith("#")) cls = "tok-com";
    else if (tok.startsWith('"""') || tok.startsWith("'''") || tok.startsWith('"') || tok.startsWith("'")) cls = "tok-str";
    else if (tok.startsWith("@")) cls = "tok-dec";
    else if (/^0[xX]/.test(tok) || /^\d/.test(tok)) cls = "tok-num";
    else if (PY_KEYWORDS.has(tok)) cls = "tok-kw";
    else if (tok.length && tok[0] === tok[0].toUpperCase() && tok[0] !== tok[0].toLowerCase()) cls = "tok-cls";
    out.push({ text: tok, cls });
    last = m.index + tok.length;
  }
  if (last < code.length) out.push({ text: code.slice(last), cls: "" });
  return out;
}

function CodeView({ code }) {
  const tokens = useMemo(() => highlightPython(code || ""), [code]);
  return (
    <pre className="max-h-[62vh] overflow-auto rounded-md border border-[var(--border)] bg-[#fcfcfd] p-3 text-[12px] leading-5">
      <code className="mono whitespace-pre">
        {tokens.map((t, i) => t.cls ? <span key={i} className={t.cls}>{t.text}</span> : t.text)}
      </code>
    </pre>
  );
}

function DiffView({ text }) {
  const lines = String(text || "").split("\n");
  return (
    <pre className="mono max-h-[62vh] overflow-auto rounded-md border border-[var(--border)] bg-[#fcfcfd] text-[11px] leading-5">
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

function StatusBadge({ status }) {
  const tone = status === "passed" ? "pass" : status === "failed" || status === "error" || status === "timeout" ? "fail"
    : status === "running" || status === "partial" ? "warn" : "neutral";
  return <Badge tone={tone} dot>{status || "-"}</Badge>;
}

export default function CaseDetailPage({ caseName, onBack, onOpenRun, onRunCase, onCaseUpdated, onResultUploaded }) {
  const [detail, setDetail] = useState(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [tab, setTab] = useState("overview");
  const [editingB, setEditingB] = useState(false);
  const [bInput, setBInput] = useState("");
  const [savingB, setSavingB] = useState(false);
  const [bMsg, setBMsg] = useState("");
  const [uploadOpen, setUploadOpen] = useState(false);
  const [uploadStatus, setUploadStatus] = useState("");
  const [uploadLogText, setUploadLogText] = useState("");
  const [uploadLogFile, setUploadLogFile] = useState(null);
  const [uploadResultFile, setUploadResultFile] = useState(null);
  const [uploadBusy, setUploadBusy] = useState(false);
  const [uploadMsg, setUploadMsg] = useState("");

  useEffect(() => {
    setUploadOpen(false);
    setUploadStatus("");
    setUploadLogText("");
    setUploadLogFile(null);
    setUploadResultFile(null);
    setUploadMsg("");
  }, [caseName]);

  async function submitResultUpload() {
    if (!caseName) return;
    if (!uploadStatus && !uploadResultFile) {
      setUploadMsg("请选择执行结果（通过/未通过/跳过）或上传结果文件");
      return;
    }
    setUploadBusy(true);
    setUploadMsg("");
    try {
      const fd = new FormData();
      if (uploadStatus) fd.append("status", uploadStatus);
      if (uploadResultFile) fd.append("result", uploadResultFile);
      if (uploadLogFile) fd.append("log", uploadLogFile);
      if (uploadLogText.trim()) fd.append("log_text", uploadLogText);
      const res = await api(`/api/cases/${encodeURIComponent(caseName)}/result/upload`, {
        method: "POST", body: fd,
      });
      setUploadMsg(`已上传：结果 ${res.status}，日志 ${res.log_lines} 行`);
      setUploadOpen(false);
      setUploadStatus("");
      setUploadLogText("");
      setUploadLogFile(null);
      setUploadResultFile(null);
      await load();
      onCaseUpdated && onCaseUpdated();
      onResultUploaded && onResultUploaded(res.run_id);
    } catch (e) {
      setUploadMsg("上传失败：" + e.message);
    } finally {
      setUploadBusy(false);
    }
  }

  async function load(name = caseName) {
    if (!name) return;
    setLoading(true);
    setError("");
    try {
      const data = await api(`/api/cases/${encodeURIComponent(name)}?run_limit=20`);
      setDetail(data);
    } catch (e) {
      setError(e.message);
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => { setTab("overview"); setEditingB(false); setBMsg(""); load(caseName); }, [caseName]);

  async function saveBVersion() {
    if (!caseName) return;
    setSavingB(true);
    setBMsg("");
    try {
      const data = await api(`/api/cases/${encodeURIComponent(caseName)}`, {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ b_version: bInput.trim() }),
      });
      setDetail(data);
      setEditingB(false);
      setBMsg("B版本已保存");
      onCaseUpdated && onCaseUpdated();
    } catch (e) {
      setBMsg("保存失败：" + e.message);
    } finally {
      setSavingB(false);
    }
  }

  const c = detail?.case;
  const form = detail?.form;
  const kbInfo = detail?.knowledge || {};
  const recent = detail?.recent_runs || [];

  const steps = useMemo(() => {
    if (c?.steps_meta?.length) return c.steps_meta;
    return form?.steps ? splitSteps(form.steps) : [];
  }, [form, c]);
  const criteria = useMemo(() => {
    if (c?.success_criteria?.length) return c.success_criteria;
    return form?.expect ? splitCriteria(form.expect) : [];
  }, [form, c]);

  const latest = recent[0] || null;

  const hasAlternative = Boolean(
    c?.alternative_validation || c?.patch_file || c?.patch_desc || c?.patch_content
  );
  const tabs = [
    ["overview", "用例说明"],
    ["procedure", "执行过程"],
    ["criteria", "成功判定依据"],
    ["code", "执行代码"],
    ...(hasAlternative ? [["patch", "验证方案 / Patch"]] : []),
    ["runs", `历史执行 (${recent.length})`],
  ];

  if (!caseName) return null;

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <Btn onClick={onBack}><ArrowLeft size={13} /> 返回</Btn>
        <div className="flex items-center gap-2">
          <strong className="mono text-[14px]">{caseName}</strong>
          {latest && <StatusBadge status={latest.status} />}
        </div>
        <div className="flex-1" />
        <Btn onClick={() => load()} disabled={loading} title="刷新用例详情">
          <RefreshCw size={13} className={loading ? "animate-spin" : ""} /> 刷新
        </Btn>
        <Btn onClick={() => { setUploadOpen(v => !v); setUploadMsg(""); }} title="上传该用例的执行结果与执行日志">
          <Upload size={13} /> 上传结果/日志
        </Btn>
        <Btn variant="primary" onClick={() => onRunCase && onRunCase(caseName)}>
          <Play size={13} /> 运行该用例
        </Btn>
      </div>

      {uploadOpen && (
        <Panel className="mb-3 p-4">
          <SectionTitle>上传该用例的执行结果 / 执行日志</SectionTitle>
          <div className="grid grid-cols-[96px_1fr] gap-x-3 gap-y-2 text-[13px]">
            <div className="text-gray-400">执行结果</div>
            <div className="flex flex-wrap items-center gap-2">
              <select value={uploadStatus} onChange={(e) => setUploadStatus(e.target.value)}
                className="rounded border border-[var(--border)] bg-white px-2 py-1 text-[12px] outline-none focus:border-[var(--accent)]">
                <option value="">从结果文件读取 / 未指定</option>
                <option value="passed">通过 (passed)</option>
                <option value="failed">未通过 (failed)</option>
                <option value="skipped">跳过 (skipped)</option>
              </select>
              <label className="cursor-pointer text-[12px] text-[var(--accent)] hover:underline">
                <input type="file" accept=".csv,.tsv,.json,.xlsx" className="hidden"
                  onChange={(e) => { const f = e.target.files?.[0] || null; e.target.value = ""; setUploadResultFile(f); }} />
                {uploadResultFile ? `结果文件：${uploadResultFile.name}` : "选择结果文件（CSV/JSON/Excel）"}
              </label>
            </div>
            <div className="text-gray-400">执行日志</div>
            <div className="space-y-2">
              <textarea value={uploadLogText} onChange={(e) => setUploadLogText(e.target.value)}
                rows={5} placeholder="粘贴执行日志文本，或选择日志文件…"
                className="mono w-full rounded border border-[var(--border)] bg-white px-2 py-1 text-[12px] outline-none focus:border-[var(--accent)]" />
              <label className="cursor-pointer text-[12px] text-[var(--accent)] hover:underline">
                <input type="file" className="hidden"
                  onChange={(e) => { const f = e.target.files?.[0] || null; e.target.value = ""; setUploadLogFile(f); }} />
                {uploadLogFile ? `日志文件：${uploadLogFile.name}` : "选择日志文件（任意文本文件）"}
              </label>
            </div>
          </div>
          {uploadMsg && (
            <div className={`mt-2 text-[12px] ${uploadMsg.startsWith("上传失败") ? "text-red-500" : "text-[var(--accent)]"}`}>{uploadMsg}</div>
          )}
          <div className="mt-3 flex items-center justify-end gap-2">
            <Btn disabled={uploadBusy} onClick={() => { setUploadOpen(false); setUploadMsg(""); }}>取消</Btn>
            <Btn variant="primary" disabled={uploadBusy} onClick={submitResultUpload}>
              {uploadBusy ? "上传中…" : "保存并刷新状态"}
            </Btn>
          </div>
        </Panel>
      )}

      {error && (
        <Panel className="p-4 text-[13px] text-red-600">加载失败：{error}</Panel>
      )}
      {!detail && !error && (
        <Panel className="p-5 text-center text-[13px] text-gray-400">加载用例详情…</Panel>
      )}

      {detail && c && (
        <div className="flex min-h-0 flex-1 flex-col">
          <Panel className="mb-3 p-4">
            <div className="mb-2 flex flex-wrap items-center gap-2">
              <h2 className="text-[15px] font-semibold">{c.title || c.name}</h2>
              {c.form_id && <Badge tone="accent">表单 {c.form_id}</Badge>}
              {(c.tags || []).map(t => <Badge key={t} tone="neutral">{t}</Badge>)}
            </div>
            <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-gray-500">
              <span className="inline-flex items-center gap-1"><FolderIcon /> {c.category || "未分类"}</span>
              {editingB ? (
                <span className="inline-flex items-center gap-1">
                  <input value={bInput} onChange={(e) => setBInput(e.target.value)}
                    placeholder="如 B300 / B500" autoFocus
                    onKeyDown={(e) => { if (e.key === "Enter") saveBVersion(); if (e.key === "Escape") { setEditingB(false); setBMsg(""); } }}
                    className="mono w-28 rounded border border-[var(--border)] px-1.5 py-0.5 text-[12px] outline-none focus:border-[var(--accent)]" />
                  <Btn variant="primary" className="!px-1.5 !py-0.5 !text-[11px]" disabled={savingB}
                    onClick={saveBVersion} title="保存 B 版本"><Check size={12} /> 保存</Btn>
                  <Btn className="!px-1.5 !py-0.5 !text-[11px]" disabled={savingB}
                    onClick={() => { setEditingB(false); setBMsg(""); }} title="取消"><X size={12} /></Btn>
                </span>
              ) : (
                <span className="inline-flex items-center gap-1">
                  {c.b_version
                    ? <Badge tone="warn">B版本 {c.b_version}</Badge>
                    : <span className="text-[12px] text-gray-400">B版本未设置</span>}
                  <button onClick={() => { setBInput(c.b_version || ""); setEditingB(true); }}
                    title="修改 B 版本"
                    className="rounded p-0.5 text-gray-400 hover:text-[var(--accent)]"><Pencil size={12} /></button>
                </span>
              )}
              {bMsg && <span className={`text-[11px] ${bMsg.startsWith("保存失败") ? "text-red-500" : "text-[var(--accent)]"}`}>{bMsg}</span>}
              {c.timeout && <span className="inline-flex items-center gap-1"><Clock size={12} /> 超时 {c.timeout}s</span>}
              {c.source?.file && (
                <span className="mono inline-flex items-center gap-1"><FileText size={12} /> {c.source.file}:{c.source.line}</span>
              )}
            </div>
          </Panel>

          <div className="mb-3 flex gap-1 border-b border-[var(--border)]">
            {tabs.map(([id, label]) => (
              <button key={id} onClick={() => setTab(id)}
                className={tab === id
                  ? "border-b-2 border-[var(--accent)] px-3 py-1.5 text-[12px] font-semibold text-[var(--accent)]"
                  : "px-3 py-1.5 text-[12px] text-gray-500 hover:text-gray-800"}>
                {label}
              </button>
            ))}
          </div>

          <div className="min-h-0 flex-1 overflow-y-auto">
            {tab === "overview" && (
              <div className="space-y-3">
                <Panel className="p-4">
                  <SectionTitle><span className="inline-flex items-center gap-1.5"><Info size={12} /> 描述</span></SectionTitle>
                  {c.description ? (
                    <p className="whitespace-pre-wrap text-[13px] leading-6">{c.description}</p>
                  ) : (
                    <p className="text-[13px] text-gray-400">未填写描述。</p>
                  )}
                  {c.preconditions && (
                    <>
                      <div className="mt-3 text-[11px] font-semibold uppercase tracking-wider text-gray-400">前置条件</div>
                      <p className="whitespace-pre-wrap text-[13px] leading-6">{c.preconditions}</p>
                    </>
                  )}
                </Panel>

                <Panel className="p-4">
                  <SectionTitle><span className="inline-flex items-center gap-1.5"><ListChecks size={12} /> 判定要点</span></SectionTitle>
                  {criteria.length > 0 ? <BulletList items={criteria} tone="accent" />
                    : <span className="text-[13px] text-gray-400">尚未配置成功判定依据。</span>}
                </Panel>

                {form && (
                  <Panel className="p-4">
                    <SectionTitle>用例表单信息</SectionTitle>
                    <div className="space-y-2">
                      <KeyValue label="用例 ID" mono>{form.id}</KeyValue>
                      <KeyValue label="用例名称">{form.name}</KeyValue>
                      {(form.b_version || form.ver) && <KeyValue label="B版本/版本">{form.b_version || form.ver}</KeyValue>}
                      {form.path?.length > 0 && <KeyValue label="目录路径">{form.path.join(" / ")}</KeyValue>}
                      {form.feature && <KeyValue label="Feature">{form.feature}</KeyValue>}
                      {form.level && <KeyValue label="级别">{form.level}</KeyValue>}
                      {form.env && <KeyValue label="环境">{form.env}</KeyValue>}
                      {form.note && <KeyValue label="备注">{form.note}</KeyValue>}
                      {form.tp && <KeyValue label="测试点" mono>{form.tp}</KeyValue>}
                    </div>
                  </Panel>
                )}

                {(kbInfo.docs?.length > 0 || kbInfo.registers?.length > 0) && (
                  <Panel className="p-4">
                    <SectionTitle><span className="inline-flex items-center gap-1.5"><BookOpen size={12} /> 相关知识库</span></SectionTitle>
                    <div className="space-y-2">
                      {(kbInfo.docs || []).map((d, i) => (
                        <div key={`doc-${i}`} className="rounded-md border border-[var(--border)] p-2.5">
                          <div className="mono text-[12px] text-[var(--accent)]">{d.name}</div>
                          <div className="mt-1 whitespace-pre-wrap text-[12px] leading-5 text-gray-600">{d.snippet}</div>
                        </div>
                      ))}
                      {(kbInfo.registers || []).map((r, i) => (
                        <div key={`reg-${i}`} className="rounded-md border border-[var(--border)] px-2.5 py-2 text-[12px]">
                          <span className="mono font-medium">{r.name}</span>
                          <span className="mono ml-2 text-gray-400">offset 0x{Number(r.offset || 0).toString(16)}</span>
                          {r.description && <div className="mt-0.5 text-gray-500">{r.description}</div>}
                        </div>
                      ))}
                    </div>
                  </Panel>
                )}

                {hasAlternative && c.alternative_validation && (
                  <Panel className="border-l-4 border-l-[var(--accent)] p-4">
                    <SectionTitle><span className="inline-flex items-center gap-1.5"><BookOpen size={12} /> 替代验证思路</span></SectionTitle>
                    <p className="whitespace-pre-wrap text-[13px] leading-6">{c.alternative_validation}</p>
                    {c.patch_file && (
                      <div className="mono mt-2 text-[11px] text-gray-500">patch: {c.patch_file}</div>
                    )}
                  </Panel>
                )}
              </div>
            )}

            {tab === "procedure" && (
              <div className="space-y-3">
                <Panel className="p-4">
                  <SectionTitle><span className="inline-flex items-center gap-1.5"><Terminal size={12} /> 执行过程</span></SectionTitle>
                  {c.preconditions && (
                    <div className="mb-3">
                      <div className="mb-1 text-[11px] font-semibold uppercase tracking-wider text-gray-400">前置条件</div>
                      <p className="whitespace-pre-wrap text-[13px] leading-6">{c.preconditions}</p>
                    </div>
                  )}
                  {steps.length > 0 ? (
                    <ol className="space-y-2">
                      {steps.map((s, i) => (
                        <li key={i} className="flex items-start gap-2.5">
                          <span className="mono mt-0.5 flex h-5 w-5 flex-none items-center justify-center rounded-full bg-[var(--accent-soft)] text-[11px] font-semibold text-[var(--accent)]">
                            {i + 1}
                          </span>
                          <span className="whitespace-pre-wrap break-words text-[13px] leading-6">{s}</span>
                        </li>
                      ))}
                    </ol>
                  ) : (
                    <p className="text-[13px] text-gray-400">
                      该用例未在元数据中声明步骤，执行过程请查看历史执行中的命令日志。
                    </p>
                  )}
                </Panel>

                <Panel className="p-4">
                  <SectionTitle>判定成功依据（检查点规则）</SectionTitle>
                  {criteria.length > 0 ? (
                    <ol className="space-y-2">
                      {criteria.map((s, i) => (
                        <li key={i} className="flex items-start gap-2.5">
                          <CheckCircle2 size={14} className="mt-1 flex-none text-emerald-500" />
                          <span className="whitespace-pre-wrap break-words text-[13px] leading-6">{s}</span>
                        </li>
                      ))}
                    </ol>
                  ) : (
                    <p className="text-[13px] text-gray-400">尚未配置成功判定依据。</p>
                  )}
                  <p className="mt-3 rounded-md bg-[var(--surface-2)] px-2.5 py-2 text-[12px] text-gray-500">
                    判定规则：用例执行过程中记录的每个检查点全部为 PASS、无异常逃逸、且未超时，则该用例判定为 passed。
                  </p>
                </Panel>
              </div>
            )}

            {tab === "criteria" && (
              <Panel className="p-4">
                <SectionTitle><span className="inline-flex items-center gap-1.5"><CheckCircle2 size={12} /> 成功判定依据</span></SectionTitle>
                {criteria.length > 0 ? (
                  <ul className="space-y-2">
                    {criteria.map((s, i) => (
                      <li key={i} className="flex items-start gap-2 rounded-md border border-[var(--border)] px-3 py-2 text-[13px]">
                        <CheckCircle2 size={14} className="mt-0.5 flex-none text-emerald-500" />
                        <span className="break-words">{s}</span>
                      </li>
                    ))}
                  </ul>
                ) : (
                  <p className="text-[13px] text-gray-400">尚未配置成功判定依据。</p>
                )}
                <div className="mt-3 rounded-md bg-[var(--surface-2)] px-3 py-2 text-[12px] text-gray-500">
                  用例通过条件：所有检查点 PASS，无异常逃逸，未超时（默认超时 {c.timeout}s）。
                </div>
              </Panel>
            )}

            {tab === "code" && (
              <Panel className="p-4">
                <SectionTitle right={c.source?.file ? (
                  <span className="mono text-[11px] text-gray-400">{c.source.file}:{c.source.line}</span>
                ) : null}>
                  <span className="inline-flex items-center gap-1.5"><FileText size={12} /> 执行代码</span>
                </SectionTitle>
                {c.source?.code ? (
                  <CodeView code={c.source.code} />
                ) : (
                  <p className="text-[13px] text-gray-400">未找到该用例的源码文件。</p>
                )}
              </Panel>
            )}

            {tab === "patch" && hasAlternative && (
              <div className="space-y-3">
                {c.alternative_validation && (
                  <Panel className="p-4">
                    <SectionTitle><span className="inline-flex items-center gap-1.5"><FileText size={12} /> 替代验证方案</span></SectionTitle>
                    <p className="whitespace-pre-wrap text-[13px] leading-6">{c.alternative_validation}</p>
                    {c.patch_desc && (
                      <p className="mt-2 whitespace-pre-wrap text-[12px] leading-5 text-gray-500">{c.patch_desc}</p>
                    )}
                    {c.patch_file && (
                      <div className="mono mt-2 text-[11px] text-gray-500">patch 文件：{c.patch_file}</div>
                    )}
                  </Panel>
                )}
                {c.patch_content && (
                  <Panel className="p-4">
                    <SectionTitle>Patch Diff</SectionTitle>
                    <DiffView text={c.patch_content} />
                  </Panel>
                )}
              </div>
            )}

            {tab === "runs" && (
              <Panel className="overflow-hidden">
                {recent.length === 0 ? (
                  <div className="p-5 text-center text-[13px] text-gray-400">
                    尚未执行过该用例。点击右上角“运行该用例”开始。
                  </div>
                ) : (
                  <div>
                    <div className="grid grid-cols-[1fr_90px_70px_82px_70px_70px] gap-2 border-b border-[var(--border)] bg-gray-50 px-3 py-1.5 text-[11px] font-medium text-gray-400">
                      <div>运行</div><div>结果</div><div>耗时</div><div>检查点</div><div>开始时间</div><div>操作</div>
                    </div>
                    {recent.map(r => (
                      <div key={r.run_id} className="grid grid-cols-[1fr_90px_70px_82px_70px_70px] items-center gap-2 border-b border-[var(--border)] px-3 py-2 text-[12px] last:border-0">
                        <button className="mono truncate text-left text-gray-600 hover:text-[var(--accent)]"
                          onClick={() => onOpenRun && onOpenRun(r.run_id, caseName)} title={r.run_id}>
                          {r.run_id}
                        </button>
                        <div><StatusBadge status={r.status} /></div>
                        <div className="mono text-gray-500">{r.duration_s != null ? `${Number(r.duration_s).toFixed(2)}s` : "-"}</div>
                        <div className="mono text-gray-500">{r.checks_passed}/{r.checks_total}</div>
                        <div className="mono truncate text-[11px] text-gray-400">{String(r.started_at || "").slice(5, 19).replace("T", " ")}</div>
                        <button className="text-[12px] text-[var(--accent)] hover:underline"
                          onClick={() => onOpenRun && onOpenRun(r.run_id, caseName)}>查看</button>
                      </div>
                    ))}
                  </div>
                )}
              </Panel>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

function FolderIcon() {
  return <span className="inline-block h-3 w-3 rounded-sm border border-amber-400 bg-amber-50" />;
}
