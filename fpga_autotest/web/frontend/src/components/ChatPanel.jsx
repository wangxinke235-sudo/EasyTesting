import React, { useEffect, useRef, useState } from "react";
import { Bot, Send, Settings, Trash2, Wrench, Check, ChevronDown } from "lucide-react";
import { api, CLIENT_ID } from "../api";
import { Badge, Btn, Spinner } from "../ui";

function ThinkBox({ stream }) {
  const bodyRef = useRef(null);
  useEffect(() => {
    if (bodyRef.current) bodyRef.current.scrollTop = bodyRef.current.scrollHeight;
  }, [stream.thinking]);
  if (!stream) return null;
  const phase = {
    waiting: "已发送，等待模型响应…",
    thinking: "AI 思考中…",
    tools: "AI 调用工具中…",
    answering: "AI 正在回答…",
  }[stream.phase] || "AI 处理中…";
  return (
    <div className="rounded-lg border border-[var(--accent)] bg-[#fff8f7] px-3 py-2 text-[13px]">
      <div className="flex items-center gap-2 text-[var(--accent)] font-semibold text-xs">
        <Spinner />
        <span>{phase}</span>
      </div>
      {stream.tools.map((t, i) => (
        <div key={i} className="mono mt-1 flex items-center gap-1.5 text-[11px] text-gray-500">
          <Wrench size={11} />
          <span>{t.name}</span>
          {t.status === "done" ? <Check size={11} className="text-emerald-600" /> : <Spinner />}
        </div>
      ))}
      {stream.thinking && (
        <div ref={bodyRef}
          className="mt-2 max-h-44 overflow-y-auto whitespace-pre-wrap break-words rounded border border-dashed border-red-200 bg-white px-2 py-1.5 text-[12px] leading-5 text-[#6b4a46]">
          {stream.thinking}
        </div>
      )}
      {stream.answer && (
        <div className="mt-2 whitespace-pre-wrap break-words text-[13px]">{stream.answer}</div>
      )}
      {stream.error && (
        <div className="mt-2 text-[12px] text-[var(--err)]">错误：{stream.error}</div>
      )}
    </div>
  );
}

export default function ChatPanel({ llmStatus, onRunStarted, onOpenSettings }) {
  const [messages, setMessages] = useState([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [stream, setStream] = useState(null);
  const [showThinking, setShowThinking] = useState(true);
  const listRef = useRef(null);
  const inputRef = useRef(null);

  useEffect(() => {
    api("/api/chat").then(d => setMessages(d.messages || [])).catch(() => {});
  }, []);

  useEffect(() => {
    const el = listRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [messages, stream]);

  async function send(text) {
    const msg = text.trim();
    if (!msg || busy) return;
    setBusy(true);
    setInput("");
    const optimistic = { role: "user", content: msg, ts: new Date().toISOString() };
    setMessages(prev => [...prev, optimistic]);
    setStream({ phase: "waiting", thinking: "", answer: "", tools: [] });
    try {
      const resp = await fetch("/api/chat/stream", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Client-Id": CLIENT_ID },
        body: JSON.stringify({ message: msg }),
      });
      if (!resp.ok || !resp.body) throw new Error("HTTP " + resp.status);
      const reader = resp.body.getReader();
      const dec = new TextDecoder();
      let buf = "";
      let finalResult = null;
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        let idx;
        while ((idx = buf.indexOf("\n\n")) >= 0) {
          const chunk = buf.slice(0, idx);
          buf = buf.slice(idx + 2);
          for (const line of chunk.split("\n")) {
            if (!line.startsWith("data:")) continue;
            let ev;
            try { ev = JSON.parse(line.slice(5).trim()); } catch { continue; }
            if (ev.type === "done") {
              finalResult = ev.result || null;
            } else {
              setStream(prev => {
                const st = prev || { phase: "thinking", thinking: "", answer: "", tools: [] };
                if (ev.type === "step") return { ...st, phase: "thinking" };
                if (ev.type === "thinking") return { ...st, phase: "thinking", thinking: st.thinking + (ev.text || "") };
                if (ev.type === "answer") return { ...st, phase: "answering", answer: st.answer + (ev.text || "") };
                if (ev.type === "tool_start") return { ...st, phase: "tools", tools: [...st.tools, { name: ev.tool, status: "running" }] };
                if (ev.type === "tool_end") {
                  const tools = [...st.tools];
                  for (let i = tools.length - 1; i >= 0; i--) {
                    if (tools[i].name === ev.tool && tools[i].status === "running") { tools[i] = { ...tools[i], status: "done" }; break; }
                  }
                  return { ...st, tools };
                }
                if (ev.type === "error") return { ...st, phase: "tools", error: ev.error || "" };
                return st;
              });
            }
          }
        }
      }
      if (finalResult) {
        if (finalResult.message) {
          setMessages(prev => {
            const next = [...prev];
            for (let i = next.length - 1; i >= 0; i--) {
              if (next[i].role === "user" && next[i].content === msg && !next[i].topic) {
                next[i] = finalResult.message;
                break;
              }
            }
            return next;
          });
        }
        if (finalResult.reply) setMessages(prev => [...prev, finalResult.reply]);
        if (finalResult.run_id) onRunStarted && onRunStarted(finalResult.run_id);
      }
    } catch (e) {
      setMessages(prev => [...prev, { role: "assistant", content: "请求失败：" + e.message, ts: new Date().toISOString() }]);
    } finally {
      setStream(null);
      setBusy(false);
    }
  }

  async function clearChat() {
    try {
      await api("/api/chat/clear", { method: "POST" });
      setMessages([]);
    } catch {}
  }

  let lastTopic = "";
  return (
    <aside className="flex h-full min-h-0 flex-col border-l border-[var(--border)] bg-white">
      <div className="flex items-center gap-2 border-b border-[var(--border)] px-3 py-2.5">
        <Bot size={15} className="text-[var(--accent)]" />
        <h2 className="text-[13px] font-semibold">对话指令</h2>
        {llmStatus?.configured
          ? <Badge tone="pass" dot>{llmStatus.scope === "client" ? "AI 已启用 · 本页" : "AI 已启用"}</Badge>
          : <Badge tone="warn">AI 未配置</Badge>}
        <div className="flex-1" />
        <Btn variant="ghost" onClick={onOpenSettings} title="AI 设置" className="px-1.5"><Settings size={14} /></Btn>
        <Btn variant="ghost" onClick={clearChat} title="清空对话" className="px-1.5"><Trash2 size={14} /></Btn>
      </div>

      <div ref={listRef} className="flex flex-1 flex-col gap-2 overflow-y-auto px-3 py-3">
        {messages.length === 0 && !stream && (
          <div className="text-[13px] leading-6 text-gray-400">
            下发指令：运行用例、定位失败、查看状态或检索知识库。<br />
            例如：“运行全部用例”、“定位 CASE_ID”、“查知识库 DVM”
          </div>
        )}
        {messages.map((m, i) => {
          const topic = (m.topic || "").trim();
          const newTopic = topic && topic !== lastTopic;
          if (topic) lastTopic = topic;
          return (
            <React.Fragment key={m.id || i}>
              {newTopic && (
                <div className="flex items-center gap-2 py-0.5 text-[11px] font-semibold text-[var(--accent)]">
                  <span className="h-px flex-1 bg-red-100" />
                  主题：{topic}
                  <span className="h-px flex-1 bg-red-100" />
                </div>
              )}
              <div className={
                m.role === "user"
                  ? "max-w-[92%] self-end rounded-lg border border-red-200 bg-[var(--accent-soft)] px-3 py-2 text-[13px]"
                  : "max-w-[96%] self-start rounded-lg border border-[var(--border)] bg-[var(--surface-2)] px-3 py-2 text-[13px]"
              }>
                <div className="mono mb-0.5 text-[10px] text-gray-400">{String(m.ts || "").slice(11, 19)}</div>
                {m.role === "user" && topic && (
                  <span className="mb-1 inline-block rounded-full bg-red-100 px-2 py-0.5 text-[10px] font-semibold text-[var(--accent)]">{topic}</span>
                )}
                <div className="whitespace-pre-wrap break-words">{m.content}</div>
              </div>
            </React.Fragment>
          );
        })}
        {stream && <ThinkBox stream={stream} />}
      </div>

      <form
        className="flex gap-1.5 border-t border-[var(--border)] p-2.5"
        onSubmit={(e) => { e.preventDefault(); send(input); }}>
        <textarea
          ref={inputRef}
          value={input}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(input); }
          }}
          rows={2}
          placeholder="例如：运行全部用例 / 定位 CASE_ID / 查知识库 DVM"
          className="min-h-[42px] max-h-[120px] flex-1 resize-none rounded-md border border-[var(--border)] px-2.5 py-2 text-[13px] outline-none focus:border-[var(--accent)]"
        />
        <Btn type="submit" variant="primary" disabled={busy || !input.trim()} className="self-end">
          {busy ? <Spinner /> : <Send size={13} />}
          发送
        </Btn>
      </form>
    </aside>
  );
}
