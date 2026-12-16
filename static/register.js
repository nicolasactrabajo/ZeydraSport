(() => {
  const form = document.getElementById("register-form");
  const passwordInput = document.getElementById("register-password");
  const strength = document.querySelector(".password-strength");
  const levelLabel = document.getElementById("register-password-level");
  const meter = document.querySelector(".password-strength__meter");
  const fill = document.querySelector(".password-strength__fill");
  const hint = document.getElementById("register-password-hint");
  const submitButton = form.querySelector('button[type="submit"]');

  const scorePassword = (password) => {
    const characters = Array.from(password);
    const hasLetter = /\p{L}/u.test(password);
    const hasDigit = /\p{Nd}/u.test(password);
    const canRegister = characters.length >= 8 && hasLetter && hasDigit;

    if (!canRegister) {
      return { level: 0, canRegister, characters, hasLetter, hasDigit };
    }

    const hasUppercase = /\p{Lu}/u.test(password);
    const hasLowercase = /\p{Ll}/u.test(password);
    const hasSymbol = /[^\p{L}\p{N}\s]/u.test(password);
    const isVerySecure =
      characters.length >= 12 && hasUppercase && hasLowercase && hasSymbol;

    return {
      level: isVerySecure ? 2 : 1,
      canRegister,
      characters,
      hasLetter,
      hasDigit,
      hasUppercase,
      hasLowercase,
      hasSymbol,
    };
  };

  const updateStrength = () => {
    const password = passwordInput.value;
    const result = scorePassword(password);
    const labels = ["Poco segura", "Medianamente segura", "Muy segura"];
    const label = labels[result.level];

    let message;
    if (!password) {
      message = "Usa al menos 8 caracteres e incluye letras y números.";
    } else if (!result.canRegister) {
      const missing = [];
      if (result.characters.length < 8) {
        missing.push(`al menos ${8 - result.characters.length} caracteres`);
      }
      if (!result.hasLetter) missing.push("letras");
      if (!result.hasDigit) missing.push("números");
      message = `Añade ${missing.join(" y ")} para poder crear la cuenta.`;
    } else if (result.level === 1) {
      const missing = [];
      if (result.characters.length < 12) missing.push("más longitud");
      if (!result.hasUppercase) missing.push("mayúsculas");
      if (!result.hasLowercase) missing.push("minúsculas");
      if (!result.hasSymbol) missing.push("símbolos");
      message = missing.length
        ? `Añade ${missing.join(", ")} para que sea muy segura.`
        : "Combina más elementos para mejorarla.";
    } else {
      message = "Buena combinación de longitud y variedad.";
    }

    strength.dataset.level = ["weak", "medium", "strong"][result.level];
    levelLabel.textContent = label;
    hint.textContent = message;
    fill.style.width = password ? `${((result.level + 1) / 3) * 100}%` : "0";
    meter.setAttribute("aria-valuenow", password ? String(result.level + 1) : "0");
    meter.setAttribute("aria-valuetext", label);
    passwordInput.setCustomValidity(
      result.canRegister
        ? ""
        : "Usa al menos 8 caracteres e incluye letras y números."
    );
    submitButton.disabled = !result.canRegister;
  };

  passwordInput.addEventListener("input", updateStrength);
  form.addEventListener("submit", (event) => {
    if (!scorePassword(passwordInput.value).canRegister) {
      event.preventDefault();
      passwordInput.reportValidity();
      passwordInput.focus();
    }
  });

  updateStrength();
})();
