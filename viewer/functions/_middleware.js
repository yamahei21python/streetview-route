// Basic Auth。パスワードは Pages の secret VIEWER_PASSWORD（コードに置かない）。
// 素材・manifest・画像（/r2/*）すべてに掛かる。ユーザー名は任意。
export async function onRequest(context) {
  const password = context.env.VIEWER_PASSWORD;
  const header = context.request.headers.get("Authorization") || "";
  let ok = false;
  if (password && header.startsWith("Basic ")) {
    try {
      const decoded = atob(header.slice(6));
      const separator = decoded.indexOf(":");
      ok = separator >= 0 && decoded.slice(separator + 1) === password;
    } catch (_err) {
      ok = false;
    }
  }
  const url = new URL(context.request.url);
  const storeToken = context.env.STORE_TOKEN;
  if (
    url.pathname === "/api/store" &&
    storeToken &&
    context.request.headers.get("x-store-token") === storeToken
  ) {
    return context.next();
  }
  if (!ok) {
    return new Response("Authentication required", {
      status: 401,
      headers: {
        "WWW-Authenticate": 'Basic realm="streetview-route", charset="UTF-8"',
        "Cache-Control": "no-store",
      },
    });
  }
  return context.next();
}
