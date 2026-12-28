import React, { useEffect, useMemo, useState } from "react";
import {
  FileText, Folder, FolderOpen, FolderPlus, Plus, RefreshCw, Trash2,
  Upload, Save, Download, ChevronRight, ChevronDown, FilePlus,
} from "lucide-react";
import { api } from "../api";
import { Btn, Panel } from "../ui";

function fmtSize(n) {
  if (n < 1024) return n + " B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
  return (n / 1024 / 1024).toFixed(1) + " MB";
}

function buildTree(files, folders) {
  const rootNode = { name: "", path: "", children: [], files: [] };
  const dirs = new Map([["", rootNode]]);
  const ensureDir = (path) => {
    if (dirs.has(path)) return dirs.get(path);
    const parts = path.split("/");
    const name = parts.pop();
    const parentPath = parts.join("/");
    const parent = ensureDir(parentPath);
    const node = { name, path, children: [], files: [] };
    parent.children.push(node);
    dirs.set(path, node);
    return node;
  };
  for (const f of folders || []) ensureDir(f);
  for (const f of files || []) {
    const parts = f.path.split("/");
    const fileName = parts.pop();
    const dirPath = parts.join("/");
    const dir = ensureDir(dirPath);
    dir.files.push({ ...f, name: fileName });
  }
  const sortNode = (node) => {
    node.children.sort((a, b) => a.name.localeCompare(b.name));
    node.files.sort((a, b) => a.name.localeCompare(b.name));
    node.children.forEach(sortNode);
  };
  sortNode(rootNode);
  return rootNode;
}

export default function KnowledgeView() {
  const [files, setFiles] = useState([]);
  const [folders, setFolders] = useState([]);
  const [summary, setSummary] = useState(null);
  const [current, setCurrent] = useState(null);
  const [content, setContent] = useState("");
  const [version, setVersion] = useState("");
  const [dirty, setDirty] = useState(false);
  const [expanded, setExpanded] = useState(() => new Set(["", "docs"]));
  const [selectedDir, setSelectedDir] = useState("");
  const [scope, setScope] = useState("project");

  async function loadFiles(selectPath, nextScope) {
    const sc = nextScope || scope;
    try {
      const res = await api(`/api/knowledge/files?scope=${encodeURIComponent(sc)}`);
      setFiles(res.files || []);
      setFolders(res.folders || []);
      const s = await api("/api/knowledge/summary");
      setSummary(s.knowledge || null);
      if (selectPath) await openFile(selectPath);
    } catch {}
  }

  useEffect(() => { loadFiles(); }, []);
  useEffect(() => {
    setCurrent(null); setContent(""); setVersion(""); setDirty(false); setSelectedDir(""); setExpanded(new Set(["", "docs"]));
    loadFiles(null, scope);
  }, [scope]);

  const tree = useMemo(() => buildTree(files, folders), [files, folders]);

  function toggleDir(path) {
    setExpanded(prev => {
      const next = new Set(prev);
      if (next.has(path)) next.delete(path); else next.add(path);
      return next;
    });
  }

  async function openFile(path) {
    try {
      const res = await api(`/api/knowledge/file?path=${encodeURIComponent(path)}&scope=${encodeURIComponent(scope)}`);
      setCurrent(path);
      setContent(res.content || "");
      setVersion(res.version || "");
      setDirty(false);
      const parts = path.split("/");
      if (parts.length > 1) {
        // expand ancestors
        setExpanded(prev => {
          const next = new Set(prev);
          for (let i = 1; i < parts.length; i++) next.add(parts.slice(0, i).join("/"));
          return next;
        });
      }
    } catch (e) { alert("打开失败：" + e.message); }
  }

  async function save() {
    if (!current) return;
    try {
      const saved = await api("/api/knowledge/file", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: current, content, scope, version }),
      });
      setDirty(false);
      setVersion(saved.version || "");
      await loadFiles(current);
    } catch (e) { alert("保存失败：" + e.message); }
  }

  async function remove() {
    if (!current || !confirm(`确定删除 ${current}？`)) return;
    try {
      await api("/api/knowledge/delete", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: current, scope }),
      });
      setCurrent(null); setContent(""); setDirty(false);
      await loadFiles();
    } catch (e) { alert("删除失败：" + e.message); }
  }

  async function createFile() {
    const base = selectedDir ? selectedDir + "/" : "";
    const name = prompt("新文件路径（相对知识库根目录）", base + "new_file.md");
    if (!name || !name.trim()) return;
    try {
      await api("/api/knowledge/file", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: name.trim(), content: "", scope }),
      });
      await loadFiles(name.trim());
    } catch (e) { alert("创建失败：" + e.message); }
  }

  async function createFolder() {
    const base = selectedDir ? selectedDir + "/" : "";
    const name = prompt("新文件夹路径（相对知识库根目录）", base + "new_dir");
    if (!name || !name.trim()) return;
    try {
      await api("/api/knowledge/folder", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: name.trim(), scope }),
      });
      setExpanded(prev => new Set(prev).add(name.trim()));
      await loadFiles();
    } catch (e) { alert("创建目录失败：" + e.message); }
  }

  async function removeFolder(path) {
    if (!path || !confirm(`确定删除空目录 ${path}？`)) return;
    try {
      await api("/api/knowledge/folder/delete", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path, scope }),
      });
      if (selectedDir === path) setSelectedDir("");
      await loadFiles();
    } catch (e) { alert("删除目录失败：" + e.message); }
  }

  async function upload(ev) {
    const file = ev.target.files?.[0];
    if (!file) return;
    const base = selectedDir ? selectedDir + "/" : (file.name.toLowerCase().endsWith(".md") ? "docs/" : "");
    const rel = prompt("上传到知识库的路径", base + file.name);
    ev.target.value = "";
    if (!rel || !rel.trim()) return;
    const fd = new FormData();
    fd.append("path", rel.trim());
    fd.append("file", file);
    try {
      await api(`/api/knowledge/upload?scope=${encodeURIComponent(scope)}`, { method: "POST", body: fd });
      await loadFiles(rel.trim());
    } catch (e) { alert("上传失败：" + e.message); }
  }

  function renderDir(node, depth) {
    const isRoot = node.path === "";
    const isOpen = isRoot || expanded.has(node.path);
    const isSelected = !isRoot && selectedDir === node.path;
    const hasChildren = node.children.length > 0 || node.files.length > 0;
    return (
      <div key={node.path || "__root__"}>
        {!isRoot && (
          <div
            onClick={() => setSelectedDir(node.path)}
            className={`group flex cursor-pointer items-center gap-1 rounded px-1.5 py-1 text-[12px] ${
              isSelected ? "bg-[var(--accent-soft)]" : "hover:bg-gray-50"}`}
            style={{ paddingLeft: 6 + depth * 12 }}>
            <button
              onClick={(e) => { e.stopPropagation(); toggleDir(node.path); }}
              className="flex-none rounded p-0.5 text-gray-400 hover:text-gray-700">
              {isOpen ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
            </button>
            {isOpen
              ? <FolderOpen size={13} className="flex-none text-[var(--accent)]" />
              : <Folder size={13} className="flex-none text-amber-500" />}
            <span className="truncate font-medium text-gray-700">{node.name}</span>
            {!hasChildren && (
              <button
                onClick={(e) => { e.stopPropagation(); removeFolder(node.path); }}
                title="删除空目录"
                className="invisible ml-auto rounded p-0.5 text-gray-400 hover:text-red-600 group-hover:visible">
                <Trash2 size={11} />
              </button>
            )}
          </div>
        )}
        {(isRoot || isOpen) && (
          <div>
            {node.children.map(child => renderDir(child, isRoot ? 0 : depth + 1))}
            {node.files.map(f => (
              <button key={f.path} onClick={() => openFile(f.path)}
                title={f.path}
                className={`flex w-full items-center gap-1.5 rounded px-1.5 py-1 text-left text-[12px] transition-colors ${
                  current === f.path ? "bg-[var(--accent-soft)] text-[var(--accent)]" : "text-gray-600 hover:bg-gray-50"}`}
                style={{ paddingLeft: 8 + (isRoot ? 0 : depth + 1) * 12 }}>
                <FileText size={12} className="flex-none text-gray-400" />
                <span className="mono flex-1 truncate">{f.name}</span>
                <span className="flex-none text-[10px] text-gray-400">{fmtSize(f.size)}</span>
              </button>
            ))}
          </div>
        )}
      </div>
    );
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="mb-3 flex flex-none flex-wrap items-center gap-2">
        <div className="flex items-center gap-0.5 rounded-lg bg-gray-100 p-0.5">
          {[["project", "项目知识库"], ["common", "通用知识库"]].map(([id, label]) => (
            <button key={id} onClick={() => setScope(id)}
              className={`rounded-md px-2.5 py-1 text-[12px] font-medium ${
                scope === id ? "bg-white text-[var(--accent)] shadow-sm" : "text-gray-500"}`}>
              {label}
            </button>
          ))}
        </div>
        <Btn onClick={createFile}><Plus size={13} /> 新建文件</Btn>
        <Btn onClick={createFolder}><FolderPlus size={13} /> 新建文件夹</Btn>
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
      <div className="grid min-h-0 flex-1 grid-cols-[280px_1fr] gap-3">
        <Panel className="flex min-h-0 flex-col overflow-hidden p-1.5">
          <div className="mb-1 flex items-center justify-between px-1.5 py-1">
            <span className="text-[11px] font-semibold uppercase tracking-wider text-gray-400">
              目录{selectedDir ? ` · 当前 ${selectedDir}` : ""}
            </span>
            {selectedDir && (
              <button onClick={() => setSelectedDir("")}
                className="text-[11px] text-gray-400 hover:text-[var(--accent)]">根目录</button>
            )}
          </div>
          {files.length === 0 && folders.length === 0 && (
            <div className="p-3 text-[13px] text-gray-400">知识库为空</div>
          )}
          <div className="min-h-0 flex-1 overflow-y-auto">
            {renderDir(tree, 0)}
          </div>
        </Panel>
        <Panel className="flex min-h-0 flex-col overflow-hidden">
          <div className="flex items-center gap-2 border-b border-[var(--border)] px-3 py-2">
            <span className="mono flex-1 truncate text-[12px] text-gray-500">{current || "未选择文件"}</span>
            {current && (
              <>
                <a className="inline-flex items-center gap-1 text-[12px] text-[var(--accent)]"
                   href={`/api/knowledge/download?path=${encodeURIComponent(current)}&scope=${encodeURIComponent(scope)}`} target="_blank" rel="noreferrer">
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
            className="mono min-h-0 w-full flex-1 resize-none bg-white p-3 text-[12px] outline-none"
          />
        </Panel>
      </div>
    </div>
  );
}
