import React, { useEffect, useState } from "react";
import { FileText, Plus, RefreshCw, Trash2, Upload, Save, Download } from "lucide-react";
import { api } from "../api";
import { Badge, Btn, Panel, SectionTitle } from "../ui";

function fmtSize(n) {
  if (n < 1024) return n + " B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
  return (n / 1024 / 1024).toFixed(1) + " MB";
}

export default function KnowledgeView() {
  const [files, setFiles] = useState([]);
  const [summary, setSummary] = useState(null);
  const [current, setCurrent] = useState(null);
  const [content, setContent] = useState("");
  const [dirty, setDirty] = useState(false);

  async function loadFiles(selectPath) {
    try {
      const res = await api("/api/knowledge/files");
      setFiles(res.files || []);
      const s = await api("/api/knowledge/summary");
      setSummary(s.knowledge || null);
      if (selectPath) await openFile(selectPath);
    } catch {}
  }

  useEffect(() => { loadFiles(); }, []);

  async function openFile(path) {
    try {
      const res = await api(`/api/knowledge/file?path=${encodeURIComponent(path)}`);
      setCurrent(path);
      setContent(res.content || "");
      setDirty(false);
    } catch (e) { alert("打开失败：" + e.message); }
  }

  async function save() {
    if (!current) return;
    try {
      await api("/api/knowledge/file", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: current, content }),
      });
      setDirty(false);
      await loadFiles(current);
    } catch (e) { alert("保存失败：" + e.message); }
  }

  async function remove() {
    if (!current || !confirm(`确定删除 ${current}？`)) return;
    try {
      await api("/api/knowledge/delete", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: current }),
      });
      setCurrent(null); setContent(""); setDirty(false);
      await loadFiles();
    } catch (e) { alert("删除失败：" + e.message); }
  }

  async function create() {
    const path = prompt("新文件路径（例如 docs/new_module.md 或 registers_new.yaml）");
    if (!path || !path.trim()) return;
    try {
      await api("/api/knowledge/file", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: path.trim(), content: "" }),
      });
      await loadFiles(path.trim());
    } catch (e) { alert("创建失败：" + e.message); }
  }

  async function upload(ev) {
    const file = ev.target.files?.[0];
    if (!file) return;
    const def = (file.name.toLowerCase().endsWith(".md") ? "docs/" : "") + file.name;
    const rel = prompt("上传到知识库的路径", def);
    ev.target.value = "";
    if (!rel || !rel.trim()) return;
    const fd = new FormData();
    fd.append("path", rel.trim());
    fd.append("file", file);
    try {
      await api("/api/knowledge/upload", { method: "POST", body: fd });
      await loadFiles(rel.trim());
    } catch (e) { alert("上传失败：" + e.message); }
  }

  return (
    <div>
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <Btn onClick={create}><Plus size={13} /> 新建文件</Btn>
        <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-md border border-[var(--border)] bg-white px-2.5 py-1.5 text-[13px] font-medium text-gray-700 hover:bg-gray-50">
          <Upload size={13} /> 上传文件
          <input type="file" className="hidden" onChange={upload} />
        </label>
        <Btn onClick={() => loadFiles(current)}><RefreshCw size={13} /> 刷新</Btn>
        {summary && (
          <span className="text-[12px] text-gray-400">
            {summary.project} · 地址 {summary.addresses} · 寄存器 {summary.registers} · 测试点 {summary.testpoints} · 文档 {summary.docs.length}
          </span>
        )}
      </div>
      <div className="grid grid-cols-[240px_1fr] gap-3">
        <Panel className="max-h-[600px] overflow-y-auto p-1">
          {files.length === 0 && <div className="p-3 text-[13px] text-gray-400">知识库为空</div>}
          {files.map(f => (
            <button key={f.path} onClick={() => openFile(f.path)}
              className={`block w-full rounded-md px-2.5 py-2 text-left text-[12px] transition-colors ${
                current === f.path ? "bg-[var(--accent-soft)]" : "hover:bg-gray-50"}`}>
              <div className="mono flex items-center gap-1.5 break-all text-gray-800">
                <FileText size={12} className="flex-none text-gray-400" />{f.path}
              </div>
              <div className="mt-0.5 text-[11px] text-gray-400">
                {fmtSize(f.size)} · {new Date(f.modified * 1000).toLocaleString()}
              </div>
            </button>
          ))}
        </Panel>
        <Panel className="flex flex-col overflow-hidden">
          <div className="flex items-center gap-2 border-b border-[var(--border)] px-3 py-2">
            <span className="mono flex-1 truncate text-[12px] text-gray-500">{current || "未选择文件"}</span>
            {current && (
              <>
                <a className="inline-flex items-center gap-1 text-[12px] text-[var(--accent)]"
                   href={`/api/knowledge/download?path=${encodeURIComponent(current)}`} target="_blank" rel="noreferrer">
                  <Download size={12} /> 下载
                </a>
                <Btn onClick={save} disabled={!dirty}><Save size={12} /> 保存</Btn>
                <Btn onClick={remove}><Trash2 size={12} /> 删除</Btn>
              </>
            )}
          </div>
          <textarea
            value={content}
            onChange={(e) => { setContent(e.target.value); setDirty(true); }}
            placeholder="选择左侧文件预览内容，或点击“新建文件”"
            className="mono min-h-[460px] w-full flex-1 resize-y bg-white p-3 text-[12px] outline-none"
          />
        </Panel>
      </div>
    </div>
  );
}
