(() => {
  const modal = document.querySelector("[data-plans-modal]");
  if (!(modal instanceof HTMLDialogElement)) return;

  const openButton = document.querySelector("[data-open-plans]");
  const closeButtons = modal.querySelectorAll("[data-close-plans]");
  const form = modal.querySelector("[data-plan-form]");
  const paymentButton = modal.querySelector("[data-checkout-button]");
  const checkoutStatus = modal.querySelector("[data-checkout-status]");
  const planInputs = modal.querySelectorAll('input[name="plan_id"]');
  if (!(form instanceof HTMLFormElement) || !(paymentButton instanceof HTMLButtonElement)) return;

  const formatPrice = (amount) => `$${Number(amount).toLocaleString("es-CL")} CLP`;

  function updateSelection() {
    const selected = modal.querySelector('input[name="plan_id"]:checked');
    const paymentMode = paymentButton.dataset.paymentMode;
    if (!(selected instanceof HTMLInputElement)) {
      paymentButton.textContent = "Selecciona un plan";
      paymentButton.disabled = true;
      return;
    }

    const price = selected.dataset.recurring === "true"
      ? `${formatPrice(selected.dataset.amount)} / mes`
      : formatPrice(selected.dataset.total);
    paymentButton.textContent = `Ir a pagar ${price}`;
    paymentButton.disabled = paymentMode === "unavailable";
  }

  async function simulateCheckout() {
    paymentButton.disabled = true;
    paymentButton.setAttribute("aria-busy", "true");
    paymentButton.textContent = "Procesando pago de prueba...";
    const minimumLoadingTime = new Promise((resolve) => {
      window.setTimeout(resolve, 1500);
    });
    if (checkoutStatus instanceof HTMLElement) {
      checkoutStatus.hidden = true;
      checkoutStatus.textContent = "";
    }

    try {
      const response = await fetch(form.action, {
        method: "POST",
        body: new FormData(form),
        credentials: "same-origin",
        headers: { Accept: "application/json" },
      });
      if (!response.ok) throw new Error("La solicitud de prueba fue rechazada.");
      const result = await response.json();
      if (typeof result.redirect_url !== "string") {
        throw new Error("La respuesta de prueba no incluyó una confirmación.");
      }

      await minimumLoadingTime;
      window.location.assign(result.redirect_url);
    } catch (error) {
      console.error("Mock mentorship checkout failed.", error);
      if (checkoutStatus instanceof HTMLElement) {
        checkoutStatus.textContent = "No se pudo completar la contratación de prueba. Inténtalo nuevamente.";
        checkoutStatus.hidden = false;
      }
      updateSelection();
    } finally {
      paymentButton.removeAttribute("aria-busy");
    }
  }

  function openModal() {
    if (!modal.open) modal.showModal();
    modal.querySelector('input[name="plan_id"]:checked')?.focus();
  }

  openButton?.addEventListener("click", openModal);
  closeButtons.forEach((button) => {
    button.addEventListener("click", () => modal.close());
  });
  planInputs.forEach((input) => input.addEventListener("change", updateSelection));
  modal.addEventListener("click", (event) => {
    if (event.target === modal) modal.close();
  });
  form.addEventListener("submit", (event) => {
    if (!form.querySelector('input[name="plan_id"]:checked')) {
      event.preventDefault();
      updateSelection();
      return;
    }
    if (paymentButton.dataset.paymentMode === "mock") {
      event.preventDefault();
      simulateCheckout();
    }
  });

  updateSelection();
  if (["failed", "pending"].includes(new URLSearchParams(location.search).get("checkout"))) {
    openModal();
  }
})();
