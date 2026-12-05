// manifest 保存の再試行。失敗を握り潰さず、呼び出し側に理由を返す。
// DOM に依存しないので node:test で検証できる。
export async function publishWithRetry({ fetchImpl, url, body, attempts = 2 }) {
  if (typeof fetchImpl !== "function") {
    return "fetch が使えない";
  }
  let lastError = null;
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    try {
      const response = await fetchImpl(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: body,
      });
      if (response && response.ok) return null;
      lastError = "HTTP " + (response ? response.status : "unknown");
    } catch (err) {
      lastError = String((err && err.message) || err);
    }
  }
  return lastError;
}
