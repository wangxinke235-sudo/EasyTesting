import React from "react";
import { clsx } from "clsx";
import { ChevronRight } from "lucide-react";

export function Badge({ tone = "neutral", children, className, dot = false }) {
  const tones = {
    neutral: "bg-gray-100 text-gray-600 border-gray-200",
    pass: "bg-emerald-50 text-emerald-700 border-emerald-200",
    ok: "bg-emerald-50 text-emerald-700 border-emerald-200",
    completed: "bg-gray-100 text-gray-600 border-gray-200",
    fail: "bg-red-50 text-red-700 border-red-200",
    failed: "bg-red-50 text-red-700 border-red-200",
    error: "bg-red-50 text-red-700 border-red-200",
    timeout: "bg-red-50 text-red-700 border-red-200",
    cancelled: "bg-gray-100 text-gray-500 border-gray-200",
    partial: "bg-amber-50 text-amber-700 border-amber-200",
    running: "bg-amber-50 text-amber-700 border-amber-200",
    accent: "bg-[var(--accent-soft)] text-[var(--accent)] border-red-200",
    warn: "bg-amber-50 text-amber-700 border-amber-200",
  };
  const dots = {
    pass: "bg-emerald-500", ok: "bg-emerald-500", fail: "bg-red-500",
    failed: "bg-red-500", error: "bg-red-500", timeout: "bg-red-500",
    partial: "bg-amber-500", running: "bg-amber-500", warn: "bg-amber-500",
    completed: "bg-gray-400", cancelled: "bg-gray-400",
  };
  return (
    <span className={clsx(
      "inline-flex items-center gap-1.5 rounded-md border px-1.5 py-0.5 text-[11px] font-medium leading-4 whitespace-nowrap",
      tones[tone] || tones.neutral, className)}>
      {dot && <span className={clsx("h-1.5 w-1.5 rounded-full", dots[tone] || "bg-gray-400")} />}
      {children}
    </span>
  );
}

export function Btn({ variant = "default", className, children, ...props }) {
  return (
    <button
      className={clsx(
        "inline-flex items-center justify-center gap-1.5 rounded-md border px-2.5 py-1.5 text-[13px] font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-45",
        variant === "primary"
          ? "border-[var(--accent)] bg-[var(--accent)] text-white hover:bg-[var(--accent-strong)]"
          : variant === "ghost"
          ? "border-transparent bg-transparent text-gray-600 hover:bg-gray-100 hover:text-gray-900"
          : "border-[var(--border)] bg-white text-gray-700 hover:border-[var(--border-strong)] hover:bg-gray-50",
        className)}
      {...props}
    >
      {children}
    </button>
  );
}

export function Panel({ className, children }) {
  return (
    <div className={clsx("rounded-lg border border-[var(--border)] bg-white", className)}>
      {children}
    </div>
  );
}

export function SectionTitle({ children, right, collapsible = false, collapsed = false, onToggle, count }) {
  return (
    <div className="mb-2 flex items-center justify-between">
      {collapsible ? (
        <button type="button" onClick={onToggle} title={collapsed ? "展开" : "折叠"}
          className="flex items-center gap-1 text-left text-[11px] font-semibold uppercase tracking-wider text-gray-400 hover:text-gray-600">
          <ChevronRight size={11} className={`transition-transform ${collapsed ? "" : "rotate-90"}`} />
          <span className="whitespace-nowrap">{children}</span>
          {count !== undefined && (
            <span className="rounded bg-gray-100 px-1 text-[10px] font-normal text-gray-500">{count}</span>
          )}
        </button>
      ) : (
        <h3 className="whitespace-nowrap text-[11px] font-semibold uppercase tracking-wider text-gray-400">{children}</h3>
      )}
      {right}
    </div>
  );
}

export function Spinner() {
  return <span className="spinner" aria-label="loading" />;
}
