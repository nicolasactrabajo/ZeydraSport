// ======================================================
// 1. Toggle del menú de administrador (inicio.html)
// ======================================================
document.addEventListener("DOMContentLoaded", () => {
  const attachImageFallback = (image) => {
    const fallback = image.getAttribute("data-image-fallback");
    if (!fallback) return;
    image.addEventListener("error", () => {
      if (fallback && image.getAttribute("src") !== fallback) {
        image.setAttribute("src", fallback);
      }
    }, { once: true });
  };

  document.querySelectorAll("img[data-image-fallback]").forEach(attachImageFallback);

  const fallbackObserver = new MutationObserver((mutations) => {
    mutations.forEach((mutation) => {
      mutation.addedNodes.forEach((node) => {
        if (!(node instanceof Element)) return;
        if (node.matches("img[data-image-fallback]")) {
          attachImageFallback(node);
        }
        node.querySelectorAll("img[data-image-fallback]").forEach(attachImageFallback);
      });
    });
  });
  fallbackObserver.observe(document.body, { childList: true, subtree: true });
});

document.addEventListener("DOMContentLoaded", function () {
  const btn = document.getElementById("btnMenu");
  const menu = document.getElementById("menuOpciones");

  if (btn && menu) {
    btn.addEventListener("click", function (e) {
      e.stopPropagation();
      menu.style.display = menu.style.display === "block" ? "none" : "block";
    });

    document.addEventListener("click", function () {
      if (menu.style.display === "block") {
        menu.style.display = "none";
      }
    });
  }
});


// ======================================================
// 2. Buscador + filtro por rol en gestión de usuarios
// ======================================================
document.addEventListener("DOMContentLoaded", () => {
  const table = document.getElementById("usersTable");
  const roleFilter = document.getElementById("roleFilter");
  const userSearch = document.getElementById("userSearch");
  const noResults = document.getElementById("noResults");

  if (!table || !roleFilter || !userSearch) return;

  const normalizeText = (txt) =>
    (txt || "")
      .toString()
      .toLowerCase()
      .normalize("NFD")
      .replace(/[\u0300-\u036f]/g, "")
      .trim();

  function applyFilters() {
    const roleValue = normalizeText(roleFilter.value);
    const searchValue = normalizeText(userSearch.value);

    const rows = table.querySelectorAll("tbody tr");
    let visibleCount = 0;

    rows.forEach(row => {
      const rowRole = normalizeText(row.dataset.role);

      const name = normalizeText(
        row.querySelector(".col-name")?.innerText
      );
      const email = normalizeText(
        row.querySelector(".col-email")?.innerText
      );

      const roleMatch = (roleValue === "all") || (rowRole === roleValue);
      const searchMatch =
        searchValue === "" ||
        name.includes(searchValue) ||
        email.includes(searchValue);

      if (roleMatch && searchMatch) {
        row.style.display = "";
        visibleCount++;
      } else {
        row.style.display = "none";
      }
    });

    if (noResults) {
      noResults.style.display = visibleCount === 0 ? "block" : "none";
    }
  }

  roleFilter.addEventListener("change", applyFilters);
  userSearch.addEventListener("input", applyFilters);
  userSearch.addEventListener("keyup", applyFilters);

  applyFilters();
});


// ======================================================
// 3. Render dinámico + filtros de clubes (clubs.html)
// ======================================================
document.addEventListener("DOMContentLoaded", () => {
  const clubsList = document.getElementById("clubsList");
  const filterComuna = document.getElementById("filterComuna");
  const filterTipo = document.getElementById("filterTipo");
  const searchClub = document.getElementById("searchClub");

  if (!clubsList || !filterComuna || !filterTipo || !searchClub) return;

  const clubs = window.CLUBS_DATA || [];
  const joinedIds = new Set(window.JOINED_IDS || []);
  const pendingIds = new Set(window.PENDING_IDS || []);
  const managedIds = new Set(window.MANAGED_IDS || []);
  const userRole = window.USER_ROLE || "usuario";

  const normalizeText = (txt) =>
    (txt || "")
      .toString()
      .toLowerCase()
      .normalize("NFD")
      .replace(/[\u0300-\u036f]/g, "")
      .trim();

  const escapeHtml = (value) =>
    String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/\"/g, "&quot;")
      .replace(/'/g, "&#039;");

  const addHttp = (url) => {
    if (!url) return "";
    return /^https?:\/\//i.test(url) ? url : `https://${url}`;
  };

  const renderSocialLinks = (c) => {
    const links = [];

    if (c.website) {
      links.push(`<a class="club-social" href="${addHttp(c.website)}" target="_blank" rel="noreferrer" aria-label="Web del club">🌐</a>`);
    }

    if (c.instagram) {
      const ig = c.instagram.trim().replace(/^@/, "");
      links.push(`<a class="club-social" href="https://instagram.com/${encodeURIComponent(ig)}" target="_blank" rel="noreferrer" aria-label="Instagram del club">📷</a>`);
    }

    if (c.whatsapp) {
      const numero = c.whatsapp.replace(/\D/g, "");
      if (numero) {
        links.push(`<a class="club-social" href="https://wa.me/${numero}" target="_blank" rel="noreferrer" aria-label="WhatsApp del club">💬</a>`);
      }
    }

    return links.length ? `<div class="club-socials">${links.join("")}</div>` : "";
  };

  function renderClubs(list) {
    if (!list.length) {
      clubsList.innerHTML = `<p class="small">No hay clubes con esos filtros.</p>`;
      return;
    }

    clubsList.innerHTML = list.map(c => {
      const isJoined = joinedIds.has(c.id);
      const isPending = pendingIds.has(c.id);
      const isManaged = managedIds.has(c.id);
      const addressHtml = c.address ? `<div class="club-meta">Dirección: ${escapeHtml(c.address)}</div>` : "";
      const desc = c.description ? escapeHtml(c.description) : "";
      let btnHtml = `<a class="btn small outline" href="/clubs/${c.id}">Ver club</a>`;
      if (userRole === "usuario") {
        btnHtml = isJoined
          ? `<a class="btn small" href="/clubs/${c.id}">Abrir espacio del club</a>`
          : isPending
            ? `<span class="club-request-pending">Solicitud pendiente</span>`
            : `<form method="POST" action="/join_club/${c.id}"><input type="hidden" name="csrf_token" value="${escapeHtml(window.CSRF_TOKEN || "")}"><button class="btn small" type="submit">Solicitar unirse</button></form>`;
      } else if (userRole === "trabajador" && isManaged) {
        btnHtml = `<a class="btn small" href="/clubs/${c.id}">Gestionar club</a>`;
      }

      return `
        <div class="club-item">
          <div class="club-title">${escapeHtml(c.name)}</div>
          <div class="club-meta">${escapeHtml(c.category)} • ${escapeHtml(c.comuna)}</div>
          <div class="club-meta">Responsable: ${escapeHtml(c.worker_name || "Sin asignar")}</div>
          <div class="club-meta">${Number(c.member_count || 0)} participante(s)</div>
          ${c.schedule ? `<div class="club-meta">Horario: ${escapeHtml(c.schedule)}</div>` : ""}
          ${addressHtml}
          ${c.description ? `
            <div class="club-desc-wrap">
              <div class="club-desc">${desc}</div>
              <button type="button" class="toggle-desc">Ver más</button>
            </div>
          ` : ""}
          ${renderSocialLinks(c)}
          ${btnHtml}
        </div>
      `;
    }).join("");

    document.querySelectorAll(".toggle-desc").forEach(button => {
      button.addEventListener("click", () => {
        const wrap = button.closest(".club-desc-wrap");
        if (!wrap) return;
        wrap.classList.toggle("expanded");
        button.textContent = wrap.classList.contains("expanded") ? "Ver menos" : "Ver más";
      });
    });
  }

  function applyClubFilters() {
    const comunaValue = normalizeText(filterComuna.value);
    const tipoValue = normalizeText(filterTipo.value);
    const searchValue = normalizeText(searchClub.value);

    const filtered = clubs.filter(c => {
      const clubComuna = normalizeText(c.comuna);
      const clubTipo = normalizeText(c.category);
      const clubName = normalizeText(c.name);

      const comunaMatch = comunaValue === "all" || clubComuna === comunaValue;
      const tipoMatch = tipoValue === "all" || clubTipo === tipoValue;
      const searchMatch = searchValue === "" || clubName.includes(searchValue);

      return comunaMatch && tipoMatch && searchMatch;
    });

    renderClubs(filtered);
    refreshMap(filtered);
  }

  filterComuna.addEventListener("change", applyClubFilters);
  filterTipo.addEventListener("change", applyClubFilters);
  searchClub.addEventListener("input", applyClubFilters);

  const mapContainer = document.getElementById("mapClubs");
  const mapStatus = document.getElementById("mapStatus");
  let map = null;
  let markerLayer = null;

  function refreshMap(list) {
    if (!map) return;

    if (markerLayer) {
      map.removeLayer(markerLayer);
    }

    markerLayer = L.layerGroup().addTo(map);
    const bounds = [];

    list.forEach(c => {
      if (c.lat == null || c.lng == null) return;

      const lat = parseFloat(c.lat);
      const lng = parseFloat(c.lng);
      if (!Number.isFinite(lat) || !Number.isFinite(lng) ||
          lat < -90 || lat > 90 || lng < -180 || lng > 180) return;

      const isJoined = joinedIds.has(c.id);
      const isPending = pendingIds.has(c.id);
      const isManaged = managedIds.has(c.id);
      const btnHtml = userRole === "usuario"
        ? (isJoined
          ? `<a class="btn small" href="/clubs/${c.id}">Abrir espacio</a>`
          : isPending
            ? `<span class="club-request-pending">Pendiente</span>`
            : `<form method="POST" action="/join_club/${c.id}"><input type="hidden" name="csrf_token" value="${escapeHtml(window.CSRF_TOKEN || "")}"><button class="btn small" type="submit">Solicitar unirse</button></form>`)
        : userRole === "trabajador" && isManaged
          ? `<a class="btn small" href="/clubs/${c.id}">Gestionar club</a>`
          : `<a class="btn small outline" href="/clubs/${c.id}">Ver club</a>`;

      const popupHtml = `
        <div class="popup-club">
          <h3>${escapeHtml(c.name)}</h3>
          <p><strong>${escapeHtml(c.category)}</strong> • ${escapeHtml(c.comuna)}</p>
          <p>Responsable: ${escapeHtml(c.worker_name || "Sin asignar")}</p>
          <p>Participantes: ${Number(c.member_count || 0)}</p>
          ${c.schedule ? `<p>Horario: ${escapeHtml(c.schedule)}</p>` : ""}
          ${c.address ? `<p>Dirección: ${escapeHtml(c.address)}</p>` : ""}
          ${c.image_url ? `<img src="${escapeHtml(c.image_url)}" data-image-fallback="${escapeHtml(window.IMAGE_FALLBACK || "")}" alt="${escapeHtml(c.name)}">` : ""}
          ${c.description ? `<p>${escapeHtml(c.description)}</p>` : ""}
          ${renderSocialLinks(c)}
          ${btnHtml}
        </div>
      `;

      const marker = L.marker([lat, lng]).addTo(markerLayer);
      marker.bindPopup(popupHtml);
      bounds.push([lat, lng]);
    });

    if (!bounds.length) {
      map.setView([-33.45, -70.66], 11);
      if (mapStatus) {
        mapStatus.textContent = list.length
          ? "Los clubes de esta búsqueda todavía no tienen coordenadas disponibles."
          : "No hay clubes que coincidan con esta búsqueda.";
      }
      return;
    }

    if (mapStatus) {
      mapStatus.textContent = `${bounds.length} ${bounds.length === 1 ? "club con ubicación" : "clubes con ubicación"} en el mapa.`;
    }

    if (bounds.length === 1) {
      map.setView(bounds[0], 14);
      return;
    }

    map.fitBounds(bounds, { padding: [30, 30] });
  }

  if (mapContainer && typeof L !== "undefined") {
    map = L.map("mapClubs").setView([-33.45, -70.66], 11);
    const tileLayer = L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
      attribution: '&copy; OpenStreetMap'
    }).addTo(map);
    tileLayer.on("tileerror", () => {
      if (mapStatus) mapStatus.textContent = "No se pudo cargar el mapa. Puedes consultar la ubicación desde la ficha del club.";
    });
    refreshMap(clubs);
  } else if (mapStatus) {
    mapStatus.textContent = "El mapa no está disponible en este momento.";
  }

  applyClubFilters();
});
