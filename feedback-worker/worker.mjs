const reasons = {
  up: {
    topic: "이런 주제를 더 보고 싶어요",
    practical: "실무에 도움이 돼요",
    depth: "내용이 깊이 있어요",
    source: "이 출처가 마음에 들어요",
  },
  down: {
    topic: "이 주제에 관심이 없어요",
    quality: "내용이 아쉽거나 깊이가 부족해요",
    source: "이 출처가 마음에 안 들어요",
    duplicate: "이미 본 소식이에요",
  },
};
const cookieName = "__Host-ai-news-feedback";
const headers = {
  "Cache-Control": "no-store",
  "X-Content-Type-Options": "nosniff",
  // Same-origin form POSTs must include their Origin for the request check below.
  "Referrer-Policy": "same-origin",
  "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
};
const encoder = new TextEncoder();

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[char]);
}

function sameSecret(value, expected) {
  if (!value || !expected) return false;
  const a = encoder.encode(value);
  const b = encoder.encode(expected);
  return a.length === b.length && crypto.subtle.timingSafeEqual(a, b);
}

function page(content, status = 200) {
  return new Response(`<!doctype html><html lang="ko"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>뉴스 피드백</title><style>
      :root{color-scheme:light dark;font:17px/1.55 system-ui,sans-serif}
      body{margin:0;padding:24px}main{max-width:28rem;margin:4vh auto}
      h1{font-size:1.45rem;margin:0 0 10px}p{overflow-wrap:anywhere}
      .source{color:GrayText;margin:0 0 24px}form{margin-block:16px}
      label{display:block;font-weight:600}select,input,button{box-sizing:border-box;
      font:inherit;border:1px solid GrayText;border-radius:8px;padding:11px 12px}
      select,input{width:100%;margin:6px 0 14px;background:Canvas;color:CanvasText}
      button{cursor:pointer}button[value=save],button[value=unlock]{background:#1a5fd0;
      color:#fff;border-color:#1a5fd0}a{color:LinkText}nav{margin-top:24px}
    </style><main>${content}</main></html>`, {
    status, headers: { ...headers, "Content-Type": "text/html; charset=utf-8" },
  });
}

function votePath(id, vote, status) {
  const query = new URLSearchParams({ id, vote });
  if (status) query.set("status", status);
  return `/vote?${query}`;
}

function redirect(location, cookie) {
  const responseHeaders = { ...headers, Location: location };
  if (cookie) responseHeaders["Set-Cookie"] = cookie;
  return new Response(null, { status: 303, headers: responseHeaders });
}

function loginForm(action, invalid = false) {
  return page(`<h1>뉴스 피드백</h1><p>이 기기에서 피드백을 남기려면 액세스 코드를 입력하세요.</p>
    ${invalid ? '<p role="alert">코드가 일치하지 않습니다.</p>' : ""}
    <form method="post" action="${escapeHtml(action)}">
    <label for="code">액세스 코드</label>
    <input id="code" name="code" type="password" autocomplete="current-password" required maxlength="128">
    <button name="action" value="unlock">계속</button></form>`, invalid ? 401 : 200);
}

async function currentVote(env, id) {
  return env.DB.prepare("SELECT * FROM feedback WHERE article_id = ?").bind(id).first();
}

async function publishedArticle(env, id) {
  const response = await fetch(new URL("feedback-articles.json", env.SITE_URL), {
    redirect: "manual",
  });
  if (!response.ok) throw new Error("Article catalogue unavailable");
  const article = (await response.json())[id];
  if (!article) return null;
  if (!["title", "summary", "source", "publisher"].every((key) => typeof article[key] === "string")) {
    throw new Error("Invalid article catalogue");
  }
  return article;
}

function articleForm(env, url, id, vote, article, existing) {
  const selectedReason = existing?.vote === vote ? existing.reason : "";
  const options = Object.entries(reasons[vote]).map(([reason, label]) =>
    `<option value="${reason}"${reason === selectedReason ? " selected" : ""}>${label}</option>`).join("");
  const status = url.searchParams.get("status");
  const legacyVote = existing?.vote === "up" ? "좋아요" : "싫어요";
  const message = status === "saved" && existing?.vote === vote ? "저장했습니다. 다음 기사 선정에 반영합니다."
    : existing ? `현재 피드백은 ‘${legacyVote}’입니다.` : "";
  const articleUrl = new URL(`a/${id}.html`, env.SITE_URL);
  return page(`<h1>${vote === "up" ? "👍 좋아요" : "👎 싫어요"}</h1>
    <p>${escapeHtml(article.title)}</p>
    <p class="source">${escapeHtml(article.publisher || article.source)}</p>
    ${message ? `<p role="status">${message}</p>` : ""}
    <form method="post" action="${escapeHtml(votePath(id, vote))}">
      <label for="reason">어떤 점이 ${vote === "up" ? "좋았나요" : "아쉬웠나요"}?</label>
      <select id="reason" name="reason"><option value="">이유 선택 안 함</option>${options}</select>
      <button name="action" value="save">저장</button>
      ${existing ? '<button name="action" value="remove">피드백 취소</button>' : ""}
    </form>
    <nav><a href="${escapeHtml(votePath(id, vote === "up" ? "down" : "up"))}">평가 바꾸기</a>
    · <a href="${escapeHtml(articleUrl)}">기사 보기</a></nav>`);
}

async function handleRequest(request, env) {
  const url = new URL(request.url);
  if (request.method === "GET" && url.pathname === "/export") {
    if (!sameSecret(request.headers.get("Authorization"), env.FEEDBACK_READ_TOKEN && `Bearer ${env.FEEDBACK_READ_TOKEN}`)) {
      return new Response(null, { status: 401, headers });
    }
    const { results } = await env.DB.prepare(`SELECT vote, reason, title, summary, source, publisher FROM feedback
      ORDER BY updated_at DESC, article_id LIMIT 32`).all();
    return Response.json(results, { headers });
  }

  if (url.pathname !== "/vote") return new Response(null, { status: 404, headers });
  const id = url.searchParams.get("id") || "";
  const vote = url.searchParams.get("vote");
  if (!/^[a-f0-9]{16}$/.test(id) || !Object.hasOwn(reasons, vote)) {
    return page("<h1>잘못된 피드백 링크입니다.</h1>", 400);
  }
  if (!env.VOTE_ACCESS_CODE || !env.VOTE_SESSION_TOKEN) {
    return page("<h1>피드백을 준비 중입니다.</h1>", 503);
  }

  const cookie = (request.headers.get("Cookie") || "").split(/;\s*/).find((part) => part.startsWith(`${cookieName}=`));
  const signedIn = sameSecret(cookie?.slice(cookieName.length + 1), env.VOTE_SESSION_TOKEN);
  const actionUrl = votePath(id, vote);
  if (request.method === "GET") {
    if (!signedIn) return loginForm(actionUrl);
    const existing = await currentVote(env, id);
    if (!existing && url.searchParams.get("status") === "removed") {
      return page(`<h1>피드백을 취소했습니다.</h1>
        <p><a href="${escapeHtml(actionUrl)}">다시 평가하기</a></p>`);
    }
    const article = existing || await publishedArticle(env, id);
    return article ? articleForm(env, url, id, vote, article, existing) : page("<h1>기사를 찾을 수 없습니다.</h1>", 404);
  }
  if (request.method !== "POST") return new Response(null, { status: 405, headers: { ...headers, Allow: "GET, POST" } });
  if (request.headers.get("Origin") !== url.origin) return new Response(null, { status: 403, headers });
  if (!request.headers.get("Content-Type")?.startsWith("application/x-www-form-urlencoded")) {
    return new Response(null, { status: 415, headers });
  }
  const length = Number(request.headers.get("Content-Length"));
  if (!Number.isSafeInteger(length) || length <= 0 || length > 2048) {
    return new Response(null, { status: 413, headers });
  }
  const form = new URLSearchParams(await request.text());
  const action = form.get("action");
  if (!signedIn) {
    if (action !== "unlock") return loginForm(actionUrl, true);
    if (!sameSecret(form.get("code"), env.VOTE_ACCESS_CODE)) return loginForm(actionUrl, true);
    return redirect(actionUrl, `${cookieName}=${env.VOTE_SESSION_TOKEN}; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=31536000`);
  }
  if (action === "remove") {
    await env.DB.prepare("DELETE FROM feedback WHERE article_id = ?").bind(id).run();
    return redirect(votePath(id, vote, "removed"));
  }
  const reason = form.get("reason") || "";
  if (action !== "save" || (reason && !Object.hasOwn(reasons[vote], reason))) {
    return page("<h1>선택한 이유를 확인해 주세요.</h1>", 400);
  }
  const article = await currentVote(env, id) || await publishedArticle(env, id);
  if (!article) return page("<h1>기사를 찾을 수 없습니다.</h1>", 404);
  await env.DB.prepare(`INSERT INTO feedback (article_id, vote, reason, title, summary, source, publisher)
    VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(article_id) DO UPDATE SET vote = excluded.vote,
    reason = excluded.reason, updated_at = excluded.updated_at`).bind(
    id, vote, reason, article.title, article.summary, article.source, article.publisher,
  ).run();
  return redirect(votePath(id, vote, "saved"));
}

export default {
  async fetch(request, env) {
    try {
      return await handleRequest(request, env);
    } catch (error) {
      console.error("Feedback request failed", error.message);
      return page("<h1>피드백을 처리하지 못했습니다.</h1><p>잠시 후 다시 시도해 주세요.</p>", 503);
    }
  },
};
