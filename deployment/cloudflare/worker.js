/**
 * Self-hosted Cloudflare Worker edge streaming proxy for stremio-telegram-debrid.
 *
 * PolyForm Noncommercial License 1.0.0 — Copyright (c) 2026 SunilRoy
 *
 * Required Worker environment variables:
 *   ORIGIN_URL       - HTTPS base URL of your addon instance (no query/fragment/credentials)
 *   CF_STREAM_SECRET - Shared HMAC-SHA256 secret (minimum 16 characters)
 *
 * Optional Worker environment variables:
 *   ALLOWED_ORIGIN   - CORS Access-Control-Allow-Origin value (defaults to "*")
 *
 * Security & privacy notes:
 * - Only forwards /stream/{file,split,zip,subtitle,hls,gdrive,gdrive-sub}/ requests.
 * - Never holds Telegram credentials or session strings.
 * - Never caches media bytes on Cloudflare edge storage (Cache-Control: no-store).
 * - Streams response bodies directly without buffering video data in Worker memory.
 */

const ALLOWED_PREFIXES = [
  "/stream/file/",
  "/stream/split/",
  "/stream/zip/",
  "/stream/subtitle/",
  "/stream/hls/",
  "/stream/gdrive/",
  "/stream/gdrive-sub/",
];
const ALLOWED_KINDS = new Set(["file", "split", "zip", "subtitle", "hls", "gdrive", "gdrive-sub"]);
const PASSTHROUGH_RESPONSE_HEADERS = [
  "content-type",
  "content-length",
  "content-range",
  "accept-ranges",
  "content-disposition",
  "etag",
  "last-modified",
  "retry-after",
  "x-subtitle-encoding",
];
const EXP_RE = /^\d{1,12}$/;
const SIG_RE = /^[0-9a-f]{32}$/i;
const CTRL_RE = /[\x00-\x1f\x7f]/;
const CTRL_OR_WS_RE = /[\s\x00-\x1f\x7f]/;
const STRIP_QUERY_KEYS = new Set(["e", "s", "api_key"]);
const URI_ATTR_RE = /URI="([^"]*)"/g;

const encoder = new TextEncoder();
let cachedSecret = "";
let cachedHmacKey = null;

function buildBaseHeaders(allowedOrigin) {
  const headers = new Headers();
  headers.set("Access-Control-Allow-Origin", allowedOrigin);
  headers.set("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS");
  headers.set("Access-Control-Allow-Headers", "Range, If-Range, Content-Type");
  headers.set(
    "Access-Control-Expose-Headers",
    "Content-Length, Content-Range, Accept-Ranges, Content-Type, X-Subtitle-Encoding"
  );
  headers.set("Cache-Control", "no-store");
  headers.set("Pragma", "no-cache");
  headers.set("X-Content-Type-Options", "nosniff");
  return headers;
}

function errorResponse(status, message, allowedOrigin, extraHeaders = null) {
  const headers = buildBaseHeaders(allowedOrigin);
  headers.set("Content-Type", "text/plain; charset=utf-8");
  if (extraHeaders) {
    for (const [key, value] of Object.entries(extraHeaders)) {
      headers.set(key, value);
    }
  }
  return new Response(message, { status, headers });
}

function parseOriginUrl(rawOrigin) {
  if (typeof rawOrigin !== "string") return null;
  const trimmed = rawOrigin.trim().replace(/\/+$/, "");
  if (!trimmed || trimmed.length > 300 || CTRL_OR_WS_RE.test(trimmed)) return null;
  if (trimmed.includes("@") || trimmed.includes("?") || trimmed.includes("#")) return null;
  let parsed;
  try {
    parsed = new URL(trimmed);
  } catch {
    return null;
  }
  if (
    parsed.protocol !== "https:" ||
    !parsed.hostname ||
    parsed.username ||
    parsed.password ||
    parsed.search ||
    parsed.hash
  ) {
    return null;
  }
  return parsed;
}

function hasUnsafePath(rawPathname) {
  if (!rawPathname || CTRL_RE.test(rawPathname) || rawPathname.includes("\\")) {
    return true;
  }
  const lowerRaw = rawPathname.toLowerCase();
  if (lowerRaw.includes("%00") || lowerRaw.includes("%5c")) {
    return true;
  }

  let candidate = rawPathname;
  for (let pass = 0; pass <= 3; pass++) {
    if (CTRL_RE.test(candidate) || candidate.includes("\\")) {
      return true;
    }
    const segs = candidate.split("/");
    for (const seg of segs) {
      if (seg === ".." || seg === ".") {
        return true;
      }
    }
    if (pass === 3) break;
    let decoded;
    try {
      decoded = decodeURIComponent(candidate);
    } catch {
      return true;
    }
    if (decoded === candidate) break;
    candidate = decoded;
  }
  return false;
}

function parseSignPrefix(rawPathname) {
  if (!ALLOWED_PREFIXES.some((prefix) => rawPathname.startsWith(prefix))) {
    return null;
  }
  const rawSegments = rawPathname.slice(1).split("/");
  if (rawSegments.length < 5) {
    return null;
  }
  const [root, kind, chatId, itemIds, ...rest] = rawSegments;
  if (root !== "stream" || !ALLOWED_KINDS.has(kind)) {
    return null;
  }
  if (!chatId || !itemIds || rest.join("/").length === 0) {
    return null;
  }
  // Reject encoded path separators, traversal, or control chars inside signed prefix segments (up to 3 decode passes).
  for (const seg of [chatId, itemIds]) {
    let candidate = seg;
    for (let pass = 0; pass <= 3; pass++) {
      if (
        candidate.includes("/") ||
        candidate.includes("\\") ||
        candidate === "." ||
        candidate === ".." ||
        /[\x00-\x1f\x7f]/.test(candidate)
      ) {
        return null;
      }
      if (pass === 3) break;
      let decoded;
      try {
        decoded = decodeURIComponent(candidate);
      } catch {
        return null;
      }
      if (decoded === candidate) break;
      candidate = decoded;
    }
  }
  return `/${root}/${kind}/${chatId}/${itemIds}`;
}

function hexToBytes(hex) {
  const bytes = new Uint8Array(hex.length / 2);
  for (let i = 0; i < bytes.length; i++) {
    bytes[i] = parseInt(hex.slice(i * 2, i * 2 + 2), 16);
  }
  return bytes;
}

function constantTimeEqual(a, b) {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) {
    diff |= a[i] ^ b[i];
  }
  return diff === 0;
}

async function getHmacKey(secret) {
  if (cachedHmacKey && cachedSecret === secret) {
    return cachedHmacKey;
  }
  const key = await crypto.subtle.importKey(
    "raw",
    encoder.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"]
  );
  cachedSecret = secret;
  cachedHmacKey = key;
  return key;
}

async function verifySignature(secret, signPrefix, expStr, sigHex) {
  if (!expStr || !sigHex || !EXP_RE.test(expStr) || !SIG_RE.test(sigHex)) {
    return false;
  }
  const exp = Number(expStr);
  const now = Math.floor(Date.now() / 1000);
  if (!Number.isSafeInteger(exp) || now > exp) {
    return false;
  }

  // Signatures are truncated to 16 bytes (32 lowercase hex chars) of HMAC-SHA256.
  // crypto.subtle.verify expects the full 32-byte digest, so we sign and compare
  // the first 16 bytes in constant time.
  const key = await getHmacKey(secret);
  const message = `${signPrefix}:${exp}`;
  const expectedFull = new Uint8Array(
    await crypto.subtle.sign("HMAC", key, encoder.encode(message))
  );
  const expectedPrefix = expectedFull.subarray(0, 16);
  const providedBytes = hexToBytes(sigHex);

  if (typeof crypto.subtle.timingSafeEqual === "function") {
    return crypto.subtle.timingSafeEqual(expectedPrefix, providedBytes);
  }
  return constantTimeEqual(expectedPrefix, providedBytes);
}

function appendSignedParams(rawUri, expStr, sigLower, originUrl, requestOrigin) {
  const trimmed = rawUri.trim();
  if (!trimmed || /^data:/i.test(trimmed) || /^skd:/i.test(trimmed)) {
    return rawUri;
  }

  let isRelative = true;
  if (/^[a-z][a-z0-9+.-]*:/i.test(trimmed) || trimmed.startsWith("//")) {
    isRelative = false;
    try {
      const candidate = trimmed.startsWith("//")
        ? new URL(`https:${trimmed}`)
        : new URL(trimmed);
      const sameHost =
        candidate.origin === originUrl.origin || candidate.origin === requestOrigin;
      if (!sameHost) {
        return rawUri;
      }
      candidate.username = "";
      candidate.password = "";
      if (candidate.origin === originUrl.origin && requestOrigin) {
        const reqOriginUrl = new URL(requestOrigin);
        candidate.protocol = reqOriginUrl.protocol;
        candidate.host = reqOriginUrl.host;
        const originBasePath = originUrl.pathname.replace(/\/+$/, "");
        if (originBasePath && candidate.pathname.startsWith(originBasePath + "/")) {
          candidate.pathname = candidate.pathname.slice(originBasePath.length);
        }
      }
      candidate.searchParams.delete("e");
      candidate.searchParams.delete("s");
      candidate.searchParams.delete("api_key");
      candidate.searchParams.set("e", expStr);
      candidate.searchParams.set("s", sigLower);
      return candidate.toString();
    } catch {
      return rawUri;
    }
  }

  if (!isRelative) return rawUri;

  let hashPart = "";
  let mainPart = trimmed;
  const hashIdx = mainPart.indexOf("#");
  if (hashIdx !== -1) {
    hashPart = mainPart.slice(hashIdx);
    mainPart = mainPart.slice(0, hashIdx);
  }

  let pathPart = mainPart;
  let queryPart = "";
  const queryIdx = mainPart.indexOf("?");
  if (queryIdx !== -1) {
    pathPart = mainPart.slice(0, queryIdx);
    queryPart = mainPart.slice(queryIdx + 1);
  }

  const params = new URLSearchParams(queryPart);
  for (const key of [...params.keys()]) {
    if (STRIP_QUERY_KEYS.has(key.toLowerCase())) {
      params.delete(key);
    }
  }
  params.set("e", expStr);
  params.set("s", sigLower);
  return `${pathPart}?${params.toString()}${hashPart}`;
}

function rewritePlaylist(text, expStr, sigLower, originUrl, requestOrigin) {
  const lines = text.split(/\r?\n/);
  const rewritten = lines.map((line) => {
    const trimmed = line.trim();
    if (!trimmed) {
      return line;
    }
    if (trimmed.startsWith("#")) {
      return line.replace(URI_ATTR_RE, (_match, uriVal) => {
        const signed = appendSignedParams(uriVal, expStr, sigLower, originUrl, requestOrigin);
        return `URI="${signed}"`;
      });
    }
    return appendSignedParams(trimmed, expStr, sigLower, originUrl, requestOrigin);
  });
  return rewritten.join("\n");
}

export default {
  async fetch(request, env) {
    const allowedOrigin =
      typeof env?.ALLOWED_ORIGIN === "string" && env.ALLOWED_ORIGIN.trim()
        ? env.ALLOWED_ORIGIN.trim()
        : "*";

    const originUrl = parseOriginUrl(env?.ORIGIN_URL);
    const secret =
      typeof env?.CF_STREAM_SECRET === "string" ? env.CF_STREAM_SECRET.trim() : "";

    if (!originUrl || secret.length < 16) {
      return errorResponse(503, "Proxy is not configured.", allowedOrigin);
    }

    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: buildBaseHeaders(allowedOrigin) });
    }

    if (request.method !== "GET" && request.method !== "HEAD") {
      return errorResponse(405, "Method not allowed.", allowedOrigin, {
        Allow: "GET, HEAD, OPTIONS",
      });
    }

    let url;
    try {
      url = new URL(request.url);
    } catch {
      return errorResponse(400, "Invalid request URL.", allowedOrigin);
    }

    if (hasUnsafePath(url.pathname)) {
      return errorResponse(400, "Invalid path.", allowedOrigin);
    }

    const signPrefix = parseSignPrefix(url.pathname);
    if (!signPrefix) {
      return errorResponse(403, "Forbidden path.", allowedOrigin);
    }

    const expStr = url.searchParams.get("e") || "";
    const sigHex = url.searchParams.get("s") || "";
    const valid = await verifySignature(secret, signPrefix, expStr, sigHex);
    if (!valid) {
      return errorResponse(403, "Invalid or expired signature.", allowedOrigin);
    }

    const sigLower = sigHex.toLowerCase();
    const basePath = originUrl.pathname.replace(/\/+$/, "");
    const upstreamUrl = new URL(originUrl.toString());
    upstreamUrl.pathname = `${basePath}${url.pathname}`;
    upstreamUrl.search = "";
    for (const [key, value] of url.searchParams.entries()) {
      if (!STRIP_QUERY_KEYS.has(key.toLowerCase())) {
        upstreamUrl.searchParams.append(key, value);
      }
    }

    const upstreamHeaders = new Headers();
    upstreamHeaders.set("X-CF-Proxy-Secret", secret);
    for (const headerName of ["range", "if-range"]) {
      const value = request.headers.get(headerName);
      if (value) {
        upstreamHeaders.set(headerName, value);
      }
    }

    let upstream;
    try {
      upstream = await fetch(upstreamUrl.toString(), {
        method: request.method,
        headers: upstreamHeaders,
        redirect: "manual",
        cf: {
          cacheTtl: 0,
          cacheEverything: false,
        },
      });
    } catch {
      return errorResponse(502, "Upstream origin unreachable.", allowedOrigin);
    }

    const respHeaders = buildBaseHeaders(allowedOrigin);
    for (const headerName of PASSTHROUGH_RESPONSE_HEADERS) {
      const value = upstream.headers.get(headerName);
      if (value !== null) {
        respHeaders.set(headerName, value);
      }
    }

    const contentLengthHeader = upstream.headers.get("content-length");
    const contentLength = contentLengthHeader !== null ? Number(contentLengthHeader) : NaN;
    const exceedsPlaylistLimit =
      Number.isFinite(contentLength) && contentLength > 10 * 1024 * 1024;
    const contentType = (upstream.headers.get("content-type") || "").toLowerCase();
    const isM3u8 =
      url.pathname.toLowerCase().endsWith(".m3u8") || contentType.includes("mpegurl");

    if (
      url.pathname.startsWith("/stream/hls/") &&
      isM3u8 &&
      upstream.status === 200 &&
      !exceedsPlaylistLimit
    ) {
      respHeaders.delete("content-length");
      if (request.method === "HEAD") {
        return new Response(null, {
          status: upstream.status,
          statusText: upstream.statusText,
          headers: respHeaders,
        });
      }
      const playlistText = await upstream.text();
      const rewritten = rewritePlaylist(playlistText, expStr, sigLower, originUrl, url.origin);
      return new Response(rewritten, {
        status: upstream.status,
        statusText: upstream.statusText,
        headers: respHeaders,
      });
    }

    return new Response(request.method === "HEAD" ? null : upstream.body, {
      status: upstream.status,
      statusText: upstream.statusText,
      headers: respHeaders,
    });
  },
};
