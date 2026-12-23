import React, { useEffect, useMemo, useState } from "react";
import { X, Play, Cpu, Server } from "lucide-react";
import { Badge, Btn } from "../ui";

const SIM_ID = "__sim__";

function cleanPrefix(value) {
  const raw = String(value || "").trim().replace(/[^0-9A-Za-z._-]/g, "-").replace(/^[._-]+|[._-]+$/g, "");
  return raw || "agent";
}

export default function RunDialog({
  open, names, cases, environments, defaultEnvId, defaultSim, busy,
  onClose, onConfirm,
}) {
  const [platformId, setPlatformId] = useState(SIM_ID);
  const [prefix, setPrefix] = useState("");
  const [error, setError] = useState("");

  useEffect(() => {
    if (!open) return;
    setPrefix("");
    setError("");
    setPlatformId(defaultEnvId || (environments.length ? environments[0].id : SIM_ID));
  }, [open, defaultEnvId, environments]);

  const selectedCases = useMemo(() => {
    const byName = new Map((cases || []).map(c => [c.name, c]));
    return (names || []).map(n => byName.get(n) || { name: n, title: n, category: "", tags: [] });
  }, [cases, names]);

  const groups = useMemo(() => {
    const map = new Map();
    for (const c of selectedCases) {
      const key = String(c.category || "").trim() || "未分类";
      if (!map.has(key)) map.set(key, []);
      map.get(key).push(c);
    }
    return [...map.entries()].sort((a, b) => a[0].localeCompare(b[0]));
  }, [selectedCases]);

  const tagCounts = useMemo(() => {
    const m = new Map();
    for (const c of selectedCases) for (const t of (c.tags || [])) m.set(t, (m.get(t) || 0) + 1);
    return [...m.entries()].sort((a, b) => b[1] - a[1]).slice(0, 8);
  }, [selectedCases]);

  if (!open) return null;

  const env = environments.find(e => e.id === platformId);
  const isSim = platformId === SIM_ID;
  const effectivePrefix = cleanPrefix(prefix);

  function submit() {
    if (!selectedCases.length) { setError("未选择任何用例"); return; }
    if (busy) return;
    const payload = { prefix: effectivePrefix, cases: selectedCases.map(c => c.name) };
    if (isSim) payload.sim = true;
    else payload.environment_id = platformId;
    onConfirm(payload);
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/30 p-4"
         onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div className="flex max-h-[85vh] w-full max-w-2xl flex-col rounded-xl border border-[var(--border)] bg-white p-5 shadow-xl">
        <div className="mb-3 flex items-center justify-between">
          <h2 className="text-[15px] font-semibold">启动运行</h2>
          <Btn variant="ghost" onClick={onClose} className="px-1.5"><X size={15} /></Btn>
        </div>

        <div className="min-h-0 flex-1 space-y-4 overflow-y-auto">
          <div>
            <div className="mb-1 text-[12px] text-gray-500">执行平台</div>
            <div className="grid gap-2 sm:grid-cols-2">
              {environments.map(e => (
                <button key={e.id} type="button"
                  onClick={() => setPlatformId(e.id)}
                  className={`rounded-md border px-2.5 py-2 text-left ${platformId === e.id
                    ? "border-[var(--accent)] bg-[var(--accent-soft)]"
                    : "border-[var(--border)] hover:border-[var(--border-strong)]"}`}>
                  <div className="flex items-center gap-1.5 text-[13px] font-medium">
                    <Server size={13} className="text-gray-400" />
                    {e.name}
                    {e.id === defaultEnvId && <Badge tone="accent">当前环境</Badge>}
                  </div>
                  <div className="mono mt-1 truncate text-[11px] text-gray-500">
                    {e.effective?.dut_id || e.dut?.dut_id || "DUT 未设置"}
                    {e.effective?.target_hosts && Object.keys(e.effective.target_hosts).length > 0
                      ? ` · ${Object.entries(e.effective.target_hosts).map(([k, v]) => `${k}=${v}`).join(" ")}`
                      : ""}
                  </div>
                  {e.sim?.autostart && <div className="mt-0.5 text-[11px] text-gray-400">模拟器自启动</div>}
                </button>
              ))}
              <button type="button"
                onClick={() => setPlatformId(SIM_ID)}
                className={`rounded-md border px-2.5 py-2 text-left ${isSim
                  ? "border-[var(--accent)] bg-[var(--accent-soft)]"
                  : "border-[var(--border)] hover:border-[var(--border-strong)]"}`}>
                <div className="flex items-center gap-1.5 text-[13px] font-medium">
                  <Cpu size={13} className="text-gray-400" />
                  模拟器
                </div>
                <div className="mt-1 text-[11px] text-gray-500">本地仿真（不连接真实板卡）</div>
              </button>
            </div>
          </div>

          <label className="block">
            <span className="mb-1 block text-[12px] text-gray-500">
              运行记录前缀（仅本次运行；留空=agent）
            </span>
            <input value={prefix} onChange={(e) => { setPrefix(e.target.value); setError(""); }}
              placeholder="agent"
              className="mono w-full rounded-md border border-[var(--border)] px-2.5 py-2 text-[13px] outline-none focus:border-[var(--accent)]" />
            <div className="mono mt-1 text-[11px] text-gray-400">
              运行 ID：{effectivePrefix}_YYYYMMDDTHHMMSS_xxxxxx
            </div>
          </label>

          <div>
            <div className="mb-1 flex items-center gap-2 text-[12px] text-gray-500">
              <span>运行所选用例总览</span>
              <Badge tone={selectedCases.length ? "accent" : "neutral"}>共 {selectedCases.length} 个</Badge>
            </div>
            {selectedCases.length === 0 ? (
              <div className="rounded-md border border-[var(--border)] p-3 text-[12px] text-gray-400">
                请先在目录树中勾选用例。
              </div>
            ) : (
              <>
                {tagCounts.length > 0 && (
                  <div className="mb-2 flex flex-wrap gap-1">
                    {tagCounts.map(([t, n]) => (
                      <span key={t} className="rounded border border-[var(--border)] px-1.5 py-0.5 text-[11px] text-gray-500">
                        {t} {n}
                      </span>
                    ))}
                  </div>
                )}
                <div className="max-h-48 overflow-y-auto rounded-md border border-[var(--border)]">
                  {groups.map(([cat, items]) => (
                    <div key={cat} className="border-b border-[var(--border)] last:border-0">
                      <div className="flex items-center justify-between bg-gray-50 px-2.5 py-1 text-[11px] text-gray-500">
                        <span className="truncate">{cat}</span>
                        <span>{items.length}</span>
                      </div>
                      <div className="divide-y divide-[var(--border)]">
                        {items.map(c => (
                          <div key={c.name} className="flex items-baseline gap-2 px-2.5 py-1 text-[12px]">
                            <span className="mono shrink-0 text-gray-700">{c.name}</span>
                            <span className="truncate text-gray-400">{c.title || ""}</span>
                          </div>
                        ))}
                      </div>
                    </div>
                  ))}
                </div>
              </>
            )}
          </div>

          {!isSim && env && env.effective?.sim_autostart && (
            <div className="text-[11px] text-gray-400">该环境已启用模拟器自启动。</div>
          )}
          {error && <div className="text-[12px] text-red-600">{error}</div>}
        </div>

        <div className="mt-4 flex justify-end gap-2">
          <Btn onClick={onClose}>取消</Btn>
          <Btn variant="primary" onClick={submit} disabled={busy || selectedCases.length === 0}>
            <Play size={13} /> {busy ? "启动中…" : `开始运行 (${selectedCases.length})`}
          </Btn>
        </div>
      </div>
    </div>
  );
}
