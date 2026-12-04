// 計画 API のプロキシ。Vercel の URL と token は Pages の secret に置く
// （ブラウザには出さない）。Basic Auth は _middleware.js が先に掛ける。
export async function onRequestPost(context) {
  const base = context.env.API_BASE;
  const token = context.env.API_TOKEN;
  if (!base || !token) {
    return new Response(
      JSON.stringify({ detail: "API_BASE / API_TOKEN が未設定" }),
      { status: 503, headers: { "Content-Type": "application/json" } }
    );
  }

  const body = await context.request.text();
  const upstream = await fetch(base.replace(/\/+$/, "") + "/api/plan", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Accept: "application/json",
      "X-API-Token": token,
    },
    body: body,
  });

  const headers = new Headers();
  headers.set("Content-Type", upstream.headers.get("Content-Type") || "application/json");
  headers.set("Cache-Control", "no-store");
  return new Response(upstream.body, { status: upstream.status, headers });
}
