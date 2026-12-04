// R2 の object を same-origin で返す。bucket は private（r2.dev は無効）。
export async function onRequestGet(context) {
  const parts = context.params.path || [];
  const key = parts.join("/");
  if (!key || key.split("/").some((p) => p === ".." || p === "")) {
    return new Response("bad key", { status: 400 });
  }
  const object = await context.env.BUCKET.get(key);
  if (object === null) return new Response("not found", { status: 404 });
  const headers = new Headers();
  object.writeHttpMetadata(headers);
  headers.set("etag", object.httpEtag);
  headers.set("Cache-Control", "private, max-age=300");
  if (new URL(context.request.url).searchParams.get("download") === "1") {
    const name = key.split("/").pop() || "image.jpg";
    headers.set("Content-Disposition", 'attachment; filename="' + name + '"');
  }
  return new Response(object.body, { headers });
}
