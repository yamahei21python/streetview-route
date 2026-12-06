// R2 の object を same-origin で返す。bucket は private（r2.dev は無効）。
// 画像は key ごとに不変なので edge（caches.default）とブラウザの両方に長く持たせる。
// /r2/* は middleware で Basic Auth 済み。この handler は認証後のみ到達する想定。
// /r2/* は middleware で Basic Auth 済み。この handler は認証後のみ到達する想定。
export async function onRequestGet(context) {
  const parts = context.params.path || [];
  const key = parts.join("/");
  if (!key || key.split("/").some((p) => p === ".." || p === "")) {
    return new Response("bad key", { status: 400 });
  }
  const isImage = /\.(jpe?g|png|webp)$/i.test(key);
  const cache = caches.default;
  // Basic Auth ヘッダを cache key に含めない（秘匿性低下/汚染回避のため URL のみ）。
  const cacheKey = new Request(new URL(context.request.url).toString(), {
    method: "GET",
  });
  if (isImage) {
    const hit = await cache.match(cacheKey);
    if (hit) return hit;
  }
  const object = await context.env.BUCKET.get(key);
  if (object === null) return new Response("not found", { status: 404 });
  const headers = new Headers();
  object.writeHttpMetadata(headers);
  headers.set("etag", object.httpEtag);
  // middleware 通過後のみ到達するが、共有キャッシュ汚染を避けるため private を維持。
  // middleware 通過後のみ到達するが、共有キャッシュ汚染を避けて private を維持。
  headers.set(
    "Cache-Control",
    isImage ? "private, max-age=31536000, immutable" : "private, max-age=60"
  );
  if (new URL(context.request.url).searchParams.get("download") === "1") {
    const name = key.split("/").pop() || "image.jpg";
    headers.set("Content-Disposition", 'attachment; filename="' + name + '"');
  }
  const response = new Response(object.body, { headers });
  if (isImage && response.status === 200) {
    context.waitUntil(cache.put(cacheKey, response.clone()));
  }
  return response;
}
