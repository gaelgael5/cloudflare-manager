const $ = (id) => document.getElementById(id);
let configured = false;

async function api(path, body, method = "POST") {
  const options = { headers: { "X-Requested-With": "cloudflare-manager" } };
  if (body || method !== "POST") options.method = method;
  if (body) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch("/ui/api/" + path, options);
  } catch {
    throw new Error("Connexion perdue. Si tu passes par le tunnel, il est peut-être en train de redémarrer : actualise dans quelques secondes pour voir le résultat.");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    if (response.status === 401 && path !== "login") showAuth();
    const detail = Array.isArray(data.detail)
      ? "Valeur refusée : " + data.detail.map((d) => d.loc.at(-1)).join(", ")
      : data.detail;
    throw new Error(detail || `Erreur ${response.status}`);
  }
  return data;
}

function say(element, text, ok = false) {
  element.textContent = text;
  element.classList.toggle("ok", ok);
  element.hidden = !text;
}

function showAuth() {
  clearTimeout(serviceTimer);
  showNewKey("");
  closeTotpSetup();
  say($("key-form").querySelector(".message"), "");
  $("app").hidden = $("logout").hidden = $("service").hidden = true;
  $("auth").hidden = false;
  $("auth-title").textContent = configured ? "Connexion" : "Première connexion";
  $("auth-help").textContent = configured ? ""
    : "Choisis l'identifiant et le mot de passe (10 caractères minimum) de cette page.";
  $("auth-submit").textContent = configured ? "Se connecter" : "Créer le compte";
  $("confirm-row").hidden = configured;
  const form = $("auth-form");
  form.confirm.required = !configured;
  form.password.minLength = configured ? 0 : 10;
  form.password.autocomplete = configured ? "current-password" : "new-password";
}

function addDeleteButton(row, name, question, message, remove) {
  const button = document.createElement("button");
  button.className = "danger";
  button.textContent = "Supprimer";
  button.setAttribute("aria-label", `Supprimer ${name}`);
  button.addEventListener("click", async () => {
    if (!confirm(question)) return;
    button.disabled = true;
    say(message, "");
    try {
      await remove();
      say(message, `Supprimé : ${name}`, true);
      await loadConfig();
    } catch (error) {
      say(message, error.message);
      if (!$("app").hidden) loadService();  // le tunnel a pu tomber
      button.disabled = false;
    }
  });
  row.insertCell().append(button);
}

function renderRules(rules) {
  $("rules").replaceChildren(...rules.map((rule, i) => {
    const row = document.createElement("tr");
    const options = rule.originRequest
      ? Object.entries(rule.originRequest).map(([k, v]) => `${k}: ${typeof v === "object" ? JSON.stringify(v) : v}`).join(", ") : "—";
    for (const value of [i + 1, rule.hostname || "(tout le reste)", rule.service, rule.path || "—", options]) {
      row.insertCell().textContent = value;
    }
    row.dataset.search = [...row.cells].slice(1).map((cell) => cell.textContent).join(" ").toLowerCase();
    if (rule.hostname) {
      const name = rule.hostname + (rule.path ? ` (${rule.path})` : "");
      addDeleteButton(row, name,
        `Supprimer la règle ${name} ?\n\nCette adresse ne mènera plus à ${rule.service}, et le tunnel va redémarrer.`,
        $("app-message"),
        () => api(`rules/${encodeURIComponent(rule.hostname)}?path=${encodeURIComponent(rule.path || "")}`, null, "DELETE"));
    } else {
      row.insertCell();
    }
    return row;
  }));
  filterRules();
}

function filterRules() {
  const words = $("filter").value.toLowerCase().split(/\s+/).filter(Boolean);
  const rows = [...$("rules").rows];
  for (const row of rows) row.hidden = !words.every((word) => row.dataset.search.includes(word));
  const shown = rows.filter((row) => !row.hidden).length;
  $("filter-count").textContent = !words.length ? `${rows.length} règles`
    : shown ? `${shown} sur ${rows.length}` : "Aucune règle trouvée";
}

const tabs = [...document.querySelectorAll("[role=tab]")];

function showTab(name) {
  const selected = $("tab-" + name) || tabs[0];
  for (const tab of tabs) {
    tab.setAttribute("aria-selected", tab === selected);
    tab.tabIndex = tab === selected ? 0 : -1;
    $(tab.getAttribute("aria-controls")).hidden = tab !== selected;
  }
}

function openTab(tab) {
  const name = tab.id.replace("tab-", "");
  history.replaceState(null, "", "#" + name);  // garde l'onglet au rechargement
  say($("app-message"), "");
  showTab(name);
}

const RIGHTS = { read: "Lire", add: "Ajouter", update: "Modifier", delete: "Supprimer" };

function renderKeys(keys) {
  $("keys").replaceChildren(...keys.map((key) => {
    const row = document.createElement("tr");
    const expires = key.expires_at ? new Date(key.expires_at).toLocaleDateString("fr-FR") : "Jamais";
    const state = key.expired ? "Expirée" : key.active ? "Active" : "Désactivée";
    const rights = key.rights.length === Object.keys(RIGHTS).length ? "Tous"
      : key.rights.map((right) => RIGHTS[right]).join(", ");
    for (const value of [key.label, rights, expires, state]) row.insertCell().textContent = value;
    addDeleteButton(row, key.label,
      `Supprimer la clé ${key.label} ?\n\nLes outils qui l'utilisent n'auront plus accès à l'API.`,
      $("keys-message"),
      () => api(`keys/${encodeURIComponent(key.label)}`, null, "DELETE"));
    return row;
  }));
}

function showNewKey(value) {
  $("new-key").value = value;
  $("new-key-row").hidden = !value;
  if (value) $("new-key").select();
}

function renderGit(git) {
  const status = $("git-status");
  if (!git.repo) say(status, "Aucun dépôt : la config n'est copiée nulle part.");
  else if (git.pending) say(status, "Envoi en cours…", true);
  else if (git.error) say(status, git.error);
  else if (git.last) say(status, `Dernier changement envoyé le ${new Date(git.last.date).toLocaleString("fr-FR")} : ${git.last.message}`, true);
  else say(status, "Dépôt enregistré, rien n'a encore été envoyé.");
  $("git-alert").hidden = !git.repo || git.pending || !git.error;
  $("git-setup").hidden = !git.repo;
  $("git-key").value = git.public_key || "";
  if (git.keys_url) $("git-keys-url").href = git.keys_url;
  else $("git-keys-url").removeAttribute("href");
  if (git.repo && !$("git-form").repo.value) $("git-form").repo.value = git.repo;
}

function renderTotp({ configured }) {
  say($("totp-status"), configured ? "TOTP actif." : "TOTP non initialisé : les agents ne peuvent pas se connecter avec un code.", configured);
  $("totp-start").textContent = configured ? "Réinitialiser le TOTP" : "Initialiser le TOTP";
  $("totp-start").dataset.configured = configured ? "yes" : "";
  closeTotpSetup();
}

function closeTotpSetup() {
  $("totp-form").hidden = true;
  $("totp-start").hidden = false;
  $("totp-form").reset();
  $("totp-qr").removeAttribute("src");
  $("totp-secret").value = "";
}

const SERVICE_STATES = {
  active: ["Tunnel démarré", "ok"],
  activating: ["Tunnel en cours de démarrage", "wait"],
  reloading: ["Tunnel en cours de démarrage", "wait"],
  deactivating: ["Tunnel en cours d'arrêt", "wait"],
  inactive: ["Tunnel arrêté", "bad"],
  failed: ["Tunnel en panne", "bad"],
};

let serviceTimer;

// Se relance toute seule tant que la page est affichée et connectée.
async function loadService() {
  clearTimeout(serviceTimer);
  const badge = $("service");
  let state;
  try { ({ state } = await api("service", null, "GET")); } catch { /* état inconnu */ }
  const [text, style] = SERVICE_STATES[state] || ["État du tunnel inconnu", "wait"];
  if (badge.textContent !== text) badge.textContent = text;
  badge.className = style;
  badge.hidden = $("app").hidden;
  clearTimeout(serviceTimer);
  if (!badge.hidden && !document.hidden) serviceTimer = setTimeout(loadService, 10000);
}

let gitTimer;
async function watchGit() {
  clearTimeout(gitTimer);
  const git = await api("git", null, "GET");
  renderGit(git);
  if (git.pending) gitTimer = setTimeout(() => watchGit().catch(() => {}), 1500);
}

async function loadConfig() {
  const [{ raw, rules }, keys] = await Promise.all([api("config"), api("keys")]);
  renderKeys(keys);
  await watchGit();
  if ($("totp-form").hidden) renderTotp(await api("totp", null, "GET"));
  renderRules(rules);
  $("raw-view").textContent = raw;
  $("auth").hidden = true;
  $("app").hidden = $("logout").hidden = false;
  await loadService();
}

function showView(raw) {
  $("raw-view").hidden = !raw;
  $("rules-view").hidden = raw;
  $("show-raw").setAttribute("aria-pressed", raw);
  $("show-rules").setAttribute("aria-pressed", !raw);
}

function onSubmit(form, action) {
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const message = form.querySelector(".message");
    const button = form.querySelector("button:not([type=button])");
    say(message, "");
    button.disabled = true;
    try {
      await action(form, message);
    } catch (error) {
      say(message, error.message);
      if (!$("app").hidden) loadService();  // le tunnel a pu tomber
    } finally {
      button.disabled = false;
    }
  });
}

onSubmit($("auth-form"), async (form) => {
  if (!configured && form.password.value !== form.confirm.value) {
    throw new Error("Les deux mots de passe sont différents.");
  }
  say($("check-result"), "");
  await api(configured ? "login" : "setup",
    { username: form.username.value, password: form.password.value });
  configured = true;
  form.reset();
  say($("app-message"), "");
  await loadConfig();
});

onSubmit($("rule-form"), async (form, message) => {
  const rule = await api("rules", {
    hostname: form.hostname.value,
    service: form.service.value,
    path: form.path.value,
    no_tls_verify: form.no_tls_verify.checked,
    force: form.force.checked,
  });
  form.reset();
  $("filter").value = "";
  say($("check-result"), "");
  say(message, `Règle ajoutée : ${rule.hostname}`, true);
  await loadConfig();
});

onSubmit($("key-form"), async (form, message) => {
  showNewKey("");
  const rights = [...form.querySelectorAll("[name=rights]:checked")].map((box) => box.value);
  if (!rights.length) throw new Error("Choisis au moins un droit.");
  const created = await api("keys", { label: form.label.value, duration: form.duration.value, rights });
  form.reset();
  showNewKey(created.key);
  say(message, `Clé créée : ${created.label}`, true);
  renderKeys(await api("keys"));
});

$("totp-start").addEventListener("click", async () => {
  if ($("totp-start").dataset.configured
      && !confirm("Réinitialiser le TOTP ?\n\nUne fois le nouveau code confirmé, l'ancienne entrée de ton application ne marchera plus.")) return;
  try {
    const { secret, qr } = await api("totp/setup", {});
    $("totp-qr").src = qr;
    $("totp-secret").value = secret;
    $("totp-start").hidden = true;
    $("totp-form").hidden = false;
    $("totp-form").code.focus();
  } catch (error) { say($("totp-status"), error.message); }
});

onSubmit($("totp-form"), async (form) => {
  renderTotp(await api("totp/confirm", { code: form.code.value }));
});

onSubmit($("git-form"), async (form, message) => {
  renderGit(await api("git", { repo: form.repo.value }));
  say(message, "Dépôt enregistré.", true);
});

$("git-push").addEventListener("click", async () => {
  try {
    await api("git/push", {});
    await watchGit();
  } catch (error) { say($("git-status"), error.message); }
});

for (const id of ["new-key", "git-key", "totp-secret"]) {
  $(id).addEventListener("focus", (event) => event.target.select());
}
async function copyField(input) {
  input.focus();
  input.select();
  // navigator.clipboard n'existe qu'en https ou sur localhost
  if (navigator.clipboard) await navigator.clipboard.writeText(input.value);
  else if (!document.execCommand("copy")) throw new Error("copy refused");
}

for (const button of document.querySelectorAll("[data-copy]")) {
  let timer;
  button.addEventListener("click", async () => {
    clearTimeout(timer);
    button.classList.remove("copied");
    let copied = true;
    try { await copyField($(button.dataset.copy)); } catch { copied = false; }
    void button.offsetWidth;  // relance l'animation à chaque clic
    button.classList.toggle("copied", copied);
    button.textContent = copied ? "✓ Copié" : "Fais Ctrl+C";
    timer = setTimeout(() => {
      button.classList.remove("copied");
      button.textContent = "Copier";
    }, 2000);
  });
}

for (const tab of tabs) {
  tab.addEventListener("click", () => openTab(tab));
  tab.addEventListener("keydown", (event) => {
    const move = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
    if (!move) return;
    const next = tabs[(tabs.indexOf(tab) + move + tabs.length) % tabs.length];
    openTab(next);
    next.focus();
  });
}
window.addEventListener("hashchange", () => showTab(location.hash.slice(1)));
showTab(location.hash.slice(1));

document.addEventListener("visibilitychange", () => {
  if (document.hidden) clearTimeout(serviceTimer);
  else if (!$("app").hidden) loadService();
});

$("filter").addEventListener("input", filterRules);
$("show-rules").addEventListener("click", () => showView(false));
$("show-raw").addEventListener("click", () => showView(true));
$("refresh").addEventListener("click", async () => {
  say($("app-message"), "");
  try { await loadConfig(); } catch (error) { say($("app-message"), error.message); }
});
$("check").addEventListener("click", async () => {
  const button = $("check");
  button.disabled = true;
  say($("check-result"), "");
  try {
    const { valid, output } = await api("check", {});
    say($("check-result"), (valid ? "Config valide" : "Config invalide") + "\n" + output, valid);
  } catch (error) {
    say($("check-result"), error.message);
  } finally {
    button.disabled = false;
  }
});
$("logout").addEventListener("click", async () => {
  try { await api("logout", {}); showAuth(); } catch (error) { say($("app-message"), error.message); }
});

(async () => {
  try {
    const state = await api("state");
    configured = state.configured;
    if (state.authenticated) await loadConfig(); else showAuth();
  } catch (error) {
    $("app").hidden = false;
    say($("app-message"), error.message);
  }
})();
