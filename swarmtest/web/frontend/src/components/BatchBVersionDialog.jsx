import React, { useEffect, useMemo, useState } from "react";
import { X, Check } from "lucide-react";
import { api } from "../api";
import { Badge, Btn } from "../ui";

export default function BatchBVersionDialog({ names, cases, onClose, onSaved }) {
  const [value, setValue] = useState("");
  const [saving, setSaving] = useState(false);
  const [msg, setMsg] = useState("");

  useEffect(() => { setValue(""); setMsg(""); }, [names]);

  const selectedCases = useMemo(() => {
    const byName = new Map((cases || []).map(c => [c.name, c]));
    return (names || []).map(n => byName.get(n) || { name: n });
  }, [cases, names]);

  if (!names) return null;

  async function save() {
    setSaving(true);
    setMsg("");
    try {
      const res = await api("/api/cases/batch", {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ cases: names, b_version: value.trim() }),
      });
      onSaved && await onSaved(res.cases || []);
      onClose();
    } catch (e) {
      setMsg("保存失败：" + e.message);
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/30 p-4"
         onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div className="flex max-h-[85vh] w-full max-w-lg flex-col rounded-xl border border-[var(--border)] bg-white p-5 shadow-xl">
        <div className="mb-3 flex items-center justify-between">
          <h2 className="text-[15px] font-semibold">批量修改 B 版本</h2>
          <Btn variant="ghost" onClick={onClose} className="px-1.5"><X size={15} /></Btn>
        </div>

        <div className="mb-3">
          <span className="mb-1 block text-[12px] text-gray-500">B 版本（留空清除已选用例的 B 版本覆盖）</span>
          <input value={value} onChange={(e) => setValue(e.target.value)} autoFocus
            placeholder="如 B300 / B500"
            onKeyDown={(e) => { if (e.key === "Enter") save(); if (e.key === "Escape") onClose(); }}
            className="mono w-full rounded-md border border-[var(--border)] px-2.5 py-2 text-[13px] outline-none focus:border-[var(--accent)]" />
        </div>

        <div className="mb-3 text-[12px] text-gray-500">
          将修改 <strong className="text-gray-700">{names.length}</strong> 个选中用例：
        </div>
        <div className="mb-3 max-h-52 overflow-y-auto rounded-md border border-[var(--border)]">
          {selectedCases.map(c => (
            <div key={c.name} className="flex items-center gap-2 border-b border-[var(--border)] px-2.5 py-1.5 text-[12px] last:border-0">
              <span className="mono text-gray-700">{c.name}</span>
              {c.b_version ? <Badge tone="warn">当前 {c.b_version}</Badge> : <span className="text-[11px] text-gray-400">未设置</span>}
              <span className="truncate text-gray-400">{c.title || ""}</span>
            </div>
          ))}
        </div>

        {msg && <div className="mb-3 text-[12px] text-red-600">{msg}</div>}

        <div className="flex justify-end gap-2">
          <Btn onClick={onClose}>取消</Btn>
          <Btn variant="primary" onClick={save} disabled={saving}>
            <Check size={13} /> {saving ? "保存中…" : `保存到 ${names.length} 个用例`}
          </Btn>
        </div>
      </div>
    </div>
  );
}
