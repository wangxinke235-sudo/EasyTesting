import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Play, RefreshCw, Search, Square, CheckSquare, ListChecks, BookOpen, History, Server, Settings, AlertTriangle, Pencil } from "lucide-react";
import { api, downloadApi } from "./api";
import { Badge, Btn, Panel, SectionTitle } from "./ui";
import ChatPanel from "./components/ChatPanel";
import CaseDetail from "./components/CaseDetail";
import PatchPanel from "./components/PatchPanel";
import KnowledgeView from "./components/KnowledgeView";
import PlatformView from "./components/PlatformView";
import CaseTree from "./components/CaseTree";
import CaseDetailPage from "./components/CaseDetailPage";
import ProjectView from "./components/ProjectView";
import SettingsModal from "./components/SettingsModal";
import RunDialog from "./components/RunDialog";
import BatchBVersionDialog from "./components/BatchBVersionDialog";

export default function App() {
  const [health, setHealth] = useState(null);
  const [kbSummary, setKbSummary] = useState(null);
  const [cases, setCases] = useState([]);
  const [runs, setRuns] = useState([]);
  const [currentRunId, setCurrentRunId] = useState(null);
  const [runData, setRunData] = useState(null);
  const [events, setEvents] = useState([]);
  const [selectedCase, setSelectedCase] = useState(null);
  const [selectedCases, setSelectedCases] = useState(new Set());
  const [sim, setSim] = useState(true);
  const [caseSort, setCaseSort] = useState({ key: "name", dir: 1 });
  const [view, setView] = useState("runs");
  const [kbQuery, setKbQuery] = useState("");
  const [kbHits, setKbHits] = useState([]);
  const [llmStatus, setLlmStatus] = useState(null);
  const [environments, setEnvironments] = useState([]);
  const [activeEnvId, setActiveEnvId] = useState(null);
  const [projects, setProjects] = useState([]);
  const [activeProject, setActiveProject] = useState("");
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [caseDetailName, setCaseDetailName] = useState(null);
  const [exportMsg, setExportMsg] = useState("");
  const [exportBusy, setExportBusy] = useState(false);
  const esRef = useRef(null);
  const [canceling, setCanceling] = useState(false);
  const [cancelMsg, setCancelMsg] = useState("");
  const [runDialogNames, setRunDialogNames] = useState(null);
  const [starting, setStarting] = useState(false);
  const [batchBVersionNames, setBatchBVersionNames] = useState(null);
  const kbTimer = useRef(null);
  const [leftW, setLeftW] = useState(() => {
    const v = Number(localStorage.getItem("st_left_w") || 0);
    return v >= 160 ? v : 260;
  });
  const [rightW, setRightW] = useState(() => {
    const v = Number(localStorage.getItem("st_right_w") || 0);
    return v >= 200 ? v : 360;
  });
  const dragRef = useRef(null);
  const startDrag = useCallback((side) => (e) => {
    e.preventDefault();
    const startX = e.clientX;
    const startW = side === "left" ? leftW : rightW;
    const max = Math.max(240, window.innerWidth - (side === "left" ? rightW + 320 : leftW + 320));
    dragRef.current = { side, startX, startW, max };
    const onMove = (ev) => {
      const d = dragRef.current;
      if (!d) return;
      const delta = d.side === "left" ? ev.clientX - d.startX : d.startX - ev.clientX;
      const next = Math.min(d.max, Math.max(d.side === "left" ? 160 : 200, d.startW + delta));
      if (d.side === "left") setLeftW(next); else setRightW(next);
    };
    const onUp = () => {
      dragRef.current = null;
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
      setLeftW(w => { try { localStorage.setItem("st_left_w", String(w)); } catch {} return w; });
      setRightW(w => { try { localStorage.setItem("st_right_w", String(w)); } catch {} return w; });
    };
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
  }, [leftW, rightW]);
  const [sidebarSections, setSidebarSections] = useState(() => {
    try {
      const saved = JSON.parse(localStorage.getItem("st_sidebar_sections") || "{}");
      return { runs: !!saved.runs, cases: !!saved.cases, kb: !!saved.kb };
    } catch { return { runs: false, cases: false, kb: false }; }
  });
  const [showAllRuns, setShowAllRuns] = useState(false);
  const toggleSidebarSection = useCallback((key) => {
    setSidebarSections(prev => {
      const next = { ...prev, [key]: !prev[key] };
      try { localStorage.setItem("st_sidebar_sections", JSON.stringify(next)); } catch {}
      return next;
    });
  }, []);

  const exportCases = useCallback(async (format, names) => {
    if (exportBusy) return;
    setExportBusy(true);
    setExportMsg(format === "excel" ? "正在生成 Excel…" : "正在生成 Python 压缩包…");
    const qs = names && names.length ? `?cases=${encodeURIComponent(names.join(","))}` : "";
    try {
      if (format === "excel") {
        await downloadApi(`/api/export/excel${qs}`, "TestCase_Export.xlsx");
      } else {
        await downloadApi(`/api/export/python${qs}`, "cases_standalone.zip");
      }
      setExportMsg("导出成功");
    } catch (e) {
      setExportMsg("导出失败：" + e.message);
    } finally {
      setExportBusy(false);
    }
    setTimeout(() => setExportMsg(""), 4000);
  }, [exportBusy]);

  const loadMeta = useCallback(async () => {
    try { setHealth(await api("/api/health")); } catch {}
    try { setKbSummary((await api("/api/knowledge/summary")).knowledge || null); } catch {}
    try { setCases(await api("/api/cases")); } catch {}
    try { setLlmStatus((await api("/api/settings/llm")).llm || null); } catch {}
    try {
      const envRes = await api("/api/environments");
      setEnvironments(envRes.environments || []);
      setActiveEnvId(envRes.active_id || null);
    } catch {}
    try {
      const projRes = await api("/api/projects");
      setProjects(projRes.projects || []);
      setActiveProject(projRes.active || "");
    } catch {}
  }, []);

  const loadRuns = useCallback(async () => {
    try { setRuns((await api("/api/agent/runs")).runs || []); } catch {}
  }, []);

  const closeStream = useCallback(() => {
    if (esRef.current) { esRef.current.close(); esRef.current = null; }
  }, []);

  const openRun = useCallback(async (runId, focusCase = null) => {
    closeStream();
    setCurrentRunId(runId);
    setCanceling(false);
    setCancelMsg("");
    setSelectedCase(focusCase || null);
    setCaseDetailName(null);
    setView("runs");
    const data = await api(`/api/agent/runs/${encodeURIComponent(runId)}`);
    setRunData(data);
    setEvents((data.events || []).slice().sort((a, b) => a.seq - b.seq));
    if (!data.run.finished_at) {
      const es = new EventSource(`/api/agent/runs/${encodeURIComponent(runId)}/stream`);
      es.addEventListener("agent", (e) => {
        try {
          const ev = JSON.parse(e.data);
          setEvents(prev => prev.some(x => x.seq === ev.seq) ? prev : [...prev, ev].sort((a, b) => a.seq - b.seq));
        } catch {}
      });
      es.addEventListener("done", async () => {
        closeStream();
        try {
          const fresh = await api(`/api/agent/runs/${encodeURIComponent(runId)}`);
          setRunData(fresh);
          setEvents((fresh.events || []).slice().sort((a, b) => a.seq - b.seq));
          loadRuns();
          try { setCases(await api("/api/cases")); } catch {}
        } catch {}
      });
      esRef.current = es;
    }
    loadRuns();
  }, [closeStream, loadRuns]);

  const [tagFilter, setTagFilter] = useState("");
  const [editingNotes, setEditingNotes] = useState(null);
  const [notesInput, setNotesInput] = useState({ note: "", tags: "" });
  const updateRunNotes = useCallback(async (runId, payload) => {
    try {
      const res = await api(`/api/agent/runs/${encodeURIComponent(runId)}`, {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      setRuns(prev => prev.map(r => r.run_id === runId ? { ...r, ...res.run } : r));
      setRunData(prev => (prev && prev.run?.run_id === runId ? { ...prev, run: { ...prev.run, ...res.run } } : prev));
      setEditingNotes(null);
      return true;
    } catch (e) {
      alert("保存备注失败：" + e.message);
      return false;
    }
  }, []);
  const allTags = useMemo(() => {
    const set = new Set();
    for (const r of runs) for (const t of (r.tags || [])) set.add(t);
    return [...set].sort();
  }, [runs]);
  const filteredRuns = useMemo(() => (
    tagFilter ? runs.filter(r => (r.tags || []).includes(tagFilter)) : runs
  ), [runs, tagFilter]);

  useEffect(() => {
    loadMeta();
    loadRuns();
    return () => closeStream();
  }, [loadMeta, loadRuns, closeStream]);

  // Live refresh of case details while a run is active
  useEffect(() => {
    if (!currentRunId || !runData || runData.run.finished_at) return;
    const t = setInterval(async () => {
      try {
        const fresh = await api(`/api/agent/runs/${encodeURIComponent(currentRunId)}`);
        setRunData(fresh);
        setEvents((fresh.events || []).slice().sort((a, b) => a.seq - b.seq));
        if (fresh.run.finished_at) {
          closeStream();
          loadRuns();
          try { setCases(await api("/api/cases")); } catch {}
        }
      } catch {}
    }, 1500);
    return () => clearInterval(t);
  }, [currentRunId, runData, closeStream, loadRuns]);

  useEffect(() => {
    // refresh run list periodically when idle
    const t = setInterval(() => { if (!esRef.current) loadRuns(); }, 5000);
    return () => clearInterval(t);
  }, [loadRuns]);

  useEffect(() => {
    clearTimeout(kbTimer.current);
    kbTimer.current = setTimeout(async () => {
      const q = kbQuery.trim();
      if (!q) { setKbHits([]); return; }
      try { setKbHits((await api(`/api/knowledge/search?q=${encodeURIComponent(q)}`)).hits || []); }
      catch {}
    }, 250);
  }, [kbQuery]);

  async function switchProject(name) {
    if (!name || name === activeProject) return;
    closeStream();
    try {
      const res = await api("/api/projects/active", {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name }),
      });
      setProjects(res.projects || []);
      setActiveProject(res.active || name);
      setCurrentRunId(null);
      setRunData(null);
      setEvents([]);
      setSelectedCase(null);
      setSelectedCases(new Set());
      setCaseDetailName(null);
      setKbQuery("");
      setKbHits([]);
      setLlmStatus(null);
      await loadMeta();
      await loadRuns();
    } catch (e) { alert("切换项目失败：" + e.message); }
  }

  async function startRun(names, opts = {}) {
    if (runData && !runData.run.finished_at) { alert("当前运行尚未结束"); return; }
    const body = {};
    if (opts.sim || (!opts.environment_id && !environments.find(e => e.id === activeEnvId))) {
      body.sim = true;
    } else if (opts.environment_id || activeEnvId) {
      body.environment_id = opts.environment_id || activeEnvId;
    }
    if (opts.prefix) body.prefix = opts.prefix;
    if (names && names.length) body.cases = names;
    try {
      const res = await api("/api/agent/run", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      setView("runs");
      await loadRuns();
      await openRun(res.run_id);
      return true;
    } catch (e) { alert("启动失败：" + e.message); return false; }
  }

  function requestRun(names) {
    if (runData && !runData.run.finished_at) { alert("当前运行尚未结束"); return; }
    if (!names || names.length === 0) return;
    setRunDialogNames(names);
  }

  async function confirmRun(payload) {
    setStarting(true);
    try {
      const ok = await startRun(payload.cases, payload);
      if (ok) setRunDialogNames(null);
    } finally {
      setStarting(false);
    }
  }

  async function cancelRun() {
    if (!currentRunId || canceling) return;
    setCanceling(true);
    setCancelMsg("正在请求取消，当前用例会继续执行完，随后停止运行…");
    try {
      await api(`/api/agent/runs/${encodeURIComponent(currentRunId)}/cancel`, { method: "POST" });
      setCancelMsg("已发送取消请求，当前用例结束后停止；正在等待结束状态…");
    } catch (e) {
      setCanceling(false);
      setCancelMsg("取消失败：" + e.message);
    }
  }

  const run = runData?.run;
  const runCases = runData?.cases || [];
  const patches = runData?.patches || [];
  const patchFileCount = patches.reduce((n, p) => n + (p.files?.length || 0), 0);
  const restoreFailed = patches.filter(p => !p.restored);
  const vcsViolations = events.filter(ev => ev.kind === "vcs_violation");
  const total = run?.meta?.cases?.length ?? runCases.length;
  const done = runCases.filter(c => c.status && !["running", "pending"].includes(c.status)).length;
  const passed = runCases.filter(c => c.status === "passed").length;
  const failed = runCases.filter(c => c.status && !["passed", "running", "pending", "error"].includes(c.status)).length
    + runCases.filter(c => c.status === "error").length;
  const pct = total ? Math.round(done / total * 100) : 0;

  const sortValue = (c, key) => {
    if (key === "name") return c.case_name || "";
    if (key === "status") return c.status || "";
    if (key === "duration") return c.duration_s == null ? -1 : Number(c.duration_s);
    if (key === "checks") {
      const ck = c.checks || {};
      return (ck.passed ?? 0) / Math.max(1, ck.total ?? 0);
    }
    return 0;
  };
  const toggleSort = (key) => setCaseSort(prev =>
    prev.key === key ? { key, dir: -prev.dir } : { key, dir: 1 });
  const sortedCases = useMemo(() => {
    if (!caseSort.key) return runCases;
    return [...runCases].sort((a, b) => {
      const av = sortValue(a, caseSort.key);
      const bv = sortValue(b, caseSort.key);
      const cmp = typeof av === "number" ? av - bv : String(av).localeCompare(String(bv));
      return cmp * caseSort.dir || String(a.case_name).localeCompare(String(b.case_name));
    });
  }, [runCases, caseSort]);

  // Keep selected case object synced with fresh runData
  const activeCase = useMemo(
    () => runCases.find(c => c.case_name === selectedCase) || null,
    [runCases, selectedCase]);

  return (
    <div className="flex h-full flex-col">
      {/* Top bar */}
      <header className="flex h-[48px] flex-none items-center gap-3 border-b border-[var(--border)] bg-white px-4">
        <div className="flex items-center gap-2">
          <div className="flex h-6 w-6 items-center justify-center rounded-md bg-[var(--accent)] text-white">
            <ListChecks size={14} />
          </div>
          <h1 className="text-[14px] font-semibold tracking-tight">SwarmTest 工作台</h1>
        </div>
        {projects.length > 0 && activeProject && (
          <select value={activeProject} onChange={(e) => switchProject(e.target.value)}
            title="当前项目"
            className="rounded-md border border-[var(--border)] bg-white px-2 py-1 text-[12px] text-gray-700 outline-none focus:border-[var(--accent)]">
            {projects.map(p => (
              <option key={p.name} value={p.name}>{p.name}</option>
            ))}
          </select>
        )}
        {activeEnvId && environments.length > 0 && (
          <Badge tone="accent" dot title="当前测试环境">
            {environments.find(e => e.id === activeEnvId)?.name || activeEnvId}
          </Badge>
        )}
        {health?.dut_id && <Badge tone="neutral">{health.dut_id}</Badge>}
        <div className="flex-1" />
        {run && (
          <div className="flex items-center gap-2 text-[12px] text-gray-500">
            <span className="inline-flex items-center gap-1"><span className="h-1.5 w-1.5 rounded-full bg-emerald-500" />通过 {passed}</span>
            <span className="inline-flex items-center gap-1"><span className="h-1.5 w-1.5 rounded-full bg-red-500" />失败 {failed}</span>
          </div>
        )}
        <span className="text-[12px] text-gray-400">
          {kbSummary ? `知识库：${kbSummary.project} · 地址 ${kbSummary.addresses} · 寄存器 ${kbSummary.registers} · 文档 ${kbSummary.docs.length}` : "知识库：未配置"}
        </span>
      </header>

      <div className="flex min-h-0 flex-1">
      {/* Left sidebar */}
      <aside style={{ width: leftW }} className="flex min-h-0 flex-none flex-col overflow-hidden border-r border-[var(--border)] bg-white p-3">
        <div className="min-h-0 flex-1 overflow-y-auto">
        <div className="mb-2 flex items-center gap-1 rounded-lg bg-gray-100 p-1">
          {[
            ["runs", "运行", History],
            ["kb", "知识库", BookOpen],
            ["platform", "平台", Server],
            ["project", "项目", Settings],
          ].map(([id, label, Icon]) => (
            <button key={id} onClick={() => setView(id)}
              className={`flex flex-1 items-center justify-center gap-1 rounded-md px-1.5 py-1 text-[12px] font-medium ${
                view === id ? "bg-white text-[var(--accent)] shadow-sm" : "text-gray-500"}`}>
              <Icon size={13} /> {label}
            </button>
          ))}
        </div>

        <SectionTitle collapsible collapsed={sidebarSections.runs} onToggle={() => toggleSidebarSection("runs")}
          count={filteredRuns.length}
          right={<button onClick={loadRuns} className="text-gray-400 hover:text-[var(--accent)]" title="刷新"><RefreshCw size={12} /></button>}>
          运行记录
        </SectionTitle>
        {!sidebarSections.runs && (
          <div className="mb-4 space-y-1.5">
            {allTags.length > 0 && (
              <select value={tagFilter} onChange={(e) => setTagFilter(e.target.value)}
                title="按标签筛选运行记录"
                className="w-full rounded-md border border-[var(--border)] bg-white px-2 py-1 text-[11px] text-gray-600 outline-none focus:border-[var(--accent)]">
                <option value="">全部标签</option>
                {allTags.map(t => <option key={t} value={t}>{t}</option>)}
              </select>
            )}
            {filteredRuns.length === 0 && <div className="text-[12px] text-gray-400">{tagFilter ? "无匹配标签的运行记录" : "暂无运行记录"}</div>}
            {(showAllRuns ? filteredRuns : filteredRuns.slice(0, 6)).map(r => (
              <button key={r.run_id} onClick={() => openRun(r.run_id)}
                className={`block w-full rounded-lg border px-2.5 py-2 text-left transition-colors ${
                  currentRunId === r.run_id ? "border-[var(--accent)] bg-[var(--accent-soft)]" : "border-[var(--border)] bg-white hover:border-red-300"}`}>
                <div className="mono truncate text-[11px] text-gray-500">{r.run_id}</div>
                <div className="mt-1 flex flex-wrap items-center gap-1.5">
                  <Badge tone={r.status} dot>{r.status}</Badge>
                  {r.verdict && <Badge tone={r.verdict === "pass" ? "pass" : "fail"}>{r.verdict}</Badge>}
                  {(r.tags || []).map(t => <Badge key={t} tone="accent">{t}</Badge>)}
                </div>
                {r.note && <div className="mt-1 truncate text-[11px] text-gray-500" title={r.note}>{r.note}</div>}
                <div className="mono mt-1 text-[10px] text-gray-400">{r.started_at || ""}</div>
              </button>
            ))}
            {filteredRuns.length > 6 && (
              <button onClick={() => setShowAllRuns(v => !v)}
                className="w-full rounded-md border border-dashed border-[var(--border)] px-2 py-1 text-[11px] text-gray-500 hover:text-[var(--accent)]">
                {showAllRuns ? "收起，仅显示最近 6 条" : `显示全部 ${runs.length} 条`}
              </button>
            )}
          </div>
        )}

        <SectionTitle collapsible collapsed={sidebarSections.cases} onToggle={() => toggleSidebarSection("cases")}
          count={cases.length}
          right={exportMsg ? <span className={`text-[11px] ${exportMsg.startsWith("导出失败") ? "text-red-500" : "text-[var(--accent)]"}`}>{exportMsg}</span> : null}>
          用例与执行
        </SectionTitle>
        {!sidebarSections.cases && (
          <>
        {activeEnvId ? (
          <div className="mb-2 truncate text-[11px] text-gray-500" title="运行将使用当前环境配置">
            环境：<strong className="text-gray-700">{environments.find(e => e.id === activeEnvId)?.name || activeEnvId}</strong>
          </div>
        ) : (
          <label className="mb-2 flex items-center gap-1.5 text-[12px] text-gray-600">
            <input type="checkbox" checked={sim} onChange={(e) => setSim(e.target.checked)} /> 模拟器
          </label>
        )}
        <div className="mb-4 min-h-[260px] flex-1">
          <CaseTree
            cases={cases}
            selected={selectedCases}
            setSelected={setSelectedCases}
            disabledRun={!!(runData && !runData.run.finished_at)}
            onRunSelected={(names) => requestRun(names)}
            onOpenCase={(name) => { setCaseDetailName(name); setView("runs"); }}
            onExport={exportCases}
            exportBusy={exportBusy}
            onBatchEdit={(names) => setBatchBVersionNames(names)}
          />
        </div>
          </>
        )}

        <SectionTitle collapsible collapsed={sidebarSections.kb} onToggle={() => toggleSidebarSection("kb")}>
          知识库检索
        </SectionTitle>
        {!sidebarSections.kb && (
          <>
        <div className="relative">
          <Search size={13} className="absolute left-2.5 top-2.5 text-gray-400" />
          <input value={kbQuery} onChange={(e) => setKbQuery(e.target.value)}
            placeholder="寄存器 / 地址 / 模块名"
            className="w-full rounded-md border border-[var(--border)] py-1.5 pl-8 pr-2.5 text-[12px] outline-none focus:border-[var(--accent)]" />
        </div>
        <div className="mt-2 space-y-1">
          {kbHits.map((h, i) => (
            <div key={i} className="rounded-md border border-[var(--border)] px-2 py-1.5 text-[11px]">
              <span className="mono mr-1.5 text-[var(--accent)]">{h.kind || ""}</span>
              <span className="mono">{h.name || h.snippet || ""}</span>
              {h.base && <div className="mono mt-0.5 text-gray-400">base={h.base}{h.offset ? ` offset=${h.offset}` : ""}</div>}
            </div>
          ))}
        </div>
          </>
        )}
        </div>
      </aside>
      <div onMouseDown={startDrag("left")} title="拖拽调整侧栏宽度"
           className="w-1.5 flex-none cursor-col-resize bg-transparent hover:bg-[var(--accent-soft)]" />

      {/* Main canvas */}
      <main className={`min-h-0 min-w-0 flex-1 bg-[#fbfafa] p-4 ${view === "kb" || (view === "runs" && caseDetailName) ? "flex flex-col overflow-hidden" : "overflow-y-auto"}`}>
        {view === "platform" ? (
          <PlatformView key={activeProject} onActiveChange={() => loadMeta()} />
        ) : view === "project" ? (
          <ProjectView key={activeProject} />
        ) : view === "kb" ? <KnowledgeView key={activeProject} /> : caseDetailName ? (
          <CaseDetailPage
            key={activeProject}
            caseName={caseDetailName}
            onBack={() => setCaseDetailName(null)}
            onRunCase={(name) => requestRun([name])}
            onOpenRun={(runId, focusCase) => openRun(runId, focusCase)}
            onCaseUpdated={async () => { try { setCases(await api("/api/cases")); } catch {} }}
            onResultUploaded={async (runId) => {
              try { setCases(await api("/api/cases")); } catch {}
              await loadRuns();
              if (runId) await openRun(runId, caseDetailName);
            }}
          />
        ) : (
          <>
            {!run && (
              <Panel className="p-5 text-center text-[13px] text-gray-400">
                从左侧选择一次运行，或启动新运行。
              </Panel>
            )}
            {run && (
              <>
                <Panel className="mb-3 p-4">
                  <div className="mb-3 flex flex-wrap items-center gap-2">
                    <Badge tone={run.status} dot>{run.status}</Badge>
                    {run.verdict && <Badge tone={run.verdict}>{run.verdict}</Badge>}
                    {patches.length > 0 && (
                      <Badge tone={restoreFailed.length ? "fail" : "pass"} dot>
                        代码修改 {patchFileCount} 个文件 · {restoreFailed.length ? `恢复失败 ${restoreFailed.length}` : "已全部还原"}
                      </Badge>
                    )}
                    {vcsViolations.length > 0 && (
                      <Badge tone="fail" dot>VCS 异常 {vcsViolations.length}</Badge>
                    )}
                    <span className="mono text-[12px] text-gray-500">{run.run_id}</span>
                    <div className="flex-1" />
                    {!run.finished_at && <Btn onClick={cancelRun} disabled={canceling}><Square size={12} /> {canceling ? "取消中…" : "取消运行"}</Btn>}
                    {!run.finished_at && cancelMsg && (
                      <span className="text-[11px] text-gray-500">{cancelMsg}</span>
                    )}
                  </div>
                  {(restoreFailed.length > 0 || vcsViolations.length > 0) && (
                    <div className="mb-3 flex items-start gap-2 rounded-md border border-red-200 bg-red-50 px-3 py-2 text-[12px] text-red-700">
                      <AlertTriangle size={14} className="mt-0.5 flex-none" />
                      <div className="space-y-1">
                        {restoreFailed.map(p => (
                          <div key={p.patch_id} className="break-all">
                            用例 <span className="mono">{p.case_name}</span> 现场恢复失败：{p.restore_error || "存在未恢复的修改"}；补丁备份：
                            <span className="mono"> runs/{run.run_id}/patches/{p.patch_file || `${p.patch_id}.patch`}</span>
                          </div>
                        ))}
                        {vcsViolations.map(ev => (
                          <div key={`vcs-${ev.seq}`} className="break-all">
                            检测到禁止的 VCS 状态变化：<span className="mono">{ev.detail || ""}</span>
                          </div>
                        ))}
                      </div>
                    </div>
                  )}
                  <div className="grid grid-cols-[96px_1fr] gap-x-3 gap-y-1 text-[13px]">
                    <div className="text-gray-400">开始时间</div><div className="mono text-[12px]">{run.started_at || ""}</div>
                    <div className="text-gray-400">结束时间</div><div className="mono text-[12px]">{run.finished_at || "进行中…"}</div>
                    <div className="text-gray-400">进度</div>
                    <div>{done}/{total}（通过 {passed}，失败 {failed}） <span className="text-gray-400">{pct}%</span></div>
                    <div className="text-gray-400">设备</div><div>{run.meta?.dut_id || "-"}</div>
                    <div className="text-gray-400">知识库</div>
                    <div>{run.meta?.knowledge ? `${run.meta.knowledge.project}（${run.meta.knowledge.addresses} 地址 / ${run.meta.knowledge.registers} 寄存器）` : "未配置"}</div>
                    <div className="text-gray-400">AI 诊断</div>
                    <div>{run.meta?.llm ? `${run.meta.llm.model}（${run.meta.llm.tool_loop ? "工具循环" : "单次推理"}）` : "未启用（规则 + 探针）"}</div>
                    {run.meta?.faults && (
                      <>
                        <div className="text-gray-400">故障注入</div>
                        <div className="mono text-[12px]">{run.meta.faults.map(f => `${f.kind} ${f.offset || ""}${f.bit !== undefined ? " bit" + f.bit : ""}`).join("; ")}</div>
                      </>
                    )}
                  </div>
                  {editingNotes === run.run_id ? (
                    <div className="mt-3 space-y-2 rounded-md border border-[var(--border)] bg-gray-50 p-3">
                      <div className="grid grid-cols-[72px_1fr] items-center gap-2 text-[12px]">
                        <div className="text-gray-400">备注</div>
                        <input value={notesInput.note}
                          onChange={(e) => setNotesInput(p => ({ ...p, note: e.target.value }))}
                          placeholder="填写本次运行备注（如：固件版本、环境说明等）"
                          className="rounded border border-[var(--border)] bg-white px-2 py-1 text-[12px] outline-none focus:border-[var(--accent)]" />
                        <div className="text-gray-400">标签</div>
                        <input value={notesInput.tags}
                          onChange={(e) => setNotesInput(p => ({ ...p, tags: e.target.value }))}
                          placeholder="多个标签用逗号分隔，如：B500, 回归"
                          className="rounded border border-[var(--border)] bg-white px-2 py-1 text-[12px] outline-none focus:border-[var(--accent)]" />
                      </div>
                      <div className="flex justify-end gap-2">
                        <Btn className="!px-2 !py-1 !text-[12px]" onClick={() => setEditingNotes(null)}>取消</Btn>
                        <Btn variant="primary" className="!px-2 !py-1 !text-[12px]"
                          onClick={() => updateRunNotes(run.run_id, {
                            note: notesInput.note.trim(),
                            tags: notesInput.tags.split(/[,，]/).map(t => t.trim()).filter(Boolean),
                          })}>保存</Btn>
                      </div>
                    </div>
                  ) : (
                    <div className="mt-3 flex flex-wrap items-start gap-2 text-[12px]">
                      <span className="text-gray-400">备注</span>
                      <span className="min-w-0 flex-1 whitespace-pre-wrap break-words text-gray-700">
                        {run.note || <span className="text-gray-400">-</span>}
                      </span>
                      <span className="flex flex-wrap items-center gap-1">
                        {(run.tags || []).map(t => <Badge key={t} tone="accent">{t}</Badge>)}
                      </span>
                      <Btn className="!px-2 !py-0.5 !text-[11px]"
                        onClick={() => { setNotesInput({ note: run.note || "", tags: (run.tags || []).join(", ") }); setEditingNotes(run.run_id); }}>
                        <Pencil size={11} /> 编辑备注/标签
                      </Btn>
                    </div>
                  )}
                  <div className="mt-3 h-1.5 overflow-hidden rounded-full bg-gray-100">
                    <div className={`h-full rounded-full transition-all ${failed ? "bg-[var(--err)]" : "bg-[var(--accent)]"}`}
                         style={{ width: `${pct}%` }} />
                  </div>
                </Panel>

                {patches.length > 0 && (
                  <Panel className="mb-3 p-4">
                    <SectionTitle>
                      代码修改备份{restoreFailed.length === 0 ? "（已全部还原）" : "（存在恢复异常）"}
                    </SectionTitle>
                    <PatchPanel runId={run.run_id} patches={patches} />
                  </Panel>
                )}

                {run.final_analysis && (
                  <Panel className="mb-3 border-l-4 border-l-[var(--accent)] p-4">
                    <SectionTitle>最终分析</SectionTitle>
                    <pre className="mono whitespace-pre-wrap break-words text-[12px] leading-5">{run.final_analysis}</pre>
                  </Panel>
                )}

                {runCases.length > 0 && (
                  <Panel className="mb-3 overflow-hidden">
                    <div className="grid grid-cols-[28px_1fr_90px_70px_70px] gap-2 border-b border-[var(--border)] bg-gray-50 px-3 py-1.5 text-[11px] font-medium text-gray-400">
                      <div>#</div>
                      {[["name", "用例"], ["status", "状态"], ["duration", "耗时"], ["checks", "检查点"]].map(([key, label]) => (
                        <button key={key} type="button" onClick={() => toggleSort(key)}
                          title="点击排序"
                          className={`flex items-center gap-0.5 text-left hover:text-gray-700 ${["status", "duration", "checks"].includes(key) ? "justify-start" : ""} ${caseSort.key === key ? "text-[var(--accent)]" : ""}`}>
                          {label}
                          <span className="text-[9px]">{caseSort.key === key ? (caseSort.dir > 0 ? "▲" : "▼") : "↕"}</span>
                        </button>
                      ))}
                    </div>
                    <div className="max-h-[240px] overflow-y-auto">
                    {sortedCases.map((c, i) => {
                      const ck = c.checks || {};
                      return (
                        <button key={c.case_name}
                          onClick={() => setSelectedCase(c.case_name)}
                          className={`grid w-full grid-cols-[28px_1fr_90px_70px_70px] items-center gap-2 border-b border-[var(--border)] px-3 py-2 text-left text-[12px] last:border-0 ${
                            selectedCase === c.case_name ? "bg-[var(--accent-soft)]" : "hover:bg-gray-50"}`}>
                          <div className="mono text-gray-400">{i + 1}</div>
                          <div className="min-w-0">
                            <div className="mono truncate font-medium">{c.case_name}</div>
                            <div className="truncate text-[11px] text-gray-400">{c.diagnosis?.summary || ""}</div>
                          </div>
                          <div><Badge tone={c.status} dot>{c.status}</Badge></div>
                          <div className="mono text-gray-500">{c.duration_s != null ? `${Number(c.duration_s).toFixed(2)}s` : "-"}</div>
                          <div className="mono text-gray-500">{ck.passed ?? 0}/{ck.total ?? 0}</div>
                        </button>
                      );
                    })}
                    </div>
                  </Panel>
                )}

                {activeCase && <CaseDetail run={run} caseData={activeCase} patches={patches} />}

                {events.length > 0 && (
                  <Panel className="p-4">
                    <SectionTitle>执行与定位时间线</SectionTitle>
                    <div className="relative ml-1 border-l border-[var(--border)] pl-4">
                      {events.map(ev => {
                        const bad = ["case_fail", "case_error", "diagnosis_result", "restore_error", "vcs_violation", "patch_persist_error", "code_edit_denied"].includes(ev.kind);
                        const good = ["case_pass", "run_finish", "restore_done"].includes(ev.kind);
                        const accent = ["llm", "tool_call", "probe", "diagnosis_start", "patch_captured", "stale_recovery", "code_edit", "code_edit_summary"].includes(ev.kind);
                        const patchBadge = {
                          guard_snapshot: ["neutral", "现场快照"],
                          patch_captured: ["accent", "代码修改"],
                          code_edit: ["accent", "定位修改"],
                          code_edit_summary: ["accent", "修改汇总"],
                          code_edit_denied: ["fail", "修改被拒"],
                          edit_skipped: ["warn", "修改未启用"],
                          restore_done: ["pass", "已恢复"],
                          restore_error: ["fail", "恢复异常"],
                          vcs_violation: ["fail", "VCS 异常"],
                          stale_recovery: ["warn", "旧现场恢复"],
                          patch_persist_error: ["fail", "备份失败"],
                        }[ev.kind];
                        return (
                          <div key={ev.seq} className="relative pb-3 last:pb-0">
                            <span className={`absolute -left-[21px] top-1.5 h-2 w-2 rounded-full ring-2 ring-white ${
                              bad ? "bg-[var(--err)]" : good ? "bg-emerald-500" : accent ? "bg-[var(--accent)]" : "bg-gray-300"}`} />
                            <div className="flex flex-wrap items-baseline gap-2 text-[13px]">
                              <span className="mono text-[10px] text-gray-400">#{ev.seq} {String(ev.ts || "").slice(11, 19)}</span>
                              {patchBadge && <Badge tone={patchBadge[0]}>{patchBadge[1]}</Badge>}
                              <span className="font-medium">{ev.title || ""}</span>
                            </div>
                            {ev.detail && (
                              <div className="mono mt-0.5 whitespace-pre-wrap break-words text-[11px] leading-5 text-gray-500">
                                {String(ev.detail).slice(0, 1500)}
                              </div>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  </Panel>
                )}
              </>
            )}
          </>
        )}
      </main>

      {/* Right chat panel */}
      <div onMouseDown={startDrag("right")} title="拖拽调整对话栏宽度"
           className="w-1.5 flex-none cursor-col-resize bg-transparent hover:bg-[var(--accent-soft)]" />
      <ChatPanel
        width={rightW}
        llmStatus={llmStatus}
        onOpenSettings={() => setSettingsOpen(true)}
        onRunStarted={async (runId) => { await loadRuns(); await openRun(runId); }}
      />
      </div>

      <BatchBVersionDialog
        names={batchBVersionNames}
        cases={cases}
        onClose={() => setBatchBVersionNames(null)}
        onSaved={async (updatedCases) => {
          if (updatedCases && updatedCases.length) setCases(updatedCases);
          else { try { setCases(await api("/api/cases")); } catch {} }
        }}
      />
      <SettingsModal
        open={settingsOpen}
        onClose={() => setSettingsOpen(false)}
        llmStatus={llmStatus}
        onSaved={async () => { try { setLlmStatus((await api("/api/settings/llm")).llm || null); } catch {} }}
      />
      <RunDialog
        open={!!runDialogNames}
        names={runDialogNames || []}
        cases={cases}
        environments={environments}
        defaultEnvId={activeEnvId}
        defaultSim={sim}
        busy={starting}
        onClose={() => { if (!starting) setRunDialogNames(null); }}
        onConfirm={confirmRun}
      />
    </div>
  );
}
