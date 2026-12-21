(() => {
  const sheet = document.getElementById("feedback-menu");
  if (!sheet?.showModal) return;

  const voteEndpoint = new URL(`${document.currentScript.dataset.feedbackBase}/vote`);
  const heading = sheet.querySelector("h2");
  const direction = sheet.querySelector(".feedback-direction");
  const picker = sheet.querySelector(".feedback-picker");
  const hiddenNote = sheet.querySelector(".feedback-hidden-note");
  const notice = document.getElementById("feedback-hidden");
  const redisplay = notice.querySelector("button");
  const articles = [...document.querySelectorAll("[data-feedback-item]")];
  const storageKey = "ai-news-feed:hidden-articles";
  let hidden = new Set();
  let lastHidden;
  let opener;
  let voteUrl;
  let frame;

  function applyVisibility() {
    for (const article of articles) article.hidden = hidden.has(article.dataset.feedbackItem);
  }

  function loadHidden() {
    try {
      const saved = JSON.parse(localStorage.getItem(storageKey) || "[]");
      if (Array.isArray(saved)) hidden = new Set(saved);
    } catch {
      // Keep the current view usable when storage is unavailable.
    }
    applyVisibility();
    const detail = document.querySelector(".feedback-article[hidden]");
    lastHidden = detail?.dataset.feedbackItem ?? lastHidden;
    notice.hidden = !hidden.has(lastHidden);
  }

  function setHidden(id, hide) {
    loadHidden();
    if (hide) {
      hidden.add(id);
      lastHidden = id;
    } else {
      hidden.delete(id);
    }
    try {
      localStorage.setItem(storageKey, JSON.stringify([...hidden]));
    } catch {
      // The choice still applies for this view.
    }
    applyVisibility();
    notice.hidden = !hidden.has(lastHidden);
  }

  loadHidden();
  window.addEventListener("pageshow", loadHidden);
  window.addEventListener("storage", (event) => {
    if (event.key === storageKey) loadHidden();
  });
  redisplay.addEventListener("click", () => {
    const id = lastHidden;
    setHidden(id, false);
    articles.find((article) => article.dataset.feedbackItem === id)?.querySelector(".feedback-more")?.focus();
  });

  async function chooseDirection(vote) {
    heading.textContent = vote === "up" ? "이런 기사 더 보기" : "이런 기사 덜 보기";
    direction.hidden = true;
    const selected = voteUrl;
    const url = new URL(selected);
    if (vote === "down") {
      setHidden(url.searchParams.get("id"), true);
      hiddenNote.hidden = false;
      const hideUrl = new URL(url);
      hideUrl.pathname = voteEndpoint.pathname.replace(/\/vote$/, "/hide");
      await fetch(hideUrl, { method: "POST", credentials: "include", keepalive: true,
        signal: AbortSignal.timeout?.(3000) }).catch(() => {});
      if (!sheet.open || selected !== voteUrl) return;
    }
    url.pathname = voteEndpoint.pathname.replace(/\/vote$/, "/inline");
    url.searchParams.set("vote", vote);
    frame = document.createElement("iframe");
    frame.title = "기사 피드백 이유 선택";
    frame.sandbox.add("allow-forms", "allow-popups", "allow-same-origin", "allow-scripts");
    // Keep the choices from moving under a tap while the frame measures itself.
    frame.style.visibility = "hidden";
    const embedded = frame;
    frame.addEventListener("load", () => setTimeout(() => { embedded.style.visibility = ""; }, 500), { once: true });
    frame.src = url.href;
    picker.replaceChildren(frame);
  }

  document.addEventListener("click", (event) => {
    const link = event.target.closest("a.feedback-more[aria-controls=feedback-menu]");
    if (!link || event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey ||
        event.shiftKey || event.altKey) return;

    const url = new URL(link.href);
    if (url.origin !== voteEndpoint.origin || url.pathname !== voteEndpoint.pathname) return;
    if (!/^[a-f0-9]{16}$/.test(url.searchParams.get("id") || "")) return;
    event.preventDefault();
    opener = link;
    voteUrl = url;
    heading.textContent = "기사 피드백";
    direction.hidden = false;
    hiddenNote.hidden = true;
    sheet.showModal();
  });

  direction.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-direction]");
    if (button) chooseDirection(button.dataset.direction);
  });

  sheet.addEventListener("click", (event) => {
    if (event.target === sheet) {
      const box = sheet.getBoundingClientRect();
      if (event.clientX < box.left || event.clientX > box.right ||
          event.clientY < box.top || event.clientY > box.bottom) sheet.close();
    }
  });
  sheet.addEventListener("close", () => {
    picker.replaceChildren();
    frame = undefined;
    const restoreFocus = opener?.closest("[data-feedback-item]")?.hidden ? redisplay : opener;
    restoreFocus?.focus({ preventScroll: true });
  });

  window.addEventListener("message", (event) => {
    if (!frame || event.source !== frame.contentWindow || event.origin !== voteEndpoint.origin ||
        event.data?.type !== "feedback-height") return;
    if (event.data.feedbackCanceled && hidden.has(voteUrl.searchParams.get("id"))) {
      setHidden(voteUrl.searchParams.get("id"), false);
      hiddenNote.hidden = true;
    }
    const height = event.data.height;
    if (Number.isInteger(height) && height > 0) {
      frame.style.height = `${Math.min(height, 1000)}px`;
      frame.style.visibility = "";
    }
  });
})();
