(() => {
  const voteEndpoint = new URL(`${document.currentScript.dataset.feedbackBase}/vote`);
  const frames = new Map();

  document.addEventListener("click", (event) => {
    const link = event.target.closest(".feedback > a[aria-controls]");
    if (!link || event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey ||
        event.shiftKey || event.altKey) return;

    const url = new URL(link.href);
    if (url.origin !== voteEndpoint.origin || url.pathname !== voteEndpoint.pathname) return;
    const panel = document.getElementById(link.getAttribute("aria-controls"));
    if (!panel || panel.parentElement !== link.parentElement) return;
    event.preventDefault();

    const closing = link.getAttribute("aria-expanded") === "true";
    const previous = panel.querySelector("iframe");
    if (previous) frames.delete(previous.contentWindow);
    panel.replaceChildren();
    panel.hidden = closing;
    for (const control of link.parentElement.querySelectorAll("a[aria-expanded]")) {
      control.setAttribute("aria-expanded", String(control === link && !closing));
    }
    if (closing) return;

    url.pathname = voteEndpoint.pathname.replace(/\/vote$/, "/inline");
    const frame = document.createElement("iframe");
    frame.title = `${link.textContent.trim()} 이유 선택`;
    frame.sandbox.add("allow-forms", "allow-popups", "allow-same-origin", "allow-scripts");
    frame.src = url.href;
    panel.append(frame);
    frames.set(frame.contentWindow, frame);
  });

  window.addEventListener("message", (event) => {
    const frame = frames.get(event.source);
    if (!frame || event.origin !== voteEndpoint.origin || event.data?.type !== "feedback-height") return;
    const height = event.data.height;
    if (Number.isInteger(height) && height > 0) frame.style.height = `${Math.min(height, 1000)}px`;
  });
})();
