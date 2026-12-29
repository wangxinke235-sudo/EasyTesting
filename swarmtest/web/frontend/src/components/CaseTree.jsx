import React, { useEffect, useMemo, useRef, useState } from "react";
import { ChevronRight, ChevronDown, Folder, FolderOpen, FileCode2, Search, CheckSquare, Square, Info } from "lucide-react";
import { Badge, Btn } from "../ui";

function statusBucket(status) {
  if (status === "passed") return "passed";
  if (status) return "failed";
  return "not_run";
}

function CaseStatusDot({ status }) {
  const bucket = statusBucket(status);
  const cls = bucket === "passed" ? "bg-emerald-500"
    : bucket === "failed" ? "bg-red-500" : "bg-gray-300";
  const label = bucket === "passed" ? "运行通过"
    : bucket === "failed" ? `运行未通过(${status || "failed"})` : "未运行";
  return <span className={`inline-block h-2 w-2 flex-none rounded-full ${cls}`} title={label} />;
}

function buildTree(cases) {
  const root = { name: "", path: "", children: new Map(), cases: [] };
  for (const c of cases) {
    const cat = (c.category || "").trim() || "未分类";
    const parts = cat.split("/").map(s => s.trim()).filter(Boolean);
    let node = root;
    let path = "";
    for (const part of parts) {
      path = path ? `${path}/${part}` : part;
      if (!node.children.has(part)) {
        node.children.set(part, { name: part, path, children: new Map(), cases: [] });
      }
      node = node.children.get(part);
    }
    node.cases.push(c);
  }
  const sortNode = (n) => {
    const children = [...n.children.values()].sort((a, b) => a.name.localeCompare(b.name));
    n.children = children;
    children.forEach(sortNode);
    n.cases.sort((a, b) => a.name.localeCompare(b.name));
  };
  sortNode(root);
  return root;
}

function collectCases(node) {
  const out = [...node.cases];
  for (const ch of node.children || []) out.push(...collectCases(ch));
  return out;
}

export default function CaseTree({ cases, selected, setSelected, onRunSelected, disabledRun, onOpenCase, onExport, exportBusy, onBatchEdit, onUploadResults }) {
  const [query, setQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState("all");
  const [versionFilter, setVersionFilter] = useState("all");
  const [expanded, setExpanded] = useState(() => new Set());
  const autoExpanded = useRef(false);
  const tree = useMemo(() => buildTree(cases), [cases]);
  useEffect(() => {
    // first non-empty load: open the top two directory levels so hierarchy is visible
    if (autoExpanded.current || cases.length === 0) return;
    autoExpanded.current = true;
    const paths = new Set();
    for (const c of cases) {
      const parts = ((c.category || "").trim() || "未分类").split("/").map(x => x.trim()).filter(Boolean);
      let p = "";
      parts.forEach((part, i) => {
        p = p ? `${p}/${part}` : part;
        if (i < 2) paths.add(p);
      });
    }
    setExpanded(paths);
  }, [cases]);
  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return cases.filter(c => {
      if (statusFilter !== "all" && statusBucket(c.last_status) !== statusFilter) return false;
      if (versionFilter !== "all") {
        const ver = (c.b_version || "").trim();
        if (versionFilter === "__none__" ? !!ver : ver !== versionFilter) return false;
      }
      if (!q) return true;
      return c.name.toLowerCase().includes(q) || (c.title || "").toLowerCase().includes(q)
        || (c.category || "").toLowerCase().includes(q) || (c.tags || []).some(t => t.toLowerCase().includes(q));
    });
  }, [cases, query, statusFilter, versionFilter]);
  const versions = useMemo(() => {
    const set = new Set();
    for (const c of cases) { const v = (c.b_version || "").trim(); if (v) set.add(v); }
    return [...set].sort();
  }, [cases]);
  const view = useMemo(() => buildTree(filtered), [filtered, query]);

  function toggle(path) {
    setExpanded(prev => {
      const next = new Set(prev);
      if (next.has(path)) next.delete(path); else next.add(path);
      return next;
    });
  }

  function toggleCase(name) {
    setSelected(prev => {
      const next = new Set(prev);
      if (next.has(name)) next.delete(name); else next.add(name);
      return next;
    });
  }

  function toggleNode(node) {
    const names = collectCases(node).map(c => c.name);
    setSelected(prev => {
      const next = new Set(prev);
      const allOn = names.every(n => next.has(n));
      for (const n of names) { if (allOn) next.delete(n); else next.add(n); }
      return next;
    });
  }

  function nodeState(node) {
    const names = collectCases(node).map(c => c.name);
    if (!names.length) return "none";
    const on = names.filter(n => selected.has(n)).length;
    if (on === 0) return "none";
    if (on === names.length) return "all";
    return "partial";
  }

  function renderNode(node, depth, isRoot = false) {
    const isOpen = isRoot || expanded.has(node.path) || query.trim().length > 0;
    const state = nodeState(node);
    const childCount = collectCases(node).length;
    return (
      <div key={node.path || "__root__"}>
        {!isRoot && (
          <div className="group flex items-center gap-1 rounded px-1.5 py-1 text-[12px] hover:bg-gray-50"
               style={{ paddingLeft: 4 + depth * 12 }}>
            <button onClick={() => toggle(node.path)} className="flex-none rounded p-0.5 text-gray-400 hover:text-gray-700">
              {isOpen ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
            </button>
            <button onClick={() => toggleNode(node)} title="全选/取消该目录"
              className="flex-none rounded p-0.5 text-gray-400 hover:text-[var(--accent)]">
              {state === "all" ? <CheckSquare size={12} className="text-[var(--accent)]" />
                : state === "partial" ? <span className="inline-block h-3 w-3 rounded-sm border border-[var(--accent)] bg-[var(--accent-soft)]" />
                : <Square size={12} />}
            </button>
            <button onClick={() => toggle(node.path)} className="flex min-w-0 flex-1 items-center gap-1 text-left">
              {isOpen ? <FolderOpen size={13} className="flex-none text-[var(--accent)]" />
                : <Folder size={13} className="flex-none text-amber-500" />}
              <span className="truncate font-medium text-gray-700">{node.name}</span>
              <span className="ml-auto flex-none text-[10px] text-gray-400">{childCount}</span>
            </button>
          </div>
        )}
        {(isRoot || isOpen) && (
          <div>
            {(node.children || []).map(ch => renderNode(ch, isRoot ? 0 : depth + 1))}
            {(node.cases || []).map(c => (
              <div key={c.name} title={`${c.title || ""}${c.tags?.length ? " · " + c.tags.join(",") : ""}`}
                className={`group flex items-center gap-1.5 rounded px-1.5 py-1 text-[12px] ${
                  selected.has(c.name) ? "bg-[var(--accent-soft)]" : "hover:bg-gray-50"}`}
                style={{ paddingLeft: 8 + (isRoot ? 0 : depth + 1) * 12 }}>
                <input type="checkbox" checked={selected.has(c.name)} onChange={() => toggleCase(c.name)}
                  className="flex-none cursor-pointer" title="选择用于运行" />
                <CaseStatusDot status={c.last_status} />
                <button onClick={() => onOpenCase && onOpenCase(c.name)}
                  className="flex min-w-0 flex-1 items-center gap-1.5 text-left"
                  title="查看用例详情（描述 / 执行过程 / 成功依据）">
                  <FileCode2 size={12} className="flex-none text-gray-400" />
                  <span className="min-w-0 flex-1">
                    <span className="mono block truncate hover:text-[var(--accent)]">{c.name}</span>
                    <span className="block truncate text-[10px] text-gray-400">{c.title}</span>
                  </span>
                </button>
                {c.b_version && (
                  <span title={`B版本 ${c.b_version}`}
                    className={String(c.b_version).toUpperCase().includes("B500")
                      ? "flex-none rounded bg-amber-50 px-1 text-[10px] font-medium text-amber-700"
                      : "flex-none rounded bg-gray-100 px-1 text-[10px] text-gray-500"}>
                    {c.b_version}
                  </span>
                )}
                <button onClick={() => onOpenCase && onOpenCase(c.name)} title="用例详情"
                  className="invisible flex-none rounded p-0.5 text-gray-400 hover:text-[var(--accent)] group-hover:visible">
                  <Info size={12} />
                </button>
              </div>
            ))}
          </div>
        )}
      </div>
    );
  }

  const total = cases.length;
  const selectedCount = selected.size;
  return (
    <div className="flex min-h-0 flex-col">
      <div className="relative mb-2">
        <Search size={13} className="absolute left-2.5 top-2.5 text-gray-400" />
        <input value={query} onChange={e => setQuery(e.target.value)}
          placeholder="搜索用例 / 目录 / 标签"
          className="w-full rounded-md border border-[var(--border)] py-1.5 pl-8 pr-2.5 text-[12px] outline-none focus:border-[var(--accent)]" />
      </div>
      <div className="mb-2 flex items-center gap-1">
        <select value={statusFilter} onChange={e => setStatusFilter(e.target.value)}
          title="按运行状态筛选"
          className="min-w-0 flex-1 rounded-md border border-[var(--border)] bg-white px-1.5 py-1 text-[11px] text-gray-600 outline-none focus:border-[var(--accent)]">
          <option value="all">状态：全部</option>
          <option value="passed">通过</option>
          <option value="failed">未通过</option>
          <option value="not_run">未运行</option>
        </select>
        <select value={versionFilter} onChange={e => setVersionFilter(e.target.value)}
          title="按 B 版本筛选"
          className="min-w-0 flex-1 rounded-md border border-[var(--border)] bg-white px-1.5 py-1 text-[11px] text-gray-600 outline-none focus:border-[var(--accent)]">
          <option value="all">版本：全部</option>
          {versions.map(v => <option key={v} value={v}>{v}</option>)}
          {versions.length > 0 && <option value="__none__">未设置版本</option>}
        </select>
      </div>
      <div className="mb-2 flex items-center gap-1.5">
        <Btn className="flex-1 !px-2 !py-1 !text-[12px]" onClick={() => {
          const all = selected.size === cases.length && cases.length > 0;
          setSelected(all ? new Set() : new Set(cases.map(c => c.name)));
        }}><CheckSquare size={12} /> {selected.size === cases.length && cases.length > 0 ? "取消全选" : "全选"}</Btn>
        <Btn variant="primary" className="flex-1 !px-2 !py-1 !text-[12px]"
          disabled={disabledRun || selectedCount === 0}
          onClick={() => onRunSelected([...selected])}>运行选中 ({selectedCount})</Btn>
      </div>
      {onUploadResults && (
        <div className="mb-2 flex items-center gap-1.5">
          <label className={`inline-flex flex-1 cursor-pointer items-center justify-center gap-1.5 rounded-md border border-[var(--border)] bg-white px-2.5 py-1 text-[12px] font-medium text-gray-700 hover:border-[var(--border-strong)] hover:bg-gray-50 ${exportBusy ? "pointer-events-none opacity-45" : ""}`}
            title="上传执行结果文件（CSV / JSON / Excel，含用例编号与结果列）">
            <input type="file" accept=".csv,.tsv,.json,.xlsx" className="hidden"
              onChange={(e) => { const f = e.target.files?.[0]; e.target.value = ""; if (f) onUploadResults(f); }} />
            {exportBusy ? "导入中…" : "上传执行结果"}
          </label>
        </div>
      )}
      {onBatchEdit && (
        <div className="mb-2 flex items-center gap-1.5">
          <Btn className="flex-1 !px-2 !py-1 !text-[12px]" disabled={selectedCount === 0}
            title="批量修改选中用例的 B 版本"
            onClick={() => onBatchEdit([...selected])}>批量改B版本 ({selectedCount})</Btn>
        </div>
      )}
      {onExport && (
        <div className="mb-2 flex items-center gap-1.5">
          <Btn className="flex-1 !px-2 !py-1 !text-[12px]" disabled={exportBusy}
            title={selectedCount ? "导出选中用例为表单 Excel" : "导出全部用例为表单 Excel"}
            onClick={() => onExport("excel", [...selected])}>{exportBusy ? "导出中…" : "导出 Excel"}</Btn>
          <Btn className="flex-1 !px-2 !py-1 !text-[12px]" disabled={exportBusy}
            title={selectedCount ? "导出选中用例为独立 Python 脚本" : "导出全部用例为独立 Python 脚本"}
            onClick={() => onExport("python", [...selected])}>{exportBusy ? "导出中…" : "导出 Python"}</Btn>
        </div>
      )}
      <div className="mb-1 flex items-center justify-between px-1 text-[11px] text-gray-400">
        <span>用例目录 · 共 {total} 个</span>
        <span>{selectedCount} 已选</span>
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto rounded-md border border-[var(--border)] p-1">
        {total === 0 && <div className="p-2 text-[12px] text-gray-400">没有匹配的用例</div>}
        {renderNode(view, 0, true)}
      </div>
    </div>
  );
}
