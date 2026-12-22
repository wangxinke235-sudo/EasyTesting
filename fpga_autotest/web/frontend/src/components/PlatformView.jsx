import React, { useEffect, useMemo, useState } from "react";
import { Server, Plus, Copy, Trash2, ChevronRight, CheckCircle2, AlertCircle, Activity, Save, X } from "lucide-react";
import { api } from "../api";
import { Badge, Btn, Panel, SectionTitle } from "../ui";

const EMPTY_FORM = {
  name: "",
  description: "",
  tags: "",
  status: "unknown",
  dut: { dut_id: "", board_id: "", serial_no: "", hardware_rev: "" },
  endpoints: [{
    id: "ipu", role: "ipu", label: "IPU 控制台", protocol: "telnet",
    host: "127.0.0.1", port: 2323, prompt: "Huawei LiteOS #",
    auth: { username: "", password: "" }, read_timeout: 0.3, hang_timeout: 30, enabled: true, tags: [],
  }],
  role_bindings: {},
  firmware: {},
  sim: { autostart: true, port: 0 },
  ftp: {},
  run_policy: { timeout_s: 0, retries: 0, auto_diagnose: true, tags: [] },
  llm: { base_url: "", model: "", api_key: "", enabled: true },
};

function toForm(env) {
  return {
    name: env.name || "",
    description: env.description || "",
    tags: (env.tags || []).join(", "),
    status: env.status || "unknown",
    dut: { dut_id: "", board_id: "", serial_no: "", hardware_rev: "", ...(env.dut || {}) },
    endpoints: (env.endpoints && env.endpoints.length) ? env.endpoints.map(ep => ({
      ...ep,
      auth: { username: "", password: "", ...(ep.auth || {}) },
      timeout: ep.timeout || {},
    })) : (env.targets && Object.keys(env.targets).length
      ? Object.entries(env.targets).map(([name, tc]) => ({
          id: name, role: name, label: name, protocol: tc.protocol || "telnet",
          host: tc.conn?.host || "127.0.0.1", port: tc.conn?.port || 2323,
          prompt: tc.idle_resp || "", auth: { username: "", password: "" },
          read_timeout: tc.read_timeout ?? 0.3, hang_timeout: tc.hang_timeout ?? 30,
          enabled: true, tags: [],
        }))
      : JSON.parse(JSON.stringify(EMPTY_FORM.endpoints))),
    role_bindings: env.role_bindings || {},
    firmware: env.firmware || {},
    sim: { autostart: true, port: 0, ...(env.sim || {}) },
    ftp: env.ftp || {},
    run_policy: { timeout_s: 0, retries: 0, auto_diagnose: true, tags: [], ...(env.run_policy || {}) },
    llm: { base_url: "", model: "", api_key: "", enabled: true, ...(env.llm || {}) },
  };
}

export default function PlatformView({ onActiveChange }) {
  const [envs, setEnvs] = useState([]);
  const [activeId, setActiveId] = useState(null);
  const [project, setProject] = useState("");
  const [selectedId, setSelectedId] = useState(null);
  const [form, setForm] = useState(null);
  const [checking, setChecking] = useState(false);
  const [checkResult, setCheckResult] = useState(null);
  const [msg, setMsg] = useState("");
  const [creating, setCreating] = useState(false);

  async function load(selectId) {
    try {
      const res = await api("/api/environments");
      setEnvs(res.environments || []);
      setActiveId(res.active_id);
      setProject(res.project || "");
      const target = selectId || selectedId || res.active_id || (res.environments || [])[0]?.id;
      if (target) {
        const one = res.environments.find(e => e.id === target);
        if (one) { setSelectedId(one.id); setForm(toForm(one)); }
      }
    } catch (e) { setMsg("加载失败：" + e.message); }
  }

  useEffect(() => { load(); }, []);

  function selectEnv(env) {
    setSelectedId(env.id);
    setForm(toForm(env));
    setCheckResult(null);
    setMsg("");
    setCreating(false);
  }

  function startCreate() {
    setCreating(true);
    setSelectedId(null);
    setForm(JSON.parse(JSON.stringify(EMPTY_FORM)));
    setCheckResult(null);
    setMsg("");
  }

  async function save() {
    if (!form) return;
    const payload = {
      name: form.name.trim() || "新环境",
      description: form.description,
      tags: form.tags,
      status: form.status,
      dut: form.dut,
      endpoints: form.endpoints,
      role_bindings: form.role_bindings || {},
      firmware: form.firmware,
      sim: form.sim,
      ftp: form.ftp,
      run_policy: form.run_policy,
      llm: { ...form.llm, ...(form.llm.api_key ? {} : { api_key: "" }) },
    };
    try {
      if (creating || !selectedId) {
        const res = await api("/api/environments", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        setCreating(false);
        await load(res.environment.id);
        setMsg("已创建环境");
      } else {
        const res = await api(`/api/environments/${encodeURIComponent(selectedId)}`, {
          method: "PUT", headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        await load(res.environment.id);
        setMsg("已保存");
      }
      onActiveChange && onActiveChange();
    } catch (e) { setMsg("保存失败：" + e.message); }
  }

  async function activate(id) {
    try {
      await api(`/api/environments/${encodeURIComponent(id)}/activate`, { method: "POST" });
      await load(id);
      setMsg("已设为当前环境");
      onActiveChange && onActiveChange();
    } catch (e) { setMsg("切换失败：" + e.message); }
  }

  async function duplicate(id) {
    try {
      const res = await api(`/api/environments/${encodeURIComponent(id)}/duplicate`, { method: "POST" });
      await load(res.environment.id);
      setMsg("已复制环境");
    } catch (e) { setMsg("复制失败：" + e.message); }
  }

  async function remove(id) {
    if (!confirm("确定删除该环境？")) return;
    try {
      await api(`/api/environments/${encodeURIComponent(id)}/delete`, { method: "POST" });
      setSelectedId(null);
      setForm(null);
      await load();
      onActiveChange && onActiveChange();
    } catch (e) { setMsg("删除失败：" + e.message); }
  }

  async function check(id) {
    setChecking(true);
    setCheckResult(null);
    try {
      const res = await api(`/api/environments/${encodeURIComponent(id)}/check`, { method: "POST" });
      setCheckResult(res);
      await load(id);
    } catch (e) { setCheckResult({ ok: false, error: e.message }); }
    finally { setChecking(false); }
  }

  const setDut = (k, v) => setForm(f => ({ ...f, dut: { ...f.dut, [k]: v } }));
  const updateEndpoint = (idx, patch) => setForm(f => {
    const endpoints = [...(f.endpoints || [])];
    endpoints[idx] = { ...endpoints[idx], ...patch };
    return { ...f, endpoints };
  });
  const addEndpoint = () => setForm(f => {
    const endpoints = [...(f.endpoints || [])];
    const n = endpoints.length + 1;
    endpoints.push({
      id: `ep${n}`, role: "ipu", label: "", protocol: "telnet",
      host: "127.0.0.1", port: 2323, prompt: "Huawei LiteOS #",
      auth: { username: "", password: "" }, read_timeout: 0.3, hang_timeout: 30,
      enabled: true, tags: [],
    });
    return { ...f, endpoints };
  });
  const removeEndpoint = (idx) => setForm(f => {
    const endpoints = (f.endpoints || []).filter((_, i) => i !== idx);
    return { ...f, endpoints };
  });
  const setBinding = (role, epId) => setForm(f => ({
    ...f, role_bindings: { ...(f.role_bindings || {}), [role]: epId },
  }));
  const setPolicy = (k, v) => setForm(f => ({ ...f, run_policy: { ...f.run_policy, [k]: v } }));
  const setSim = (k, v) => setForm(f => ({ ...f, sim: { ...f.sim, [k]: v } }));
  const setLlm = (k, v) => setForm(f => ({ ...f, llm: { ...f.llm, [k]: v } }));

  const active = useMemo(() => envs.find(e => e.id === activeId), [envs, activeId]);

  return (
    <div>
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <div className="flex items-center gap-2">
          <Server size={15} className="text-[var(--accent)]" />
          <h2 className="text-[14px] font-semibold">平台管理</h2>
          {project && <Badge tone="neutral">{project}</Badge>}
          {active && <span className="text-[12px] text-gray-500">当前环境：<strong className="text-gray-800">{active.name}</strong></span>}
        </div>
        <div className="flex-1" />
        <Btn onClick={startCreate}><Plus size={13} /> 新建环境</Btn>
        <Btn onClick={() => load(selectedId)}>刷新</Btn>
      </div>

      <div className="grid grid-cols-[260px_1fr] gap-3">
        <Panel className="max-h-[640px] overflow-y-auto p-2">
          {envs.length === 0 && (
            <div className="p-3 text-[13px] text-gray-400">
              尚未配置测试环境。点击“新建环境”创建第一个设备环境（DUT、连接、固件与运行策略）。
            </div>
          )}
          <div className="space-y-1.5">
            {envs.map(env => (
              <button key={env.id} onClick={() => selectEnv(env)}
                className={`block w-full rounded-lg border px-2.5 py-2 text-left transition-colors ${
                  selectedId === env.id ? "border-[var(--accent)] bg-[var(--accent-soft)]" : "border-[var(--border)] hover:border-red-300"}`}>
                <div className="flex items-center gap-1.5">
                  <span className="truncate text-[13px] font-medium">{env.name}</span>
                  {env.default && <Badge tone="accent">当前</Badge>}
                </div>
                <div className="mono mt-0.5 truncate text-[11px] text-gray-500">{env.dut?.dut_id || env.id}</div>
                <div className="mt-1 flex items-center gap-1.5">
                  <Badge tone={env.status === "online" ? "pass" : env.status === "offline" ? "fail" : "neutral"} dot>
                    {env.status || "unknown"}
                  </Badge>
                  {(env.tags || []).slice(0, 3).map(t => <Badge key={t} tone="neutral">{t}</Badge>)}
                </div>
              </button>
            ))}
          </div>
        </Panel>

        <div className="space-y-3">
          {!form && (
            <Panel className="p-5 text-center text-[13px] text-gray-400">选择左侧环境查看/编辑，或新建环境。</Panel>
          )}
          {form && (
            <>
              <Panel className="p-4">
                <div className="flex items-center gap-2">
                  <div className="flex-1">
                    <div className="text-[11px] uppercase tracking-wider text-gray-400">环境名称</div>
                    <input value={form.name} onChange={e => setForm(f => ({ ...f, name: e.target.value }))}
                      className="mono mt-1 w-full rounded-md border border-[var(--border)] px-2.5 py-1.5 text-[13px] outline-none focus:border-[var(--accent)]" />
                    {!creating && selectedId && <div className="mono mt-1 text-[10px] text-gray-400">{selectedId}</div>}
                  </div>
                  <div className="flex flex-wrap justify-end gap-1.5">
                    {!creating && selectedId && (
                      <>
                        {activeId !== selectedId && (
                          <Btn variant="primary" onClick={() => activate(selectedId)}><CheckCircle2 size={13} /> 设为当前</Btn>
                        )}
                        <Btn onClick={() => check(selectedId)} disabled={checking}>
                          <Activity size={13} /> {checking ? "检测中…" : "连通性检测"}
                        </Btn>
                        <Btn onClick={() => duplicate(selectedId)}><Copy size={13} /> 复制</Btn>
                        <Btn onClick={() => remove(selectedId)}><Trash2 size={13} /> 删除</Btn>
                      </>
                    )}
                    <Btn variant="primary" onClick={save}><Save size={13} /> 保存</Btn>
                  </div>
                </div>
                <div className="mt-3 grid grid-cols-[100px_1fr] gap-x-3 gap-y-2 text-[13px]">
                  <div className="text-gray-400">描述</div>
                  <input value={form.description} onChange={e => setForm(f => ({ ...f, description: e.target.value }))}
                    placeholder="用途说明（冒烟/回归/验证板…）"
                    className="rounded-md border border-[var(--border)] px-2.5 py-1.5 text-[13px] outline-none focus:border-[var(--accent)]" />
                  <div className="text-gray-400">标签</div>
                  <input value={form.tags} onChange={e => setForm(f => ({ ...f, tags: e.target.value }))}
                    placeholder="逗号分隔，如：smoke, regression"
                    className="rounded-md border border-[var(--border)] px-2.5 py-1.5 text-[13px] outline-none focus:border-[var(--accent)]" />
                  <div className="text-gray-400">状态</div>
                  <div className="flex items-center gap-2">
                    <select value={form.status} onChange={e => setForm(f => ({ ...f, status: e.target.value }))}
                      className="rounded-md border border-[var(--border)] px-2 py-1.5 text-[13px] outline-none">
                      {["unknown", "online", "offline", "maintenance"].map(s => <option key={s} value={s}>{s}</option>)}
                    </select>
                    {checkResult && (
                      <span className={`text-[12px] ${checkResult.ok ? "text-emerald-600" : "text-red-600"}`}>
                        {checkResult.ok
                          ? `检测通过（${checkResult.mode || "hardware"}）`
                          : `检测失败：${checkResult.error || "目标不可达"}`}
                      </span>
                    )}
                  </div>
                </div>
                {checkResult && (
                  <pre className="mono mt-3 max-h-40 overflow-y-auto whitespace-pre-wrap rounded-md bg-[var(--surface-2)] p-2.5 text-[11px]">
                    {JSON.stringify(checkResult, null, 2)}
                  </pre>
                )}
                {msg && <div className="mt-2 text-[12px] text-[var(--accent)]">{msg}</div>}
              </Panel>

              <Panel className="p-4">
                <SectionTitle>DUT 标识</SectionTitle>
                <div className="grid grid-cols-2 gap-3">
                  {[["dut_id", "DUT ID（平台唯一引用键）"], ["board_id", "板卡编号"], ["serial_no", "序列号（SN）"], ["hardware_rev", "硬件版本"]] .map(([k, label]) => (
                    <label key={k} className="block">
                      <span className="mb-1 block text-[12px] text-gray-500">{label}</span>
                      <input value={form.dut[k] || ""} onChange={e => setDut(k, e.target.value)}
                        className="mono w-full rounded-md border border-[var(--border)] px-2.5 py-1.5 text-[12px] outline-none focus:border-[var(--accent)]" />
                    </label>
                  ))}
                </div>
              </Panel>

              <Panel className="p-4">
                <div className="mb-2 flex items-center justify-between">
                  <SectionTitle>连接端口（协议 / 角色）</SectionTitle>
                  <Btn onClick={addEndpoint}><Plus size={12} /> 新增端口</Btn>
                </div>
                <div className="overflow-x-auto">
                  <table className="w-full border-collapse text-[12px]">
                    <thead>
                      <tr className="bg-gray-50 text-left text-gray-500">
                        {["启用", "ID", "角色", "协议", "Host", "Port", "提示符", "用户/密码", "读超时", "挂起", ""].map(h => (
                          <th key={h} className="border-b border-[var(--border)] px-2 py-1.5 font-medium whitespace-nowrap">{h}</th>
                        ))}
                      </tr>
                    </thead>
                    <tbody>
                      {(form.endpoints || []).map((ep, idx) => (
                        <tr key={idx} className="border-b border-[var(--border)] align-top">
                          <td className="px-2 py-1.5">
                            <input type="checkbox" checked={ep.enabled !== false}
                              onChange={e => updateEndpoint(idx, { enabled: e.target.checked })} />
                          </td>
                          <td className="px-1 py-1">
                            <input value={ep.id || ""} onChange={e => updateEndpoint(idx, { id: e.target.value })}
                              className="mono w-20 rounded border border-[var(--border)] px-1.5 py-1 text-[11px] outline-none focus:border-[var(--accent)]" />
                          </td>
                          <td className="px-1 py-1">
                            <select value={ep.role || "ipu"} onChange={e => updateEndpoint(idx, { role: e.target.value })}
                              className="rounded border border-[var(--border)] px-1.5 py-1 text-[11px] outline-none">
                              {["ipu", "cpu", "btb", "bmc", "pmu", "other"].map(r => <option key={r} value={r}>{r}</option>)}
                            </select>
                          </td>
                          <td className="px-1 py-1">
                            <select value={ep.protocol || "telnet"}
                              onChange={e => {
                                const protocol = e.target.value;
                                updateEndpoint(idx, {
                                  protocol,
                                  port: protocol === "ssh" ? 22 : 2323,
                                  prompt: protocol === "ssh" ? "# " : "Huawei LiteOS #",
                                });
                              }}
                              className="rounded border border-[var(--border)] px-1.5 py-1 text-[11px] outline-none">
                              <option value="telnet">telnet</option>
                              <option value="ssh">ssh</option>
                            </select>
                          </td>
                          <td className="px-1 py-1">
                            <input value={ep.host || ""} onChange={e => updateEndpoint(idx, { host: e.target.value })}
                              className="mono w-28 rounded border border-[var(--border)] px-1.5 py-1 text-[11px] outline-none focus:border-[var(--accent)]" />
                          </td>
                          <td className="px-1 py-1">
                            <input type="number" value={ep.port ?? 2323}
                              onChange={e => updateEndpoint(idx, { port: Number(e.target.value) })}
                              className="mono w-16 rounded border border-[var(--border)] px-1.5 py-1 text-[11px] outline-none" />
                          </td>
                          <td className="px-1 py-1">
                            <input value={ep.prompt || ""} onChange={e => updateEndpoint(idx, { prompt: e.target.value })}
                              className="mono w-32 rounded border border-[var(--border)] px-1.5 py-1 text-[11px] outline-none" />
                          </td>
                          <td className="px-1 py-1">
                            {ep.protocol === "ssh" ? (
                              <div className="space-y-1">
                                <input value={ep.auth?.username || ""} placeholder="user"
                                  onChange={e => updateEndpoint(idx, { auth: { ...(ep.auth || {}), username: e.target.value } })}
                                  className="mono w-24 rounded border border-[var(--border)] px-1.5 py-1 text-[11px] outline-none" />
                                <input type="password" value={ep.auth?.password || ""}
                                  placeholder={ep.auth?.has_password ? "已保存" : "password"}
                                  onChange={e => updateEndpoint(idx, { auth: { ...(ep.auth || {}), password: e.target.value } })}
                                  className="mono w-24 rounded border border-[var(--border)] px-1.5 py-1 text-[11px] outline-none" />
                              </div>
                            ) : <span className="text-gray-300">-</span>}
                          </td>
                          <td className="px-1 py-1">
                            <input type="number" step="0.1" value={ep.read_timeout ?? 0.3}
                              onChange={e => updateEndpoint(idx, { read_timeout: Number(e.target.value) })}
                              className="mono w-14 rounded border border-[var(--border)] px-1.5 py-1 text-[11px] outline-none" />
                          </td>
                          <td className="px-1 py-1">
                            <input type="number" value={ep.hang_timeout ?? 30}
                              onChange={e => updateEndpoint(idx, { hang_timeout: Number(e.target.value) })}
                              className="mono w-14 rounded border border-[var(--border)] px-1.5 py-1 text-[11px] outline-none" />
                          </td>
                          <td className="px-1 py-1">
                            <button onClick={() => removeEndpoint(idx)} title="删除端口"
                              className="rounded p-1 text-gray-400 hover:text-red-600"><X size={12} /></button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
                <div className="mt-3 flex flex-wrap items-center gap-4 text-[13px]">
                  <label className="flex items-center gap-2">
                    <input type="checkbox" checked={!!form.sim?.autostart}
                      onChange={e => setSim("autostart", e.target.checked)} />
                    使用模拟器（自动启动并重定向目标）
                  </label>
                  <label className="flex items-center gap-2">
                    <span className="text-[12px] text-gray-500">模拟器端口</span>
                    <input type="number" value={form.sim?.port ?? 0}
                      onChange={e => setSim("port", Number(e.target.value))}
                      className="mono w-24 rounded-md border border-[var(--border)] px-2 py-1 text-[12px] outline-none" />
                    <span className="text-[11px] text-gray-400">0 = 随机端口</span>
                  </label>
                </div>
                <div className="mt-3 rounded-md border border-dashed border-[var(--border)] p-2.5">
                  <div className="mb-1.5 text-[11px] font-semibold uppercase tracking-wider text-gray-400">
                    角色绑定（用例 target_name → 端口 ID）
                  </div>
                  <div className="flex flex-wrap gap-3">
                    {[...new Set((form.endpoints || []).filter(e => e.enabled !== false).map(e => e.role || "ipu"))].map(role => {
                      const options = (form.endpoints || []).filter(e => e.role === role);
                      const current = (form.role_bindings || {})[role] || options[0]?.id || "";
                      return (
                        <label key={role} className="flex items-center gap-1.5 text-[12px]">
                          <span className="mono text-gray-600">{role}</span>
                          <select value={current} onChange={e => setBinding(role, e.target.value)}
                            className="mono rounded border border-[var(--border)] px-1.5 py-1 text-[11px] outline-none">
                            {options.map(o => <option key={o.id} value={o.id}>{o.id}{o.label ? ` · ${o.label}` : ""}</option>)}
                          </select>
                        </label>
                      );
                    })}
                  </div>
                </div>
              </Panel>

              <Panel className="p-4">
                <SectionTitle>固件与运行策略</SectionTitle>
                <div className="grid grid-cols-2 gap-3">
                  <label className="block">
                    <span className="mb-1 block text-[12px] text-gray-500">Defconfig</span>
                    <input value={form.firmware?.defconfig || ""}
                      onChange={e => setForm(f => ({ ...f, firmware: { ...f.firmware, defconfig: e.target.value } }))}
                      className="mono w-full rounded-md border border-[var(--border)] px-2.5 py-1.5 text-[12px] outline-none focus:border-[var(--accent)]" />
                  </label>
                  <label className="block">
                    <span className="mb-1 block text-[12px] text-gray-500">产物名 artifact_name</span>
                    <input value={form.firmware?.artifact_name || ""}
                      onChange={e => setForm(f => ({ ...f, firmware: { ...f.firmware, artifact_name: e.target.value } }))}
                      className="mono w-full rounded-md border border-[var(--border)] px-2.5 py-1.5 text-[12px] outline-none focus:border-[var(--accent)]" />
                  </label>
                  <label className="block">
                    <span className="mb-1 block text-[12px] text-gray-500">固件仓库 repo_dir</span>
                    <input value={form.firmware?.repo_dir || ""}
                      onChange={e => setForm(f => ({ ...f, firmware: { ...f.firmware, repo_dir: e.target.value } }))}
                      className="mono w-full rounded-md border border-[var(--border)] px-2.5 py-1.5 text-[12px] outline-none focus:border-[var(--accent)]" />
                  </label>
                  <label className="block">
                    <span className="mb-1 block text-[12px] text-gray-500">烧写/加载命令 load_command</span>
                    <input value={form.firmware?.load_command || ""}
                      onChange={e => setForm(f => ({ ...f, firmware: { ...f.firmware, load_command: e.target.value } }))}
                      className="mono w-full rounded-md border border-[var(--border)] px-2.5 py-1.5 text-[12px] outline-none focus:border-[var(--accent)]" />
                  </label>
                </div>
                <div className="mt-3 grid grid-cols-3 gap-3">
                  <label className="block">
                    <span className="mb-1 block text-[12px] text-gray-500">单用例/运行超时 (s, 0=默认)</span>
                    <input type="number" value={form.run_policy.timeout_s ?? 0}
                      onChange={e => setPolicy("timeout_s", Number(e.target.value))}
                      className="mono w-full rounded-md border border-[var(--border)] px-2.5 py-1.5 text-[12px] outline-none" />
                  </label>
                  <label className="block">
                    <span className="mb-1 block text-[12px] text-gray-500">重试次数</span>
                    <input type="number" value={form.run_policy.retries ?? 0}
                      onChange={e => setPolicy("retries", Number(e.target.value))}
                      className="mono w-full rounded-md border border-[var(--border)] px-2.5 py-1.5 text-[12px] outline-none" />
                  </label>
                  <label className="flex items-end gap-2 pb-1.5 text-[13px]">
                    <input type="checkbox" checked={form.run_policy.auto_diagnose !== false}
                      onChange={e => setPolicy("auto_diagnose", e.target.checked)} />
                    失败自动 AI 诊断
                  </label>
                </div>
              </Panel>

              <Panel className="p-4">
                <SectionTitle>环境 AI 配置（可选，覆盖项目默认）</SectionTitle>
                <div className="grid grid-cols-2 gap-3">
                  <label className="block">
                    <span className="mb-1 block text-[12px] text-gray-500">Base URL</span>
                    <input value={form.llm.base_url || ""} onChange={e => setLlm("base_url", e.target.value)}
                      placeholder="http://host:8000/v1"
                      className="mono w-full rounded-md border border-[var(--border)] px-2.5 py-1.5 text-[12px] outline-none focus:border-[var(--accent)]" />
                  </label>
                  <label className="block">
                    <span className="mb-1 block text-[12px] text-gray-500">Model</span>
                    <input value={form.llm.model || ""} onChange={e => setLlm("model", e.target.value)}
                      className="mono w-full rounded-md border border-[var(--border)] px-2.5 py-1.5 text-[12px] outline-none focus:border-[var(--accent)]" />
                  </label>
                  <label className="block">
                    <span className="mb-1 block text-[12px] text-gray-500">API Key（留空保持已保存）</span>
                    <input type="password" value={form.llm.api_key || ""} onChange={e => setLlm("api_key", e.target.value)}
                      placeholder={form.llm.has_api_key ? "已保存" : "sk-..."}
                      className="mono w-full rounded-md border border-[var(--border)] px-2.5 py-1.5 text-[12px] outline-none focus:border-[var(--accent)]" />
                  </label>
                  <label className="flex items-end gap-2 pb-1.5 text-[13px]">
                    <input type="checkbox" checked={form.llm.enabled !== false}
                      onChange={e => setLlm("enabled", e.target.checked)} />
                    启用 AI
                  </label>
                </div>
              </Panel>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
