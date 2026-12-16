(() => {
  document.querySelectorAll("img[data-image-fallback]").forEach((image) => {
    const fallback = image.getAttribute("data-image-fallback");
    image.addEventListener("error", () => {
      if (fallback && image.getAttribute("src") !== fallback) {
        image.setAttribute("src", fallback);
      }
    }, { once: true });
  });

  document.querySelectorAll("[data-copy-link]").forEach((button) => {
    button.addEventListener("click", async () => {
      const share = button.closest("[data-worker-share]");
      const input = share && share.querySelector("[data-share-input]");
      const feedback = share && share.querySelector("[data-copy-feedback]");

      if (!input || !feedback) {
        return;
      }

      try {
        if (!navigator.clipboard || !navigator.clipboard.writeText) {
          throw new Error("Clipboard API unavailable");
        }
        await navigator.clipboard.writeText(input.value);
        feedback.textContent = "Enlace copiado.";
      } catch {
        input.focus();
        input.select();
        feedback.textContent = "No se pudo copiar automáticamente. Copia el enlace seleccionado.";
      }
    });
  });
})();
