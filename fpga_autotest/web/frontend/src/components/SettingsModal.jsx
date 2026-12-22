import React, { useEffect, useState } from "react";
import { X } from "lucide-react";
import { api } from "../api";
import { Badge, Btn } from "../ui";

export default function SettingsModal({ open, onClose, llmStatus, onSaved }) {
  const [baseUrl, setBaseUrl] = useState("");
  const [model, setModel] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [models, setModels] = useState([]);
  const [enabled, setEnabled] = useState(true);
  const [discovering, setDiscovering] = useState(false);
  const [msg, setMsg] = useState("");

  useEffect(() => {
    if (!open || !llmStatus) return;
    setBaseUrl(llmStatus.base_url || "");
    setModel(llmStatus.model || "");
    setApiKey("");
    setEnabled(llmStatus.enabled !== false);
    setMsg("");
  }, [open, llmStatus]);

  if (!open) return null;

  async function discover() {
    setDiscovering(true);
    setMsg("");
    try {
      const res = await api("/api/settings/llm/discover", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ base_url: baseUrl.trim(), api_key: apiKey.trim() }),
      });
      setModels(res.models || []);
      if ((res.models || []).length && !model) setModel(res.models[0]);
      if (!(res.models || []).length) setMsg("未发现可用模型");
    } catch (e) {
      setMsg("模型发现失败：" + e.message);
    } finally {
      setDiscovering(false);
    }
  }

  async function save() {
    const body = {
      base_url: baseUrl.trim(),
      model: model.trim(),
      enabled,
    };
    if (apiKey.trim()) body.api_key = apiKey.trim();
    try {
      await api("/api/settings/llm", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      onSaved && await onSaved();
      onClose();
    } catch (e) {
      setMsg("保存失败：" + e.message);
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/30 p-4"
         onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div className="w-full max-w-md rounded-xl border border-[var(--border)] bg-white p-5 shadow-xl">
        <div className="mb-1 flex items-center justify-between">
          <h2 className="text-[15px] font-semibold">AI 模型设置（OpenAI 兼容）</h2>
          <Btn variant="ghost" onClick={onClose} className="px-1.5"><X size={15} /></Btn>
        </div>
        <p className="mb-4 text-[12px] text-gray-500">
          仅对当前浏览器标签页生效；其他页面使用各自设置或服务端默认。API Key 不会回显。
        </p>

        <div className="space-y-3">
          <label className="block">
            <span className="mb-1 block text-[12px] text-gray-500">Base URL</span>
            <input value={baseUrl} onChange={(e) => setBaseUrl(e.target.value)}
              placeholder="http://host:8000/v1"
              className="w-full rounded-md border border-[var(--border)] px-2.5 py-2 text-[13px] outline-none focus:border-[var(--accent)]" />
          </label>
          <label className="block">
            <span className="mb-1 block text-[12px] text-gray-500">Model</span>
            <div className="flex gap-2">
              <input value={model} onChange={(e) => setModel(e.target.value)} list="llm-models"
                placeholder="model-name"
                className="w-full rounded-md border border-[var(--border)] px-2.5 py-2 text-[13px] outline-none focus:border-[var(--accent)]" />
              <datalist id="llm-models">
                {models.map(m => <option key={m} value={m} />)}
              </datalist>
              <Btn onClick={discover} disabled={discovering}>{discovering ? "发现中…" : "发现模型"}</Btn>
            </div>
          </label>
          <label className="block">
            <span className="mb-1 block text-[12px] text-gray-500">API Key（可留空）</span>
            <input type="password" value={apiKey} onChange={(e) => setApiKey(e.target.value)}
              placeholder={llmStatus?.has_api_key ? "已保存（留空则保持不变）" : "sk-..."}
              className="w-full rounded-md border border-[var(--border)] px-2.5 py-2 text-[13px] outline-none focus:border-[var(--accent)]" />
          </label>
          <label className="flex items-center gap-2 text-[13px]">
            <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} />
            启用 AI 对话
          </label>
        </div>

        {msg && <div className="mt-3 text-[12px] text-[var(--accent)]">{msg}</div>}
        <div className="mt-5 flex justify-end gap-2">
          <Btn onClick={onClose}>取消</Btn>
          <Btn variant="primary" onClick={save}>保存</Btn>
        </div>
      </div>
    </div>
  );
}
