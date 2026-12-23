export const CLIENT_ID = (() => {
  let id = sessionStorage.getItem("fa_client_id");
  if (!id) {
    id = crypto.randomUUID ? crypto.randomUUID()
      : String(Date.now()) + Math.random().toString(16).slice(2);
    sessionStorage.setItem("fa_client_id", id);
  }
  return id;
})();

export async function api(path, opts = {}) {
  const headers = { ...(opts.headers || {}), "X-Client-Id": CLIENT_ID };
  const res = await fetch(path, { ...opts, headers });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return res.json();
}

export function fmt(v) {
  return (v !== null && typeof v === "object") ? JSON.stringify(v) : (v ?? "");
}

export async function downloadApi(path, fallbackName) {
  const res = await fetch(path, { headers: { "X-Client-Id": CLIENT_ID } });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  const blob = await res.blob();
  const dispo = res.headers.get("Content-Disposition") || "";
  const m = dispo.match(/filename="([^"]+)"/);
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = m ? m[1] : fallbackName;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}

export async function downloadApi(path, fallbackName) {
  const res = await fetch(path, { headers: { "X-Client-Id": CLIENT_ID } });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  const blob = await res.blob();
  const dispo = res.headers.get("Content-Disposition") || "";
  const m = dispo.match(/filename="([^"]+)"/);
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = m ? m[1] : fallbackName;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}
