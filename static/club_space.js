(() => {
  const dialog = document.querySelector(".club-discussion-dialog");
  if (!(dialog instanceof HTMLDialogElement)) return;

  const frame = dialog.querySelector("iframe");
  const closeButton = dialog.querySelector("[data-close-discussion]");

  document.addEventListener("click", (event) => {
    if (!(event.target instanceof Element)) return;
    const link = event.target.closest("a[data-club-discussion]");
    if (!link || !frame || typeof dialog.showModal !== "function") return;

    const discussionUrl = new URL(link.href, window.location.href);
    if (discussionUrl.origin !== window.location.origin) return;

    event.preventDefault();
    discussionUrl.searchParams.set("embed", "1");
    frame.src = discussionUrl.toString();
    dialog.showModal();
  });

  closeButton?.addEventListener("click", () => dialog.close());

  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) dialog.close();
  });

  dialog.addEventListener("close", () => {
    if (frame) frame.src = "about:blank";
  });

  const navLinks = Array.from(document.querySelectorAll(".club-space-nav a[href^='#']"));
  const navSections = navLinks
    .map((link) => document.querySelector(link.getAttribute("href")))
    .filter((section) => section instanceof HTMLElement);

  if ("IntersectionObserver" in window && navSections.length) {
    const observer = new IntersectionObserver((entries) => {
      const visibleSection = entries
        .filter((entry) => entry.isIntersecting)
        .sort((left, right) => right.intersectionRatio - left.intersectionRatio)[0];
      if (!visibleSection) return;

      navLinks.forEach((link) => {
        const isCurrent = link.hash === `#${visibleSection.target.id}`;
        if (isCurrent) {
          link.setAttribute("aria-current", "location");
        } else {
          link.removeAttribute("aria-current");
        }
      });
    }, { rootMargin: "-100px 0px -65% 0px", threshold: [0, 0.2, 0.5] });

    navSections.forEach((section) => observer.observe(section));
  }
})();
