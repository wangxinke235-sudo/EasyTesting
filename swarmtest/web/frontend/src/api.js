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
