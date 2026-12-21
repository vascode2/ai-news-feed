(() => {
  const sheet = document.getElementById("feedback-menu");
  if (!sheet?.showModal) return;

  const voteEndpoint = new URL(`${document.currentScript.dataset.feedbackBase}/vote`);
  const heading = sheet.querySelector("h2");
  const direction = sheet.querySelector(".feedback-direction");
  const picker = sheet.querySelector(".feedback-picker");
  let opener;
  let voteUrl;
  let frame;

  for (const more of document.querySelectorAll(".feedback-more")) more.hidden = false;

  function chooseDirection(vote) {
    const positive = vote === "up";
    heading.textContent = positive ? "👍 이런 기사 더 보기" : "👎 이런 기사 덜 보기";
    direction.hidden = true;
    const url = new URL(voteUrl);
    url.pathname = voteEndpoint.pathname.replace(/\/vote$/, "/inline");
    url.searchParams.set("vote", vote);
    frame = document.createElement("iframe");
    frame.title = "기사 피드백 이유 선택";
    frame.sandbox.add("allow-forms", "allow-popups", "allow-same-origin", "allow-scripts");
    frame.src = url.href;
    picker.replaceChildren(frame);
  }

  document.addEventListener("click", (event) => {
    const control = event.target.closest(".feedback > [aria-controls=feedback-menu]");
    if (!control || event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey ||
        event.shiftKey || event.altKey) return;

    const link = control.matches("a") ? control : control.parentElement.querySelector("a");
    if (!link) return;
    const url = new URL(link.href);
    if (url.origin !== voteEndpoint.origin || url.pathname !== voteEndpoint.pathname) return;
    event.preventDefault();
    opener = control;
    voteUrl = url;
    heading.textContent = "기사 피드백";
    direction.hidden = control === link;
    sheet.showModal();
    if (control === link) chooseDirection(url.searchParams.get("vote"));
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
    opener?.focus({ preventScroll: true });
  });

  window.addEventListener("message", (event) => {
    if (!frame || event.source !== frame.contentWindow || event.origin !== voteEndpoint.origin ||
        event.data?.type !== "feedback-height") return;
    const height = event.data.height;
    if (Number.isInteger(height) && height > 0) frame.style.height = `${Math.min(height, 1000)}px`;
  });
})();
