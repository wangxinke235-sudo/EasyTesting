import React, { useEffect, useState } from "react";
import { Cpu, Save, FolderCog } from "lucide-react";
import { api } from "../api";
import { Badge, Btn, Panel, SectionTitle } from "../ui";

const commaList = (v) => (Array.isArray(v) ? v.join(", ") : (v || ""));
const splitList = (v) => (typeof v === "string"
  ? v.split(/[,，]/).map(s => s.trim()).filter(Boolean)
  : (Array.isArray(v) ? v : []));

const EMPTY = {
  firmware: {
    repo_dir: "", defconfig: "", product: "", artifact_name: "",
    artifacts_dir: "", load_addr: "", skip_build: false,
    remote_dir: "", remote_name: "", load_command: "", verify_command: "",
    load_timeout: 120, verify_expect: "",
  },
  run_policy: {
    timeout_s: 0, retries: 0, auto_diagnose: true, allow_diagnose_edits: false,
    firmware_edit_allow: "", firmware_edit_deny: "", high_risk_edits: false,
    edit_max_lines: 40, edit_max_files: 4, tags: [],
  },
};

export default function ProjectView() {
  const [settings, setSettings] = useState(null);
  const [form, setForm] = useState(null);
  const [msg, setMsg] = useState("");
  const [saving, setSaving] = useState(false);

  async function load() {
    try {
      const res = await api("/api/project/settings");
      setSettings(res);
      setForm({
        firmware: { ...EMPTY.firmware, ...(res.firmware || {}) },
        run_policy: {
          ...EMPTY.run_policy, ...(res.run_policy || {}),
          firmware_edit_allow: commaList(res.run_policy?.firmware_edit_allow),
          firmware_edit_deny: commaList(res.run_policy?.firmware_edit_deny),
          tags: commaList(res.run_policy?.tags),
        },
      });
    } catch (e) { setMsg("加载失败：" + e.message); }
  }

  useEffect(() => { load(); }, []);

  const setFw = (k, v) => setForm(f => ({ ...f, firmware: { ...f.firmware, [k]: v } }));
  const setPolicy = (k, v) => setForm(f => ({ ...f, run_policy: { ...f.run_policy, [k]: v } }));

  async function save() {
    if (!form) return;
    setSaving(true);
    setMsg("");
    try {
      const payload = {
        firmware: {
          ...form.firmware,
          skip_build: !!form.firmware.skip_build,
          load_timeout: Number(form.firmware.load_timeout || 120),
        },
        run_policy: {
          timeout_s: Number(form.run_policy.timeout_s || 0),
          retries: Number(form.run_policy.retries || 0),
          auto_diagnose: !!form.run_policy.auto_diagnose,
          allow_diagnose_edits: !!form.run_policy.allow_diagnose_edits,
          firmware_edit_allow: splitList(form.run_policy.firmware_edit_allow),
          firmware_edit_deny: splitList(form.run_policy.firmware_edit_deny),
          high_risk_edits: !!form.run_policy.high_risk_edits,
          edit_max_lines: Number(form.run_policy.edit_max_lines || 0),
          edit_max_files: Number(form.run_policy.edit_max_files || 0),
          tags: splitList(form.run_policy.tags),
        },
      };
      const res = await api("/api/project/settings", {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      setSettings(res);
      setForm({
        firmware: { ...EMPTY.firmware, ...(res.firmware || {}) },
        run_policy: {
          ...EMPTY.run_policy, ...(res.run_policy || {}),
          firmware_edit_allow: commaList(res.run_policy?.firmware_edit_allow),
          firmware_edit_deny: commaList(res.run_policy?.firmware_edit_deny),
          tags: commaList(res.run_policy?.tags),
        },
      });
      setMsg("已保存到项目配置");
    } catch (e) { setMsg("保存失败：" + e.message); }
    finally { setSaving(false); }
  }

  return (
    <div>
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <div className="flex items-center gap-2">
          <FolderCog size={15} className="text-[var(--accent)]" />
          <h2 className="text-[14px] font-semibold">项目设置</h2>
          {settings?.project && <Badge tone="neutral">{settings.project}</Badge>}
          <span className="text-[12px] text-gray-500">固件与运行策略属于项目，所有测试环境共用</span>
        </div>
        <div className="flex-1" />
        <Btn onClick={load}>刷新</Btn>
        <Btn variant="primary" onClick={save} disabled={saving || !form}>
          <Save size={13} /> {saving ? "保存中…" : "保存"}
        </Btn>
      </div>

      {!form && <Panel className="p-5 text-center text-[13px] text-gray-400">加载中…</Panel>}

      {form && (
        <div className="space-y-3">
          <Panel className="p-4">
            <SectionTitle right={<span className="mono text-[11px] text-gray-400">{settings?.config_path || ""}</span>}>
              <span className="inline-flex items-center gap-1.5"><Cpu size={12} /> 固件配置</span>
            </SectionTitle>
            <div className="grid grid-cols-2 gap-3">
              {[
                ["repo_dir", "固件仓库 repo_dir"],
                ["defconfig", "Defconfig"],
                ["product", "产品 product"],
                ["artifact_name", "产物名 artifact_name"],
                ["artifacts_dir", "产物目录 artifacts_dir"],
                ["load_addr", "加载地址 load_addr"],
                ["remote_dir", "远端目录 remote_dir（FTP）"],
                ["remote_name", "远端文件名 remote_name"],
                ["load_command", "烧写/加载命令 load_command"],
                ["verify_command", "校验命令 verify_command"],
                ["verify_expect", "校验期望输出 verify_expect"],
              ].map(([k, label]) => (
                <label key={k} className="block">
                  <span className="mb-1 block text-[12px] text-gray-500">{label}</span>
                  <input value={form.firmware[k] ?? ""} onChange={e => setFw(k, e.target.value)}
                    className="mono w-full rounded-md border border-[var(--border)] px-2.5 py-1.5 text-[12px] outline-none focus:border-[var(--accent)]" />
                </label>
              ))}
              <label className="block">
                <span className="mb-1 block text-[12px] text-gray-500">加载超时 load_timeout (s)</span>
                <input type="number" value={form.firmware.load_timeout ?? 120}
                  onChange={e => setFw("load_timeout", Number(e.target.value))}
                  className="mono w-full rounded-md border border-[var(--border)] px-2.5 py-1.5 text-[12px] outline-none" />
              </label>
              <label className="flex items-end gap-2 pb-1.5 text-[13px]">
                <input type="checkbox" checked={!!form.firmware.skip_build}
                  onChange={e => setFw("skip_build", e.target.checked)} />
                跳过固件构建（skip_build）
              </label>
            </div>
          </Panel>

          <Panel className="p-4">
            <SectionTitle>运行策略</SectionTitle>
            <div className="grid grid-cols-3 gap-3">
              <label className="block">
                <span className="mb-1 block text-[12px] text-gray-500">单用例超时 (s, 0=使用用例默认)</span>
                <input type="number" min="0" value={form.run_policy.timeout_s ?? 0}
                  onChange={e => setPolicy("timeout_s", Number(e.target.value))}
                  className="mono w-full rounded-md border border-[var(--border)] px-2.5 py-1.5 text-[12px] outline-none" />
              </label>
              <label className="block">
                <span className="mb-1 block text-[12px] text-gray-500">失败重试次数</span>
                <input type="number" min="0" value={form.run_policy.retries ?? 0}
                  onChange={e => setPolicy("retries", Number(e.target.value))}
                  className="mono w-full rounded-md border border-[var(--border)] px-2.5 py-1.5 text-[12px] outline-none" />
              </label>
              <label className="flex items-end gap-2 pb-1.5 text-[13px]">
                <input type="checkbox" checked={form.run_policy.auto_diagnose !== false}
                  onChange={e => setPolicy("auto_diagnose", e.target.checked)} />
                失败自动诊断
              </label>
              <label className="flex items-end gap-2 pb-1.5 text-[13px]">
                <input type="checkbox" checked={!!form.run_policy.allow_diagnose_edits}
                  onChange={e => setPolicy("allow_diagnose_edits", e.target.checked)} />
                允许定位时修改用例/固件代码（结束自动还原并备份 patch）
              </label>
              <label className="col-span-3 block">
                <span className="mb-1 block text-[12px] text-gray-500">默认标签过滤（逗号分隔，留空=不限制）</span>
                <input value={form.run_policy.tags ?? ""}
                  onChange={e => setPolicy("tags", e.target.value)}
                  placeholder="smoke, regression"
                  className="mono w-full rounded-md border border-[var(--border)] px-2.5 py-1.5 text-[12px] outline-none focus:border-[var(--accent)]" />
              </label>
              <label className="col-span-3 block">
                <span className="mb-1 block text-[12px] text-gray-500">固件可编辑白名单（路径/前缀，逗号分隔，留空=除保护文件外全部允许）</span>
                <input value={form.run_policy.firmware_edit_allow ?? ""}
                  onChange={e => setPolicy("firmware_edit_allow", e.target.value)}
                  placeholder="src/driver, include"
                  className="mono w-full rounded-md border border-[var(--border)] px-2.5 py-1.5 text-[12px] outline-none focus:border-[var(--accent)]" />
              </label>
              <label className="col-span-3 block">
                <span className="mb-1 block text-[12px] text-gray-500">固件禁止编辑黑名单（逗号分隔）</span>
                <input value={form.run_policy.firmware_edit_deny ?? ""}
                  onChange={e => setPolicy("firmware_edit_deny", e.target.value)}
                  placeholder="src/driver/pll.c"
                  className="mono w-full rounded-md border border-[var(--border)] px-2.5 py-1.5 text-[12px] outline-none focus:border-[var(--accent)]" />
              </label>
              <label className="block">
                <span className="mb-1 block text-[12px] text-gray-500">单次运行最多改动行数</span>
                <input type="number" min="0" value={form.run_policy.edit_max_lines ?? 0}
                  onChange={e => setPolicy("edit_max_lines", Number(e.target.value))}
                  className="mono w-full rounded-md border border-[var(--border)] px-2.5 py-1.5 text-[12px] outline-none" />
              </label>
              <label className="block">
                <span className="mb-1 block text-[12px] text-gray-500">单次运行最多改动文件数</span>
                <input type="number" min="0" value={form.run_policy.edit_max_files ?? 0}
                  onChange={e => setPolicy("edit_max_files", Number(e.target.value))}
                  className="mono w-full rounded-md border border-[var(--border)] px-2.5 py-1.5 text-[12px] outline-none" />
              </label>
              <label className="flex items-end gap-2 pb-1.5 text-[13px]">
                <input type="checkbox" checked={!!form.run_policy.high_risk_edits}
                  onChange={e => setPolicy("high_risk_edits", e.target.checked)} />
                允许高风险修改（核心驱动路径 / 大 diff）
              </label>
            </div>
            <p className="mt-2 text-[11px] text-gray-400">
              运行策略对项目下所有环境生效；环境只描述设备连接（DUT / 端口 / 模拟器）与可选 AI 覆盖。
              启用“允许定位时修改”需要 AI 工具循环（AI 设置中开启 tool_loop）；仅手动运行的定位可修改 cases/ 用例脚本与固件源码，
              对话触发的运行始终无修改权限；运行结束自动恢复现场并备份 patch，不会提交到 git。
            </p>
          </Panel>

          {msg && <div className="text-[12px] text-[var(--accent)]">{msg}</div>}
        </div>
      )}
    </div>
  );
}
