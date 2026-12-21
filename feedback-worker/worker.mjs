const reasons = {
  up: {
    topic: "이런 주제를 더 보고 싶어요",
    practical: "실무에 도움이 돼요",
    depth: "내용이 깊이 있어요",
    source: "이 출처가 마음에 들어요",
  },
  down: {
    topic: "이런 주제를 덜 보고 싶어요",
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

function hasSession(request, name, expected) {
  const cookie = (request.headers.get("Cookie") || "").split(/;\s*/).find((part) => part.startsWith(`${name}=`));
  return sameSecret(cookie?.slice(name.length + 1), expected);
}

function page(content, status = 200, parentOrigin = "") {
  const pageHeaders = { ...headers, "Content-Type": "text/html; charset=utf-8" };
  let frameScript = "";
  if (parentOrigin) {
    const nonce = crypto.randomUUID();
    pageHeaders["Content-Security-Policy"] = headers["Content-Security-Policy"]
      .replace("frame-ancestors 'none'", `frame-ancestors ${parentOrigin}; script-src 'nonce-${nonce}'`);
    frameScript = `<script nonce="${nonce}">
      const content = document.querySelector('main');
      new ResizeObserver(() => {
        parent.postMessage({type:'feedback-height',height:Math.ceil(content.getBoundingClientRect().height),
          feedbackCanceled:content.querySelector('[data-feedback-canceled]') !== null},
          ${JSON.stringify(parentOrigin)});
      }).observe(content);
    </script>`;
  }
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
      .direction-links{display:grid;grid-template-columns:1fr 1fr;gap:10px}
      .direction-links a{display:grid;place-items:center;min-height:3.5rem;border:1px solid GrayText;
        border-radius:8px;color:CanvasText;text-decoration:none;font-size:1.9rem;line-height:1;font-weight:600}
      ${parentOrigin ? `body{padding:0}main{max-width:none;margin:0;padding:2px}main p{margin:4px 0 10px}
        main form{margin:0}.reason-list button{display:block;width:100%;text-align:start;margin:8px 0;
        border:1px solid transparent;border-bottom-color:GrayText;border-radius:4px;background:transparent;color:CanvasText}
        .reason-list button:hover,.reason-list button:focus-visible{border-color:LinkText}
        .reason-list button[aria-pressed=true]{font-weight:650;border-color:LinkText}
        .follow-up{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin:10px 0}` : ""}
    </style><main>${content}</main>${frameScript}</html>`, {
    status, headers: pageHeaders,
  });
}

function votePath(id, vote, status, path = "/vote") {
  const query = new URLSearchParams({ id, vote });
  if (status) query.set("status", status);
  return `${path}?${query}`;
}

function redirect(location, cookie) {
  const responseHeaders = { ...headers, Location: location };
  if (cookie) responseHeaders["Set-Cookie"] = cookie;
  return new Response(null, { status: 303, headers: responseHeaders });
}

function loginForm(render, action, { invalid = false, fallback = "", reason = null } = {}) {
  return render(`<h1>뉴스 피드백</h1>
    ${invalid ? '<p role="alert">코드가 일치하지 않습니다.</p>' : ""}
    ${fallback ? `<p role="alert">브라우저가 이 화면의 로그인을 저장하지 못했습니다.
      <a href="${escapeHtml(fallback)}" target="_blank" rel="noopener">피드백 화면 열기</a></p>` : ""}
    <form method="post" action="${escapeHtml(action)}">
    ${reason !== null ? `<p>선택한 이유를 저장하려면 액세스 코드를 한 번 입력하세요.</p>
      <input type="hidden" name="reason" value="${escapeHtml(reason)}">` : ""}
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

async function hideArticle(request, env, id) {
  const siteOrigin = new URL(env.SITE_URL).origin;
  if (request.headers.get("Origin") !== siteOrigin) return new Response(null, { status: 403, headers });
  const responseHeaders = { ...headers, "Access-Control-Allow-Origin": siteOrigin,
    "Access-Control-Allow-Credentials": "true", Vary: "Origin" };
  const respond = (status) => new Response(null, { status, headers: responseHeaders });
  if (request.method !== "POST") return respond(405);
  if (!hasSession(request, `${cookieName}-inline`, env.VOTE_SESSION_TOKEN)) return respond(401);
  if (!/^[a-f0-9]{16}$/.test(id)) return respond(400);

  const previous = await currentVote(env, id);
  if (previous?.vote === "down") return respond(204);
  const article = previous || await publishedArticle(env, id);
  if (!article) return respond(404);
  await env.DB.prepare(`INSERT INTO feedback (article_id, vote, reason, title, summary, source, publisher)
    VALUES (?, 'down', '', ?, ?, ?, ?) ON CONFLICT(article_id) DO UPDATE SET vote = 'down',
    reason = '', updated_at = excluded.updated_at WHERE feedback.vote = 'up' AND feedback.updated_at = ?`).bind(
    id, article.title, article.summary, article.source, article.publisher, previous?.updated_at ?? null,
  ).run();
  return respond(204);
}

function reasonMenu(render, actionUrl, vote, article, existing, status) {
  const action = escapeHtml(actionUrl);
  const remove = `<form method="post" action="${action}"><button name="action" value="remove">평가 취소</button></form>`;
  if (status === "saved" && existing?.vote === vote) {
    return render(`<p role="status">저장했습니다. 다음 기사 선정에 반영합니다.</p>
      <div class="follow-up">${remove}<a href="${action}">이유 바꾸기</a></div>`);
  }

  const choices = { ...reasons[vote], "": "이유 없이 저장" };
  if (article.publisher) {
    choices.source = `${article.publisher} 기사 ${vote === "up" ? "더" : "덜"} 보기`;
  }
  const options = Object.entries(choices).map(([reason, label]) => {
    const selected = existing?.vote === vote && existing.reason === reason;
    return `<button type="submit" name="reason" value="${reason}" ${selected ? 'aria-pressed="true"' : ""}>${escapeHtml(label)}</button>`;
  }).join("");

  return render(`${status === "removed" && !existing ? '<p role="status" data-feedback-canceled>피드백을 취소했습니다.</p>' : ""}
    <p id="reason-question">어떤 이유로 그렇게 느끼셨나요?</p>
    <form class="reason-list" aria-labelledby="reason-question" method="post" action="${action}">
      <input type="hidden" name="action" value="save">${options}</form>
    ${existing ? `<div class="follow-up">${remove}</div>` : ""}`);
}

function articleForm(render, env, url, id, vote, article, existing) {
  const selectedReason = existing?.vote === vote ? existing.reason : "";
  const options = Object.entries(reasons[vote]).map(([reason, label]) =>
    `<option value="${reason}"${reason === selectedReason ? " selected" : ""}>${escapeHtml(label)}</option>`).join("");
  const status = url.searchParams.get("status");
  const legacyVote = existing?.vote === "up" ? "좋아요" : "싫어요";
  const message = status === "saved" && existing?.vote === vote ? "저장했습니다. 다음 기사 선정에 반영합니다."
    : status === "removed" && !existing ? "피드백을 취소했습니다."
    : existing ? `현재 피드백은 ‘${legacyVote}’입니다.` : "";
  const articleUrl = new URL(`a/${id}.html`, env.SITE_URL);
  const heading = `<h1>${vote === "up" ? "이런 기사 더 보기" : "이런 기사 덜 보기"}</h1>
    <p>${escapeHtml(article.title)}</p>
    <p class="source">${escapeHtml(article.publisher || article.source)}</p>`;
  const navigation = `<nav><a href="${escapeHtml(votePath(id, vote === "up" ? "down" : "up"))}">평가 바꾸기</a>
    · <a href="${escapeHtml(articleUrl)}">기사 보기</a></nav>`;
  return render(`${heading}
    ${message ? `<p role="status">${message}</p>` : ""}
    <form method="post" action="${escapeHtml(votePath(id, vote, null, url.pathname))}">
      <label for="reason">어떤 점이 ${vote === "up" ? "좋았나요" : "아쉬웠나요"}?</label>
      <select id="reason" name="reason"><option value="">이유 선택 안 함</option>${options}</select>
      <button name="action" value="save">저장</button>
      ${existing ? '<button name="action" value="remove">피드백 취소</button>' : ""}
    </form>${navigation}`);
}

async function handleRequest(request, env) {
  const url = new URL(request.url);
  if (url.pathname === "/hide") return hideArticle(request, env, url.searchParams.get("id") || "");
  if (request.method === "GET" && url.pathname === "/export") {
    if (!sameSecret(request.headers.get("Authorization"), env.FEEDBACK_READ_TOKEN && `Bearer ${env.FEEDBACK_READ_TOKEN}`)) {
      return new Response(null, { status: 401, headers });
    }
    const { results } = await env.DB.prepare(`SELECT vote, reason, title, summary, source, publisher FROM feedback
      ORDER BY updated_at DESC, article_id LIMIT 32`).all();
    return Response.json(results, { headers });
  }

  const embedded = url.pathname === "/inline";
  if (!embedded && url.pathname !== "/vote") return new Response(null, { status: 404, headers });
  const parentOrigin = embedded ? new URL(env.SITE_URL).origin : "";
  const render = (content, status) => page(content, status, parentOrigin);
  const id = url.searchParams.get("id") || "";
  const vote = url.searchParams.get("vote");
  if (!/^[a-f0-9]{16}$/.test(id)) {
    return render("<h1>잘못된 피드백 링크입니다.</h1>", 400);
  }
  if (!embedded && vote === null && request.method === "GET") {
    return render(`<h1>기사 피드백</h1><nav class="direction-links" aria-label="기사 피드백">
      <a href="${escapeHtml(votePath(id, "up"))}" aria-label="이런 기사 더 보기" title="이런 기사 더 보기">
        <span aria-hidden="true">👍</span></a>
      <a href="${escapeHtml(votePath(id, "down"))}" aria-label="이런 기사 덜 보기" title="이런 기사 덜 보기">
        <span aria-hidden="true">👎</span></a></nav>`);
  }
  if (!Object.hasOwn(reasons, vote)) {
    return render("<h1>잘못된 피드백 링크입니다.</h1>", 400);
  }
  if (!env.VOTE_ACCESS_CODE || !env.VOTE_SESSION_TOKEN) {
    return render("<h1>피드백을 준비 중입니다.</h1>", 503);
  }

  const name = embedded ? `${cookieName}-inline` : cookieName;
  const signedIn = hasSession(request, name, env.VOTE_SESSION_TOKEN);
  const actionUrl = votePath(id, vote, null, url.pathname);
  if (request.method === "GET") {
    if (!signedIn && !embedded) return loginForm(render, actionUrl);
    const status = url.searchParams.get("status");
    if (!signedIn && (status === "unlocked" || status === "saved")) {
      return loginForm(render, actionUrl, { fallback: votePath(id, vote) });
    }
    const existing = signedIn ? await currentVote(env, id) : null;
    if (!embedded && !existing && status === "removed") {
      return render(`<h1>피드백을 취소했습니다.</h1>
        <p><a href="${escapeHtml(actionUrl)}">다시 평가하기</a></p>`);
    }
    const article = existing || await publishedArticle(env, id);
    if (!article) return render("<h1>기사를 찾을 수 없습니다.</h1>", 404);
    return embedded ? reasonMenu(render, actionUrl, vote, article, existing, status)
      : articleForm(render, env, url, id, vote, article, existing);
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
  const reason = form.get("reason") ?? "";
  if (reason && !Object.hasOwn(reasons[vote], reason)) {
    return render("<h1>선택한 이유를 확인해 주세요.</h1>", 400);
  }
  let action = form.get("action");
  let sessionCookie;
  if (!signedIn) {
    const draft = embedded && form.has("reason") ? reason : null;
    if (embedded && action === "save") return loginForm(render, actionUrl, { reason: draft });
    if (action !== "unlock" || !sameSecret(form.get("code"), env.VOTE_ACCESS_CODE)) {
      return loginForm(render, actionUrl, { invalid: true, reason: draft });
    }
    const policy = embedded ? "SameSite=None; Partitioned" : "SameSite=Lax";
    sessionCookie = `${name}=${env.VOTE_SESSION_TOKEN}; Path=/; Secure; HttpOnly; ${policy}; Max-Age=31536000`;
    if (draft === null) return redirect(votePath(id, vote, embedded ? "unlocked" : null, url.pathname), sessionCookie);
    action = "save";
  } else if (embedded && action === "unlock" && form.has("reason")) {
    // A different open menu may have signed in while this form was on screen.
    action = "save";
  }
  if (action === "remove") {
    await env.DB.prepare("DELETE FROM feedback WHERE article_id = ?").bind(id).run();
    return redirect(votePath(id, vote, "removed", url.pathname));
  }
  if (action !== "save") {
    return render("<h1>선택한 이유를 확인해 주세요.</h1>", 400);
  }
  const article = await currentVote(env, id) || await publishedArticle(env, id);
  if (!article) return render("<h1>기사를 찾을 수 없습니다.</h1>", 404);
  await env.DB.prepare(`INSERT INTO feedback (article_id, vote, reason, title, summary, source, publisher)
    VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(article_id) DO UPDATE SET vote = excluded.vote,
    reason = excluded.reason, updated_at = excluded.updated_at`).bind(
    id, vote, reason, article.title, article.summary, article.source, article.publisher,
  ).run();
  return redirect(votePath(id, vote, "saved", url.pathname), sessionCookie);
}

export default {
  async fetch(request, env) {
    try {
      return await handleRequest(request, env);
    } catch (error) {
      console.error("Feedback request failed", error.message);
      const parentOrigin = new URL(request.url).pathname === "/inline" && env.SITE_URL ? new URL(env.SITE_URL).origin : "";
      return page("<h1>피드백을 처리하지 못했습니다.</h1><p>잠시 후 다시 시도해 주세요.</p>", 503, parentOrigin);
    }
  },
};
