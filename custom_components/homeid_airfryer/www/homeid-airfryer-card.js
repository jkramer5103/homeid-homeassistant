/* Philips HomeID Airfryer card: set a temperature and time (or tap one of
 * your saved presets) and start, then follow and control the running cook.
 * Served by the integration; presets are stored in Home Assistant. */

const DOMAIN = "homeid_airfryer";
const CARD_TYPE = "homeid-airfryer-card";


const STATE_LABELS = {
  standby: "Off",
  idle: "Ready",
  setting: "Setting up",
  cooking: "Cooking",
  pause: "Paused",
  finish: "Done",
  unknown: "Unknown",
  unavailable: "Unavailable",
};
const ACTIVE = new Set(["cooking", "pause"]);

const T_MIN = 40, T_MAX = 200, T_STEP = 5;
const M_MIN = 1, M_MAX = 60;
const NAME_MAX = 30;

function toSeconds(stateObj) {
  if (!stateObj) return null;
  const value = parseFloat(stateObj.state);
  if (!Number.isFinite(value)) return null;
  const unit = stateObj.attributes.unit_of_measurement;
  const factor = { s: 1, min: 60, h: 3600, d: 86400 }[unit] ?? 1;
  return Math.round(value * factor);
}

function clock(seconds) {
  seconds = Math.max(0, Math.round(seconds));
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = seconds % 60;
  const mm = h ? String(m).padStart(2, "0") : String(m);
  return `${h ? `${h}:` : ""}${mm}:${String(s).padStart(2, "0")}`;
}

function timeOfDay(hass, date) {
  return date.toLocaleTimeString(hass.locale?.language || undefined, { hour: "numeric", minute: "2-digit" });
}

function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

class HomeIDAirfryerCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._form = null; // { temperature, minutes } edited locally until Start
    this._presets = null; // saved presets, kept current by a subscription
    this._naming = null; // { name } while a preset name is being typed
    this._editing = false; // preset delete mode
    this._unsubscribe = null;
    this._busy = null; // label of the command in progress
    this._busySince = 0;
    this._error = null;
    this._signature = "";
    this._ticker = null;
  }

  static getStubConfig(hass) {
    const entry = Object.values(hass.entities || {}).find((e) => e.platform === DOMAIN && e.device_id);
    return entry ? { device_id: entry.device_id } : { device_id: "" };
  }

  setConfig(config) {
    if (!config || (!config.device_id && !config.entity)) {
      throw new Error("Set device_id (or entity) to one of your HomeID airfryers");
    }
    this._config = config;
    this._signature = "";
    if (this._hass) this._render();
  }

  set hass(hass) {
    this._hass = hass;
    this._subscribe();
    const signature = this._computeSignature();
    if (signature !== this._signature) {
      this._signature = signature;
      this._render();
    }
  }

  connectedCallback() {
    this._ticker = setInterval(() => this._tick(), 1000);
    this._subscribe();
  }

  disconnectedCallback() {
    clearInterval(this._ticker);
    this._ticker = null;
    const unsubscribe = this._unsubscribe;
    this._unsubscribe = null;
    if (unsubscribe) unsubscribe.then((fn) => fn()).catch(() => {});
  }

  _subscribe() {
    if (this._unsubscribe || !this._hass?.connection || !this.isConnected) return;
    this._unsubscribe = this._hass.connection.subscribeMessage((msg) => {
      this._presets = msg.presets || [];
      this._render();
    }, { type: `${DOMAIN}/presets/subscribe` });
    this._unsubscribe.catch(() => { this._unsubscribe = null; this._presets = []; this._render(); });
  }

  getCardSize() {
    return 5;
  }

  getGridOptions() {
    return { columns: 12, min_columns: 6, rows: "auto" };
  }

  // -- entity lookup ------------------------------------------------------

  get _deviceId() {
    if (this._config.device_id) return this._config.device_id;
    return this._hass.entities?.[this._config.entity]?.device_id;
  }

  _entities() {
    const deviceId = this._deviceId;
    const found = {};
    for (const entry of Object.values(this._hass.entities || {})) {
      if (entry.platform !== DOMAIN || entry.device_id !== deviceId || !entry.translation_key) continue;
      found[`${entry.entity_id.split(".")[0]}.${entry.translation_key}`] = entry.entity_id;
    }
    return found;
  }

  _state(key) {
    const id = this._ids?.[key];
    return id ? this._hass.states[id] : undefined;
  }

  _computeSignature() {
    if (!this._config) return "";
    this._ids = this._entities();
    const parts = Object.keys(this._ids).sort().map((key) => {
      const s = this._state(key);
      return s ? `${key}=${s.state}` : key;
    });
    return parts.join("|");
  }

  // -- actions ------------------------------------------------------------

  async _call(label, service, data = {}) {
    if (this._busy) return;
    this._busy = label;
    this._busySince = Date.now();
    this._error = null;
    this._render();
    try {
      // The card shows failures itself; no extra toast.
      await this._hass.callService(DOMAIN, service, { device_id: this._deviceId, ...data }, undefined, false);
      if (service === "start_cooking") this._form = null;
    } catch (err) {
      this._error = (err?.message || String(err)).replace(/^Airfryer command failed: /, "");
    } finally {
      this._busy = null;
      this._render();
    }
  }

  _initialForm() {
    const temperature = parseFloat(this._state("number.temperature")?.state);
    const minutes = parseFloat(this._state("number.cook_time")?.state);
    return {
      temperature: Number.isFinite(temperature) ? temperature : 180,
      minutes: Number.isFinite(minutes) ? minutes : 15,
    };
  }

  _usePreset(name) {
    const preset = this._presets?.find((p) => p.name === name);
    if (!preset) return;
    this._form = { temperature: preset.temperature, minutes: preset.minutes };
    this._error = null;
    this._render();
  }

  _matchingPreset() {
    const f = this._form;
    return this._presets?.find((p) => p.temperature === f.temperature && p.minutes === f.minutes);
  }

  async _presetCommand(message) {
    try {
      await this._hass.callWS({ type: `${DOMAIN}/presets/${message.action}`, ...message.data });
      return true;
    } catch (err) {
      this._error = err?.message || String(err);
      this._render();
      return false;
    }
  }

  async _savePreset() {
    const name = (this._naming?.name || "").trim();
    if (!name) return;
    const ok = await this._presetCommand({ action: "save",
      data: { name, temperature: this._form.temperature, minutes: this._form.minutes } });
    if (ok) { this._naming = null; this._error = null; this._render(); }
  }

  async _deletePreset(name) {
    await this._presetCommand({ action: "delete", data: { name } });
    if (this._presets?.length <= 1) this._editing = false;
  }

  _adjust(field, direction) {
    const f = this._form;
    if (field === "temperature") {
      f.temperature = Math.min(T_MAX, Math.max(T_MIN, f.temperature + direction * T_STEP));
    } else {
      f.minutes = Math.min(M_MAX, Math.max(M_MIN, f.minutes + direction));
    }
    this._render();
  }

  _start() {
    const f = this._form;
    this._call("Starting", "start_cooking", { temperature: f.temperature, duration: f.minutes * 60 });
  }

  // -- rendering ----------------------------------------------------------

  _tick() {
    const countdown = this.shadowRoot.getElementById("countdown");
    if (countdown && this._finish) {
      const left = (this._finish - Date.now()) / 1000;
      countdown.textContent = clock(left);
      const bar = this.shadowRoot.getElementById("progress");
      if (bar && this._total) bar.style.width = `${Math.min(100, Math.max(0, 100 * (1 - left / this._total)))}%`;
    }
    const busy = this.shadowRoot.getElementById("busy-elapsed");
    if (busy && this._busy) {
      const elapsed = Math.round((Date.now() - this._busySince) / 1000);
      busy.textContent = elapsed >= 3 ? ` ${elapsed}s` : "";
    }
  }

  _render() {
    if (!this._config || !this._hass) return;
    this._ids = this._ids || this._entities();
    const root = this.shadowRoot;
    const stateObj = this._state("sensor.state");
    if (!stateObj) {
      root.innerHTML = `${STYLE}<ha-card><div class="empty">No HomeID airfryer found for this card. Check <code>device_id</code>.</div></ha-card>`;
      return;
    }
    const state = stateObj.state;
    const active = ACTIVE.has(state);
    const name = this._config.name || this._hass.devices?.[this._deviceId]?.name_by_user
      || this._hass.devices?.[this._deviceId]?.name || "Airfryer";
    const drawerOpen = this._state("binary_sensor.drawer")?.state === "on";
    const problem = this._state("binary_sensor.problem")?.state === "on";
    const errorCode = this._state("sensor.error_code")?.state;

    if (!active && !this._form) this._form = this._initialForm();
    if (active) this._form = null;

    const banners = [];
    if (state === "unavailable") banners.push(["warn", "mdi:cloud-off-outline", "The airfryer is not reachable right now."]);
    if (problem) banners.push(["error", "mdi:alert-circle", `The airfryer reports error ${escapeHtml(errorCode)}.`]);
    if (drawerOpen) banners.push(["warn", "mdi:tray-arrow-up", active ? "The drawer is open." : "The drawer is open. Close it to start."]);
    if (this._error) banners.push(["error", "mdi:alert-circle-outline", escapeHtml(this._error)]);

    root.innerHTML = `${STYLE}
      <ha-card>
        <div class="header">
          <ha-icon icon="mdi:pot-steam-outline"></ha-icon>
          <span class="name">${escapeHtml(name)}</span>
          <span class="chip ${state}">${STATE_LABELS[state] || escapeHtml(state)}</span>
        </div>
        ${banners.map(([kind, icon, text]) => `<div class="banner ${kind}"><ha-icon icon="${icon}"></ha-icon><span>${text}</span></div>`).join("")}
        ${active ? this._activeView(state) : this._setupView(state)}
      </ha-card>`;
    this._bind();
    this._tick();
  }

  _activeView(state) {
    const remaining = toSeconds(this._state("sensor.remaining_time"));
    const total = toSeconds(this._state("sensor.cook_time"));
    const finishState = this._state("sensor.finish_time")?.state;
    const finish = finishState && !["unknown", "unavailable"].includes(finishState) ? new Date(finishState) : null;
    this._finish = state === "cooking" && finish ? finish.getTime() : null;
    this._total = total;
    const left = this._finish ? (this._finish - Date.now()) / 1000 : remaining;
    const temp = this._state("sensor.target_temperature");
    const details = [];
    if (temp && !["unknown", "unavailable"].includes(temp.state)) details.push(`${temp.state} ${temp.attributes.unit_of_measurement || "°C"}`);
    if (state === "cooking" && finish) details.push(`ready at ${timeOfDay(this._hass, finish)}`);
    const progress = total && left != null ? Math.min(100, Math.max(0, 100 * (1 - left / total))) : 0;
    const busy = this._busy;
    const button = (id, icon, label, cls = "") =>
      `<button id="${id}" class="action ${cls}" ${busy ? "disabled" : ""}>
         <ha-icon icon="${icon}"></ha-icon><span>${busy === label ? `${label}…<span id="busy-elapsed"></span>` : label}</span></button>`;
    return `
      <div class="timer ${state}">
        <div id="countdown" class="countdown">${left != null ? clock(left) : "--:--"}</div>
        <div class="details">${details.map(escapeHtml).join(" · ")}</div>
        <div class="bar"><div id="progress" style="width:${progress}%"></div></div>
      </div>
      <div class="actions controls">
        ${button("minus", "mdi:minus", "−1 min", "small")}
        ${button("plus", "mdi:plus", "+1 min", "small")}
        ${state === "pause" ? button("resume", "mdi:play", "Resume", "primary") : button("pause", "mdi:pause", "Pause")}
        ${button("stop", "mdi:stop", "Stop", "danger")}
      </div>`;
  }

  _setupView(state) {
    const f = this._form;
    const busy = this._busy;
    const ready = new Date(Date.now() + f.minutes * 60000);
    const finished = state === "finish" ? `<div class="note"><ha-icon icon="mdi:check-circle-outline"></ha-icon>Cooking finished.</div>` : "";
    return `
      ${finished}
      ${this._presetsView(busy)}
      <div class="settings">
        <div class="setting">
          <span class="label">Temperature</span>
          <div class="stepper">
            <button class="step" data-field="temperature" data-dir="-1" aria-label="Lower temperature" ${busy || f.temperature <= T_MIN ? "disabled" : ""}><ha-icon icon="mdi:minus"></ha-icon></button>
            <span class="value">${f.temperature}<small> °C</small></span>
            <button class="step" data-field="temperature" data-dir="1" aria-label="Raise temperature" ${busy || f.temperature >= T_MAX ? "disabled" : ""}><ha-icon icon="mdi:plus"></ha-icon></button>
          </div>
        </div>
        <div class="setting">
          <span class="label">Time</span>
          <div class="stepper">
            <button class="step" data-field="minutes" data-dir="-1" aria-label="Less time" ${busy || f.minutes <= M_MIN ? "disabled" : ""}><ha-icon icon="mdi:minus"></ha-icon></button>
            <span class="value">${f.minutes}<small> min</small></span>
            <button class="step" data-field="minutes" data-dir="1" aria-label="More time" ${busy || f.minutes >= M_MAX ? "disabled" : ""}><ha-icon icon="mdi:plus"></ha-icon></button>
          </div>
        </div>
      </div>
      <div class="actions">
        <button id="start" class="action primary wide" ${busy || state === "unavailable" ? "disabled" : ""}>
          <ha-icon icon="${busy ? "mdi:loading" : "mdi:play"}" class="${busy ? "spin" : ""}"></ha-icon>
          <span>${busy ? `${busy}…<span id="busy-elapsed"></span>` : `Start · ready at ${timeOfDay(this._hass, ready)}`}</span>
        </button>
        ${state !== "standby" && state !== "unavailable" ? `<button id="stop" class="action" ${busy ? "disabled" : ""} title="Switch off"><ha-icon icon="mdi:power"></ha-icon></button>` : ""}
      </div>`;
  }

  _presetsView(busy) {
    const presets = this._presets || [];
    const match = this._matchingPreset();
    const editing = this._editing && presets.length > 0;
    const chips = presets.map((p) => {
      const selected = !editing && match && match.name === p.name;
      const label = `<span class="preset-name">${escapeHtml(p.name)}</span><span class="preset-meta">${p.temperature}° · ${p.minutes} min</span>`;
      return editing
        ? `<button class="preset editing" data-delete="${escapeHtml(p.name)}" aria-label="Delete ${escapeHtml(p.name)}">
             ${label}<ha-icon icon="mdi:close-circle"></ha-icon></button>`
        : `<button class="preset ${selected ? "selected" : ""}" data-preset="${escapeHtml(p.name)}" ${busy ? "disabled" : ""}>${label}</button>`;
    }).join("");
    let saveRow;
    if (this._naming) {
      saveRow = `
        <form class="naming" id="naming">
          <input id="preset-name" type="text" maxlength="${NAME_MAX}" placeholder="Preset name, e.g. Fries"
                 value="${escapeHtml(this._naming.name)}" autocomplete="off" enterkeyhint="done">
          <button type="submit" class="action primary" id="save-preset" ${this._naming.name.trim() ? "" : "disabled"}>Save</button>
          <button type="button" class="action icon" id="cancel-naming" aria-label="Cancel"><ha-icon icon="mdi:close"></ha-icon></button>
        </form>`;
    } else {
      saveRow = "";
    }
    const tools = editing
      ? `<button class="link" id="done-editing">Done</button>`
      : `${match || this._naming ? "" : `<button class="link" id="new-preset" ${busy ? "disabled" : ""}><ha-icon icon="mdi:bookmark-plus-outline"></ha-icon>Save as preset</button>`}
         ${presets.length ? `<button class="link icon" id="edit-presets" aria-label="Edit presets"><ha-icon icon="mdi:pencil-outline"></ha-icon></button>` : ""}`;
    const empty = this._presets && !presets.length && !this._naming
      ? `<span class="hint">Save the settings you use most as presets.</span>` : "";
    return `
      <div class="presets-head">
        <span class="label">Presets</span>
        <span class="tools">${tools}</span>
      </div>
      ${presets.length ? `<div class="presets">${chips}</div>` : empty}
      ${saveRow}`;
  }

  _bind() {
    const root = this.shadowRoot;
    const on = (id, fn) => root.getElementById(id)?.addEventListener("click", fn);
    on("start", () => this._start());
    on("stop", () => this._call("Stopping", "stop"));
    on("pause", () => this._call("Pause", "pause"));
    on("resume", () => this._call("Resume", "resume"));
    on("plus", () => this._call("+1 min", "add_time", { duration: 60 }));
    on("minus", () => this._call("−1 min", "add_time", { duration: -60 }));
    root.querySelectorAll("[data-preset]").forEach((el) =>
      el.addEventListener("click", () => this._usePreset(el.dataset.preset)));
    root.querySelectorAll("[data-delete]").forEach((el) =>
      el.addEventListener("click", () => this._deletePreset(el.dataset.delete)));
    on("edit-presets", () => { this._editing = true; this._naming = null; this._render(); });
    on("done-editing", () => { this._editing = false; this._render(); });
    on("new-preset", () => { this._naming = { name: "" }; this._render(); });
    on("cancel-naming", () => { this._naming = null; this._render(); });
    const input = root.getElementById("preset-name");
    if (input) {
      input.addEventListener("input", () => {
        this._naming.name = input.value;
        root.getElementById("save-preset").disabled = !input.value.trim();
      });
      input.addEventListener("keydown", (ev) => {
        if (ev.key === "Escape") { this._naming = null; this._render(); }
      });
      // Re-rendering (state updates arrive while typing) must not steal focus.
      input.focus();
      input.setSelectionRange(input.value.length, input.value.length);
    }
    root.getElementById("naming")?.addEventListener("submit", (ev) => { ev.preventDefault(); this._savePreset(); });
    root.querySelectorAll(".step").forEach((el) => {
      const field = el.dataset.field;
      const dir = Number(el.dataset.dir);
      // Hold to repeat, so 60 minutes is not 60 taps.
      let timer = null;
      const stop = () => { clearTimeout(timer); timer = null; };
      el.addEventListener("pointerdown", (ev) => {
        ev.preventDefault();
        this._adjust(field, dir);
        const repeat = (delay) => {
          timer = setTimeout(() => {
            const target = this.shadowRoot.querySelector(`.step[data-field="${field}"][data-dir="${dir}"]`);
            if (!target || target.disabled) return stop();
            this._adjust(field, dir);
            repeat(Math.max(60, delay * 0.8));
          }, delay);
        };
        repeat(400);
        window.addEventListener("pointerup", stop, { once: true });
        window.addEventListener("pointercancel", stop, { once: true });
      });
      el.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); this._adjust(field, dir); }
      });
    });
  }
}

const STYLE = `<style>
  :host { --af-accent: var(--primary-color); --af-radius: 12px; }
  ha-card { padding: 16px; display: flex; flex-direction: column; gap: 14px; }
  .empty { color: var(--secondary-text-color); }
  .header { display: flex; align-items: center; gap: 10px; }
  .header ha-icon { color: var(--state-icon-color, var(--secondary-text-color)); }
  .name { font-size: 1.15em; font-weight: 500; flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .chip { font-size: 0.85em; padding: 3px 10px; border-radius: 999px; background: var(--secondary-background-color); color: var(--secondary-text-color); white-space: nowrap; }
  .chip.cooking { background: rgba(var(--rgb-orange, 255, 152, 0), 0.18); color: var(--orange-color, #e65100); }
  .chip.pause { background: rgba(var(--rgb-amber, 255, 193, 7), 0.2); color: var(--amber-color, #b26a00); }
  .chip.finish { background: rgba(var(--rgb-green, 76, 175, 80), 0.18); color: var(--green-color, #2e7d32); }
  .chip.idle, .chip.setting { background: rgba(var(--rgb-primary-color, 3, 169, 244), 0.15); color: var(--primary-color); }
  .banner { display: flex; gap: 8px; align-items: center; padding: 8px 12px; border-radius: 8px; font-size: 0.92em; }
  .banner.warn { background: rgba(var(--rgb-warning-color, 255, 166, 0), 0.15); color: var(--warning-color, #a86400); }
  .banner.error { background: rgba(var(--rgb-error-color, 219, 68, 55), 0.12); color: var(--error-color, #db4437); }
  .note { display: flex; gap: 8px; align-items: center; color: var(--green-color, #2e7d32); }
  .timer { text-align: center; padding: 4px 0; }
  .countdown { font-size: 3.2em; font-weight: 300; font-variant-numeric: tabular-nums; line-height: 1.1; }
  .timer.pause .countdown { opacity: 0.55; animation: blink 1.6s ease-in-out infinite; }
  @keyframes blink { 50% { opacity: 0.25; } }
  .details { color: var(--secondary-text-color); margin: 4px 0 12px; }
  .bar { height: 6px; border-radius: 3px; background: var(--secondary-background-color); overflow: hidden; }
  .bar > div { height: 100%; background: var(--orange-color, #ff9800); transition: width 1s linear; }
  .presets-head { display: flex; align-items: center; justify-content: space-between; min-height: 28px; margin-bottom: -6px; }
  .tools { display: flex; align-items: center; gap: 4px; }
  .link { display: inline-flex; align-items: center; gap: 4px; border: none; background: none; color: var(--af-accent);
    font: inherit; font-size: 0.85em; cursor: pointer; padding: 4px 6px; border-radius: 8px; --mdc-icon-size: 18px; }
  .hint { color: var(--secondary-text-color); font-size: 0.9em; }
  .presets { display: flex; flex-wrap: wrap; gap: 8px; }
  .preset { display: inline-flex; flex-direction: column; align-items: flex-start; gap: 1px; padding: 8px 12px; border-radius: var(--af-radius);
    border: 1px solid var(--divider-color); background: none; color: var(--primary-text-color); font: inherit; cursor: pointer; text-align: left; max-width: 100%; }
  .preset.selected { border-color: var(--af-accent); background: rgba(var(--rgb-primary-color, 3, 169, 244), 0.12); }
  .preset.selected .preset-name { color: var(--af-accent); }
  .preset.editing { flex-direction: row; align-items: center; gap: 8px; border-style: dashed; }
  .preset.editing ha-icon { color: var(--error-color, #db4437); --mdc-icon-size: 20px; }
  .preset.editing .preset-meta { display: none; }
  .preset-name { font-weight: 500; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 100%; }
  .preset-meta { font-size: 0.8em; color: var(--secondary-text-color); font-variant-numeric: tabular-nums; }
  .naming { display: flex; gap: 8px; }
  .naming input { flex: 1; min-width: 0; min-height: 44px; box-sizing: border-box; padding: 0 12px; border-radius: var(--af-radius);
    border: 1px solid var(--divider-color); background: var(--card-background-color); color: var(--primary-text-color); font: inherit; }
  .naming input:focus { outline: 2px solid var(--af-accent); outline-offset: -1px; }
  .naming .action { flex: 0 0 auto; }
  .action.icon { padding: 0 10px; }
  .settings { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
  .setting { display: flex; flex-direction: column; gap: 6px; }
  .label { font-size: 0.85em; color: var(--secondary-text-color); }
  .stepper { display: flex; align-items: center; justify-content: space-between; border-radius: var(--af-radius);
    background: var(--secondary-background-color); padding: 4px; }
  .value { font-size: 1.5em; font-variant-numeric: tabular-nums; }
  .value small { font-size: 0.6em; color: var(--secondary-text-color); }
  .step { width: 40px; height: 40px; border-radius: 10px; border: none; background: var(--card-background-color);
    color: var(--primary-text-color); cursor: pointer; display: flex; align-items: center; justify-content: center; touch-action: manipulation; user-select: none; }
  .actions { display: flex; gap: 8px; }
  .action { flex: 1; display: flex; align-items: center; justify-content: center; gap: 6px; min-height: 44px; padding: 0 12px;
    border-radius: var(--af-radius); border: 1px solid var(--divider-color); background: none; color: var(--primary-text-color); font: inherit; cursor: pointer; }
  .action { min-width: 0; white-space: nowrap; }
  .action.small { flex: 0.8; }
  .controls { display: grid; grid-template-columns: 1fr 1fr 1.3fr 1.3fr; }
  @media (max-width: 480px) { .controls { grid-template-columns: 1fr 1fr; } }
  .action.wide { flex: 4; }
  .action.primary { background: var(--af-accent); border-color: var(--af-accent); color: var(--text-primary-color, #fff); font-weight: 500; }
  .action.danger { color: var(--error-color, #db4437); }
  button:disabled { opacity: 0.45; cursor: default; }
  button:focus-visible { outline: 2px solid var(--af-accent); outline-offset: 2px; }
  .spin { animation: spin 1s linear infinite; }
  @keyframes spin { to { transform: rotate(360deg); } }
  @media (max-width: 420px) { .settings { grid-template-columns: 1fr; } }
</style>`;

// Home Assistant installs a scoped custom-element registry polyfill that
// replaces window.customElements. This module can run before that happens, in
// which case a definition made now is invisible to the dashboard ("Custom
// element doesn't exist"). Define now, and again on whichever registry is
// current until the dashboard can see the card.
function register() {
  if (customElements.get(CARD_TYPE)) return true;
  try {
    customElements.define(CARD_TYPE, class extends HomeIDAirfryerCard {});
  } catch (err) {
    return false;
  }
  return Boolean(customElements.get(CARD_TYPE));
}

register();
let registryChecks = 0;
const registryTimer = setInterval(() => {
  if ((register() && registryChecks > 50) || ++registryChecks > 600) clearInterval(registryTimer);
}, 100);

window.customCards = window.customCards || [];
if (!window.customCards.some((card) => card.type === CARD_TYPE)) {
  window.customCards.push({
    type: CARD_TYPE,
    name: "HomeID Airfryer",
    description: "Set temperature and time or tap a saved preset, start, and follow the running cook.",
    preview: true,
  });
}
