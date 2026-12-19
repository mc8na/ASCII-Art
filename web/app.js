"use strict";

const $ = (id) => document.getElementById(id);
let token = location.hash.slice(1);
if (token) {
  sessionStorage.setItem("ascii-session-token", token);
  history.replaceState(null, "", "/");
} else {
  token = sessionStorage.getItem("ascii-session-token") || "";
}
const images = [];
const thumbnails = new Map();
let fonts = [];
let selected = null;
const selectedVariants = new Map();
const selectedTargets = new Set();
let dirty = false;
let saving = false;
let activeSettingsTab = "appearance";
const informationalNotifications = [];
const maxInformationalNotifications = 3;
let overflowCount = 0;
let overflowMessage = "";

function currentImage() {
  return images.find((item) => item.id === selected) || null;
}

function currentVariant() {
  const image = currentImage();
  if (!image) return null;
  const id = selectedVariants.get(image.id) || image.selected_variant || image.variant?.id;
  return image.variants?.find((variant) => variant.id === id) || image.variant;
}

function notificationText(entry) {
  return entry.repeatCount > 1 ? `${entry.baseText} (${entry.repeatCount} times)` : entry.baseText;
}

function accrueNotificationTime(entry, now = performance.now()) {
  if (entry.visibleSince === null) return;
  entry.visibleTime += now - entry.visibleSince;
  entry.visibleSince = now;
}

function startNotificationTimers(entry) {
  if (entry.paused.size || !entry.node) return;
  const now = performance.now();
  entry.visibleSince = now;
  entry.timerStarted = now;
  if (entry.remaining !== null) {
    entry.dismissTimer = setTimeout(() => removeNotification(entry), entry.remaining);
  }
  const untilEvictable = 1000 - entry.visibleTime;
  if (untilEvictable > 0) {
    entry.eligibleTimer = setTimeout(() => {
      accrueNotificationTime(entry);
      entry.visibleSince = performance.now();
      entry.eligibleTimer = null;
      flushNotificationOverflow();
    }, untilEvictable);
  }
}

function pauseNotification(entry, reason) {
  if (entry.paused.has(reason)) return;
  if (!entry.paused.size) {
    const now = performance.now();
    accrueNotificationTime(entry, now);
    if (entry.remaining !== null && entry.timerStarted !== null) {
      entry.remaining = Math.max(0, entry.remaining - (now - entry.timerStarted));
    }
    if (entry.dismissTimer) clearTimeout(entry.dismissTimer);
    if (entry.eligibleTimer) clearTimeout(entry.eligibleTimer);
    entry.dismissTimer = null;
    entry.eligibleTimer = null;
    entry.visibleSince = null;
    entry.timerStarted = null;
  }
  entry.paused.add(reason);
}

function resumeNotification(entry, reason) {
  if (!entry.paused.has(reason)) return;
  entry.paused.delete(reason);
  if (!entry.paused.size) {
    startNotificationTimers(entry);
    flushNotificationOverflow();
  }
}

function removeNotification(entry, promote = true) {
  if (!entry.node) return;
  if (entry.dismissTimer) clearTimeout(entry.dismissTimer);
  if (entry.eligibleTimer) clearTimeout(entry.eligibleTimer);
  entry.node.removeEventListener("pointerenter", entry.onPointerEnter);
  entry.node.removeEventListener("pointerleave", entry.onPointerLeave);
  entry.node.removeEventListener("focusin", entry.onFocusIn);
  entry.node.removeEventListener("focusout", entry.onFocusOut);
  entry.node.remove();
  informationalNotifications.splice(informationalNotifications.indexOf(entry), 1);
  entry.node = null;
  if (promote) flushNotificationOverflow();
}

function eligibleNotification() {
  return informationalNotifications.find((entry) =>
    !entry.paused.size && entry.evictable && entry.visibleTime >= 1000);
}

function overflowSummary() {
  if (overflowMessage) {
    return overflowCount > 1 ? `${overflowMessage} (${overflowCount - 1} other update${overflowCount === 2 ? "" : "s"} summarized).` : overflowMessage;
  }
  return `${overflowCount} additional update${overflowCount === 1 ? "" : "s"}.`;
}

function appendInformationalNotification(text, options = {}) {
  const entry = {
    baseText: text, repeatCount: 1, node: document.createElement("p"),
    paused: new Set(), visibleTime: 0, visibleSince: null, timerStarted: null,
    remaining: options.timeout === undefined ? 5000 : options.timeout,
    evictable: options.evictable !== false, dismissTimer: null, eligibleTimer: null,
  };
  entry.node.className = "message info";
  entry.node.tabIndex = 0;
  entry.node.textContent = text;
  entry.onPointerEnter = () => pauseNotification(entry, "pointer");
  entry.onPointerLeave = () => resumeNotification(entry, "pointer");
  entry.onFocusIn = () => pauseNotification(entry, "focus");
  entry.onFocusOut = (event) => {
    if (!entry.node.contains(event.relatedTarget)) resumeNotification(entry, "focus");
  };
  entry.node.addEventListener("pointerenter", entry.onPointerEnter);
  entry.node.addEventListener("pointerleave", entry.onPointerLeave);
  entry.node.addEventListener("focusin", entry.onFocusIn);
  entry.node.addEventListener("focusout", entry.onFocusOut);
  informationalNotifications.push(entry);
  $("messages").append(entry.node);
  startNotificationTimers(entry);
  return entry;
}

function flushNotificationOverflow() {
  if (!overflowCount) return;
  let replace = null;
  if (informationalNotifications.length >= maxInformationalNotifications) {
    replace = eligibleNotification();
    if (!replace) return;
  }
  const text = overflowSummary();
  overflowCount = 0;
  overflowMessage = "";
  if (replace) removeNotification(replace, false);
  appendInformationalNotification(text);
}

function updateNotification(entry, text, options = {}) {
  if (!entry) return null;
  if (!entry.node) {
    if (options.timeout !== null && options.pendingText) {
      overflowMessage = options.pendingText;
      if (!overflowCount) overflowCount = 1;
      flushNotificationOverflow();
    }
    return entry;
  }
  entry.baseText = text;
  entry.repeatCount = 1;
  entry.node.textContent = text;
  if (options.evictable !== undefined) entry.evictable = options.evictable;
  if (options.timeout !== undefined) {
    if (entry.dismissTimer) clearTimeout(entry.dismissTimer);
    if (entry.eligibleTimer) clearTimeout(entry.eligibleTimer);
    entry.dismissTimer = null;
    entry.eligibleTimer = null;
    entry.visibleTime = 0;
    entry.remaining = options.timeout;
    if (!entry.paused.size) {
      entry.visibleSince = null;
      startNotificationTimers(entry);
    }
  }
  return entry;
}

function message(text, info = false, options = {}) {
  if (info) {
    if (options.coalesce !== false) {
      const repeated = informationalNotifications.find((entry) => entry.baseText === text);
      if (repeated) {
        const repeatCount = repeated.repeatCount + 1;
        if (repeated.remaining !== null) {
          updateNotification(repeated, text, { timeout: options.timeout ?? 5000 });
        }
        repeated.repeatCount = repeatCount;
        repeated.node.textContent = notificationText(repeated);
        return repeated;
      }
    }
    if (informationalNotifications.length >= maxInformationalNotifications) {
      const eligible = eligibleNotification();
      if (!eligible) {
        if (options.trackOverflow !== false) {
          overflowCount++;
          if (options.pendingText) overflowMessage = options.pendingText;
        }
        return null;
      }
      if (overflowCount) {
        overflowCount++;
        if (options.pendingText) overflowMessage = options.pendingText;
        removeNotification(eligible, false);
        flushNotificationOverflow();
        return null;
      }
      removeNotification(eligible, false);
    }
    return appendInformationalNotification(text, options);
  }
  const entry = document.createElement("p");
  entry.className = "message";
  entry.textContent = text;
  $("messages").append(entry);
  return entry;
}

async function request(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: { "X-Session-Token": token, ...options.headers },
  });
  if (!response.ok) {
    const data = await response.json();
    throw new Error(data.error || `Request failed (${response.status}).`);
  }
  return response;
}

async function loadThumbnail(image) {
  if (image.media_type === "image/x-portable-pixmap") return;
  const response = await request(`/api/images/${image.id}/source`);
  thumbnails.set(image.id, URL.createObjectURL(await response.blob()));
}

function renderImages() {
  $("image-count").textContent = images.length;
  $("empty-list").hidden = images.length !== 0;
  $("selection-tools").hidden = images.length === 0;
  const selectedCount = selectedTargets.size;
  $("selection-count").textContent = `${selectedCount} image${selectedCount === 1 ? "" : "s"} selected`;
  $("apply-selected").disabled = saving || selectedCount === 0;
  $("clear-selection").disabled = saving || selectedCount === 0;
  const list = $("image-list");
  const focusedControl = list.contains(document.activeElement) ? {
    imageId: document.activeElement.closest("[data-image-id]")?.dataset.imageId,
    selector: document.activeElement.matches(".image-select") ? ".image-select" : ".image-target-select",
  } : null;
  list.replaceChildren();
  for (const image of images) {
    const row = document.createElement("div");
    row.className = `image-item${image.id === selected ? " selected" : ""}${selectedTargets.has(image.id) ? " target-selected" : ""}`;
    row.dataset.imageId = image.id;
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.className = "image-target-select";
    checkbox.checked = selectedTargets.has(image.id);
    checkbox.disabled = saving;
    checkbox.setAttribute("aria-label", `Select ${image.name} to receive the current settings`);
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) selectedTargets.add(image.id);
      else selectedTargets.delete(image.id);
      renderImages();
    });
    const button = document.createElement("button");
    button.type = "button";
    button.className = "image-select";
    button.dataset.imageId = image.id;
    button.disabled = saving;
    button.setAttribute("aria-current", String(image.id === selected));
    const source = thumbnails.get(image.id);
    const thumb = document.createElement(source ? "img" : "span");
    thumb.className = source ? "thumb" : "thumb thumb-placeholder";
    if (source) {
      thumb.src = source;
      thumb.alt = "";
      thumb.classList.toggle("unoriented", !image.variant.auto_orient);
    } else {
      thumb.textContent = image.media_type === "image/x-portable-pixmap" ? "PPM" : "No preview";
      thumb.setAttribute("aria-hidden", "true");
    }
    const text = document.createElement("span");
    text.className = "item-text";
    const name = document.createElement("strong");
    name.textContent = image.name;
    const detail = document.createElement("small");
    detail.textContent = `${image.variants?.length || 1} variant${(image.variants?.length || 1) === 1 ? "" : "s"} · Not generated`;
    text.append(name, detail);
    button.append(thumb, text);
    button.addEventListener("click", () => {
      if (saving) return;
      if (selected === image.id) return;
      if (dirty && !confirm("Discard unsaved settings for this variant?")) return;
      dirty = false;
      selected = image.id;
      render();
    });
    row.append(checkbox, button);
    list.append(row);
  }
  if (focusedControl?.imageId) {
    Array.from(list.querySelectorAll("[data-image-id]")).find((row) => row.dataset.imageId === focusedControl.imageId)?.querySelector(focusedControl.selector)?.focus();
  }
}

function render() {
  renderImages();
  const image = images.find((item) => item.id === selected);
  $("settings").hidden = !image;
  $("empty-settings").hidden = !!image;
  if (!image) return;
  const variant = currentVariant();
  if (!variant) return;
  selectedVariants.set(image.id, variant.id);
  image.selected_variant = variant.id;
  image.variant = variant;
  $("selected-name").textContent = image.name;
  $("dimensions").textContent = `Effective image: ${image.effective_dimensions[0]} × ${image.effective_dimensions[1]} pixels`;
  const select = $("variant-select");
  select.replaceChildren();
  for (const item of image.variants || [variant]) {
    const option = document.createElement("option");
    option.value = item.id;
    option.textContent = `${item.name} · ${item.filename}`;
    select.append(option);
  }
  select.value = variant.id;
  loadSettings(variant.settings);
  renderVariantFiles();
  const src = thumbnails.get(image.id);
  $("preview").hidden = !src;
  $("preview-fallback").hidden = !!src;
  $("preview-fallback").textContent = image.media_type === "image/x-portable-pixmap" ?
    "Preview unavailable for P6 PPM" : "Preview unavailable";
  if (src) {
    $("preview").src = src;
    $("preview").alt = `Preview of ${image.name}`;
    $("preview").classList.toggle("unoriented", !image.variant.auto_orient);
  } else {
    $("preview").removeAttribute("src");
    $("preview").alt = "";
  }
}

async function addFiles(files) {
  if (!files.length) return;
  const total = files.length;
  const batchNotification = message(`Adding images: 0 of ${total} processed.`, true, {
    coalesce: false, timeout: null, evictable: false, trackOverflow: false,
  });
  const failures = [];
  const warnings = [];
  let added = 0;
  let processed = 0;
  let lastProgressAt = performance.now();
  for (const file of files) {
    try {
      if (file.size > 50 * 1024 * 1024) throw new Error("File exceeds the 50 MiB limit.");
      const response = await request("/api/images", {
        method: "POST", headers: { "Content-Type": "application/octet-stream", "X-File-Name": encodeURIComponent(file.name) },
        body: file,
      });
      const image = await response.json();
      images.push(image);
      if (!selected) selected = image.id;
      try {
        await loadThumbnail(image);
      } catch (error) {
        warnings.push(`${image.name}: thumbnail unavailable: ${error.message}`);
        addUploadDetail("Thumbnail warning", `${image.name}: ${error.message}`);
      }
      added++;
      if (!dirty && !saving) render();
      else renderImages();
    } catch (error) {
      failures.push(`${file.name}: ${error.message}`);
      addUploadDetail("Upload failed", `${file.name}: ${error.message}`);
    } finally {
      processed++;
      const now = performance.now();
      if (now - lastProgressAt >= 1000) {
        updateNotification(batchNotification, `Adding images: ${processed} of ${total} processed.`, {
          timeout: null, evictable: false,
        });
        lastProgressAt = now;
      }
    }
  }
  const failureSummary = failures.length ? `; ${failures.length} failed` : "";
  const warningSummary = warnings.length ? `; ${warnings.length} succeeded with thumbnail warning${warnings.length === 1 ? "" : "s"}` : "";
  const summary = `Added ${added} of ${total} images${failureSummary}${warningSummary}.`;
  if (batchNotification) {
    updateNotification(batchNotification, summary, { timeout: 5000, evictable: true });
  } else {
    message(summary, true, { pendingText: summary });
  }
}

let uploadDetailCount = 0;

function addUploadDetail(kind, text) {
  const details = $("upload-details");
  uploadDetailCount++;
  details.hidden = false;
  $("upload-details-summary").textContent = `Upload details (${uploadDetailCount})`;
  const item = document.createElement("li");
  item.textContent = `${kind}: ${text}`;
  $("upload-detail-list").append(item);
}

const settingsFields = {
  color_aware: "color-aware", invert: "invert", auto_orient: "auto-orient",
  color_managed: "color-managed", tone_map: "tone-map", contrast: "contrast",
  detail_mode: "detail-mode", block_size: "block-size", font_size: "font-size",
  charset: "charset", characters: "characters", font_path: "font-path",
  page_size: "page-size", page_width: "page-width", page_height: "page-height",
  margin: "margin", leading_em: "leading-em", dpi: "dpi",
  palette_cache: "palette-cache", converter: "converter", verbose: "verbose",
};

function populateFonts(value) {
  const select = $("font-path");
  select.replaceChildren();
  if (!fonts.length) {
    const option = document.createElement("option");
    option.value = "";
    option.textContent = "No compatible fonts found — choose a .ttf file";
    select.append(option);
  }
  for (const font of fonts) {
    const option = document.createElement("option");
    option.value = font.path;
    option.textContent = `${font.name} — ${font.path}`;
    select.append(option);
  }
  select.value = value || "";
}

function loadSettings(settings) {
  populateFonts(settings.font_path);
  for (const [key, id] of Object.entries(settingsFields)) {
    const control = $(id);
    if (control.type === "checkbox") control.checked = settings[key];
    else control.value = settings[key] ?? "";
  }
  document.querySelector(`input[name="orientation"][value="${settings.orientation_mode}"]`).checked = true;
  $("settings-error").hidden = true;
  $("settings-status").textContent = dirty ? "Unsaved changes." : "Settings saved for this variant.";
  updateSettingsDisplay();
}

function updateSettingsDisplay() {
  const color = $("color-aware").checked;
  const stretch = $("contrast").value === "1";
  $("contrast-stretch").disabled = color;
  $("color-aware").disabled = stretch;
  $("contrast-help").textContent = color ?
    "Contrast 1 is unavailable with color-aware output because it stretches brightness rather than matching source colors." :
    stretch ? "Color-aware is unavailable while contrast 1 is selected. Choose contrast 0 to enable it." :
      "Contrast 1 stretches brightness; palette-range already stretches monochrome images.";
  const range = $("tone-map").value === "palette-range";
  $("tone-help").textContent = color ?
    (range ? "Palette range compresses RGB colors toward white to match available ink coverage; it does not stretch brightness." :
      "Absolute matches source colors directly; dark or saturated colors may map to the same ink.") :
    (range ? "Palette range maps image brightness across the selected characters; uniform images use absolute matching." :
      "Absolute matches brightness directly; contrast 1 can stretch it first.");
  $("block-field").hidden = $("detail-mode").value !== "block";
  $("font-size-field").hidden = $("detail-mode").value !== "font";
  $("characters-field").hidden = $("charset").value !== "custom";
  $("custom-page").hidden = $("page-size").value !== "custom";
  const image = images.find((item) => item.id === selected);
  if (!image) return;
  const dimensions = image[$("auto-orient").checked ? "oriented_dimensions" : "stored_dimensions"];
  $("dimensions").textContent = `Effective image: ${dimensions[0]} × ${dimensions[1]} pixels`;
  $("preview").classList.toggle("unoriented", !$("auto-orient").checked);
  let orientation = document.querySelector('input[name="orientation"]:checked').value;
  if (orientation === "auto") orientation = dimensions[0] > dimensions[1] ? "landscape" : "portrait";
  $("effective-orientation").textContent = `Page: ${orientation}.`;
  let page = $("page-size").value === "Letter" ? [8.5, 11] :
    $("page-size").value === "A4" ? [210 / 25.4, 297 / 25.4] :
      [Number($("page-width").value), Number($("page-height").value)];
  if (!page.every((n) => Number.isFinite(n) && n > 0 && n <= 200)) {
    $("page-illustration").hidden = true;
    $("effective-orientation").textContent += " Enter valid dimensions to show the layout.";
    return;
  }
  $("page-illustration").hidden = false;
  page = [Math.min(...page), Math.max(...page)];
  if (orientation === "landscape") page.reverse();
  const scale = 200 / Math.max(...page);
  const width = page[0] * scale, height = page[1] * scale;
  const x = (220 - width) / 2, y = (220 - height) / 2;
  const margin = Number($("margin").value);
  const inset = Number.isFinite(margin) && margin >= 0 ? Math.min(margin * scale, Math.min(width, height) / 2) : 0;
  for (const [id, attrs] of [
    ["page-outline", { x, y, width, height }],
    ["page-content", { x: x + inset, y: y + inset, width: width - 2 * inset, height: height - 2 * inset }],
  ]) {
    for (const [key, value] of Object.entries(attrs)) $(id).setAttribute(key, value);
  }
}

function activateSettingsTab(name, moveFocus = false) {
  activeSettingsTab = name;
  for (const tab of document.querySelectorAll('[role="tab"]')) {
    const active = tab.id === `tab-${name}`;
    tab.setAttribute("aria-selected", String(active));
    tab.tabIndex = active ? 0 : -1;
    $(`panel-${tab.id.slice(4)}`).hidden = !active;
    if (active && moveFocus) tab.focus();
  }
}

function initializeSettingsTabs() {
  const tabs = Array.from(document.querySelectorAll('[role="tab"]'));
  for (const [index, tab] of tabs.entries()) {
    tab.addEventListener("click", () => activateSettingsTab(tab.id.slice(4)));
    tab.addEventListener("keydown", (event) => {
      let next = index;
      if (event.key === "ArrowRight") next = (tabs.indexOf(tab) + 1) % tabs.length;
      else if (event.key === "ArrowLeft") next = (tabs.indexOf(tab) - 1 + tabs.length) % tabs.length;
      else if (event.key === "Home") next = 0;
      else if (event.key === "End") next = tabs.length - 1;
      else return;
      event.preventDefault();
      activateSettingsTab(tabs[next].id.slice(4), true);
    });
  }
  activateSettingsTab(activeSettingsTab);
}

function fieldValidationError(text, fieldId) {
  const error = new Error(text);
  error.fieldId = fieldId;
  return error;
}

function presentSettingsError(error) {
  const field = error.fieldId && $(error.fieldId);
  const panel = field?.closest('[role="tabpanel"]');
  if (panel) activateSettingsTab(panel.id.slice("panel-".length));
  $("settings-error").textContent = error.message;
  $("settings-error").hidden = false;
  $("settings-error").focus();
}

function readSettings() {
  const value = (id) => $(id).value;
  const number = (id, label, min, max, integer = false, optional = false) => {
    const raw = value(id);
    if (optional && raw === "") return null;
    const n = Number(raw);
    if (raw === "" || !Number.isFinite(n) || n < min || n > max ||
        (min === 0 && id !== "margin" && n === 0) || (integer && !Number.isSafeInteger(n))) {
      throw fieldValidationError(label, id);
    }
    return n;
  };
  const mode = value("detail-mode"), charset = value("charset"), page = value("page-size");
  const settings = {
    color_aware: $("color-aware").checked, invert: $("invert").checked,
    auto_orient: $("auto-orient").checked, color_managed: $("color-managed").checked,
    tone_map: value("tone-map"), contrast: value("contrast"), detail_mode: mode,
    block_size: mode === "block" ? number("block-size", "Block size must be a positive whole number.", 1, Number.MAX_SAFE_INTEGER, true) : null,
    font_size: mode === "font" ? number("font-size", "Target font size must be greater than 0 and at most 1000 pt.", 0, 1000) : null,
    charset, characters: charset === "custom" ? value("characters") : "",
    font_path: value("font-path"), page_size: page,
    page_width: page === "custom" ? number("page-width", "Custom width must be greater than 0 and at most 200 inches.", 0, 200) : null,
    page_height: page === "custom" ? number("page-height", "Custom height must be greater than 0 and at most 200 inches.", 0, 200) : null,
    orientation_mode: document.querySelector('input[name="orientation"]:checked').value,
    margin: number("margin", "Margin must be a nonnegative number.", 0, Number.MAX_VALUE),
    leading_em: number("leading-em", "Line spacing must be greater than 0 and at most 10 em.", 0, 10, false, true),
    dpi: number("dpi", "Measurement DPI must be a whole number between 1 and 1200.", 1, 1200, true),
    palette_cache: $("palette-cache").checked, converter: value("converter"), verbose: $("verbose").checked,
  };
    if (settings.color_aware && settings.contrast === "1") throw fieldValidationError("Color-aware output cannot use contrast 1.", "contrast");
  if (charset === "custom" && (!settings.characters || [...settings.characters].some((c) => c.charCodeAt(0) < 32 || c.charCodeAt(0) > 126) ||
      new Set(settings.characters).size !== settings.characters.length)) throw fieldValidationError("Custom characters must be unique printable ASCII characters.", "characters");
    if (!settings.font_path) throw fieldValidationError("Choose a compatible local TrueType font.", "font-path");
  const dimensions = page === "Letter" ? [8.5, 11] : page === "A4" ? [210 / 25.4, 297 / 25.4] : [settings.page_width, settings.page_height];
    if (settings.margin * 2 >= Math.min(...dimensions)) throw fieldValidationError("Margins must leave usable space on the page.", "margin");
    if (!settings.converter.trim()) throw fieldValidationError("Enter the converter executable path.", "converter");
  return settings;
}

async function saveSettings(event) {
  event.preventDefault();
  const image = images.find((item) => item.id === selected);
  const variant = currentVariant();
  if (!image || !variant) return;
  try {
    const settings = readSettings();
    saving = true;
    document.querySelectorAll("#settings-form input, #settings-form select, #settings-form button, #image-list button, #image-list input, #file-picker")
      .forEach((control) => { control.disabled = true; });
    const response = await request(`/api/images/${image.id}/variants/${variant.id}/settings`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(settings),
    });
    Object.assign(image, await response.json());
    dirty = false;
    render();
  } catch (error) {
    presentSettingsError(error);
  } finally {
    saving = false;
    document.querySelectorAll("#settings-form input, #settings-form select, #settings-form button, #image-list button, #image-list input, #file-picker")
      .forEach((control) => { control.disabled = false; });
    updateSettingsDisplay();
  }
}

async function saveOrientation() {
  const image = images.find((item) => item.id === selected);
  if (!image) return;
  saving = true;
  const controls = document.querySelectorAll('#auto-orient, input[name="orientation"], #save-settings, #image-list button, #file-picker');
  controls.forEach((control) => { control.disabled = true; });
  try {
    const response = await request(`/api/images/${image.id}/orientation`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        auto_orient: $("auto-orient").checked,
        orientation_mode: document.querySelector('input[name="orientation"]:checked').value,
      }),
    });
    Object.assign(image, await response.json());
    const thumb = document.querySelector(`.image-item[data-image-id="${image.id}"] img`);
    if (thumb) thumb.classList.toggle("unoriented", !image.variant.auto_orient);
    $("settings-status").textContent = dirty ? "Unsaved changes." : "Orientation saved for this variant.";
  } catch (error) {
    $("auto-orient").checked = image.variant.auto_orient;
    document.querySelector(`input[name="orientation"][value="${image.variant.orientation_mode}"]`).checked = true;
    message(`${image.name}: unable to save orientation: ${error.message}`);
  } finally {
    saving = false;
    document.querySelectorAll('#auto-orient, input[name="orientation"], #save-settings, #image-list button, #file-picker')
      .forEach((control) => { control.disabled = false; });
    updateSettingsDisplay();
  }
}

async function variantAction(action, extra = {}) {
  const image = currentImage();
  const variant = currentVariant();
  if (!image || !variant) return;
  const method = action === "remove" ? "DELETE" :
    action === "duplicate" ? "POST" : "POST";
  let path = `/api/images/${image.id}/variants/${variant.id}`;
  if (action === "select") path += "";
  let body = { action };
  if (action === "rename") Object.assign(body, extra);
  if (action === "duplicate") Object.assign(body, extra);
  const response = await request(path, {
    method,
    headers: method === "DELETE" ? undefined : { "Content-Type": "application/json" },
    body: method === "DELETE" ? undefined : JSON.stringify(body),
  });
  const updated = await response.json();
  const index = images.findIndex((item) => item.id === image.id);
  images[index] = updated;
  selectedVariants.set(image.id, updated.selected_variant);
  dirty = false;
  render();
  message(`Variant ${action}d.`, true);
}

async function addVariant() {
  const image = currentImage();
  if (!image) return;
  const name = prompt("New variant name", `Variant ${image.variants.length + 1}`);
  if (!name) return;
  try {
    const response = await request(`/api/images/${image.id}/variants`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    });
    const updated = await response.json();
    const index = images.findIndex((item) => item.id === image.id);
    images[index] = updated;
    selectedVariants.set(image.id, updated.selected_variant);
    dirty = false;
    render();
    message(`Added ${name}.`, true);
  } catch (error) {
    message(error.message);
  }
}

function renderVariantFiles() {
  const container = $("variant-files");
  container.replaceChildren();
  for (const image of images) {
    for (const variant of image.variants || [image.variant]) {
      const row = document.createElement("div");
      row.className = "variant-file-row";
      const label = document.createElement("strong");
      label.textContent = `${image.name} · ${variant.name}`;
      const filename = document.createElement("input");
      filename.type = "text";
      filename.value = variant.filename;
      filename.setAttribute("aria-label", `Filename for ${variant.name}`);
      filename.addEventListener("change", async () => {
        try {
          const response = await request(`/api/images/${image.id}/variants/${variant.id}`, {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ action: "rename", filename: filename.value }),
          });
          const updated = await response.json();
          images[images.findIndex((item) => item.id === image.id)] = updated;
          renderVariantFiles();
          if (image.id === selected) render();
          message("Filename updated.", true);
        } catch (error) {
          filename.value = variant.filename;
          message(error.message);
        }
      });
      const destination = document.createElement("select");
      destination.setAttribute("aria-label", `Destination for ${variant.name}`);
      const modes = [
        ["batch", "Use batch destination"],
        ["browser", "Browser download"],
        ["folder", "Local folder override"],
      ];
      for (const [value, text] of modes) {
        const option = document.createElement("option");
        option.value = value;
        option.textContent = text;
        destination.append(option);
      }
      destination.value = variant.destination?.mode || "batch";
      destination.addEventListener("change", async () => {
        try {
          const payload = { mode: destination.value };
          if (destination.value === "folder") {
            const folder = prompt("Local destination folder", $("folder-path").value || "");
            if (!folder) { destination.value = variant.destination?.mode || "batch"; return; }
            payload.folder = folder;
          }
          const response = await request(`/api/images/${image.id}/variants/${variant.id}/destination`, {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          });
          const updated = await response.json();
          images[images.findIndex((item) => item.id === image.id)] = updated;
          renderVariantFiles();
          message("Variant destination updated.", true);
        } catch (error) {
          destination.value = variant.destination?.mode || "batch";
          message(error.message);
        }
      });
      row.append(label, filename, destination);
      container.append(row);
    }
  }
}

async function setBatchDestination(mode, folder) {
  const payload = { mode };
  if (mode === "folder" && folder) payload.folder = folder;
  const response = await request("/api/destination", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await response.json();
  $("folder-status").textContent = data.mode === "folder" ?
    `Batch folder: ${data.folder}` : "Browser downloads are used.";
  renderVariantFiles();
  message("Batch destination updated.", true);
}

async function checkCollisions() {
  try {
    const report = await (await request("/api/collisions")).json();
    if (!report.conflicts.length) {
      $("collision-status").textContent = "No duplicate or existing filenames detected.";
      return;
    }
    const choice = prompt(
      `${report.conflicts.length} filename conflict(s) found. Enter replace, rename, or skip.`,
      "rename",
    );
    if (!choice || !["replace", "rename", "skip"].includes(choice.trim().toLowerCase())) {
      $("collision-status").textContent = "Conflicts remain unresolved.";
      return;
    }
    const action = choice.trim().toLowerCase();
    if (action === "rename") {
      for (const conflict of report.conflicts) {
        await request(`/api/images/${conflict.image_id}/variants/${conflict.variant_id}`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action: "rename", filename: conflict.suggested_filename }),
        }).then(async (response) => {
          const updated = await response.json();
          images[images.findIndex((item) => item.id === conflict.image_id)] = updated;
        });
      }
      render();
    }
    $("collision-status").textContent = action === "rename" ?
      "Conflicting filenames were given distinct names." :
      action === "replace" ? "Replace was selected; existing files will only be replaced after confirmation in the final generation step." :
        "Conflicting jobs will be skipped.";
  } catch (error) {
    $("collision-status").textContent = error.message;
  }
}

async function uploadFont(event) {
  const file = event.target.files[0];
  if (!file) return;
  const imageId = selected;
  try {
    if (file.size > 10 * 1024 * 1024) throw new Error("Font exceeds the 10 MiB limit.");
    event.target.disabled = true;
    const response = await request("/api/fonts", {
      method: "POST", headers: { "Content-Type": "application/octet-stream", "X-File-Name": encodeURIComponent(file.name) }, body: file,
    });
    const font = await response.json();
    fonts.push(font);
    if (selected === imageId) {
      populateFonts(font.path);
      dirty = true;
      $("settings-status").textContent = "Unsaved changes.";
    }
    message(`Validated font ${file.name}.`, true);
  } catch (error) {
    message(`${file.name}: ${error.message}`);
  } finally {
    event.target.disabled = false;
    event.target.value = "";
  }
}

$("file-picker").addEventListener("change", (event) => {
  addFiles(Array.from(event.target.files));
  event.target.value = "";
});
initializeSettingsTabs();
const drop = $("drop-zone");
for (const eventName of ["dragenter", "dragover"]) {
  drop.addEventListener(eventName, (event) => { event.preventDefault(); drop.classList.add("dragging"); });
}
for (const eventName of ["dragleave", "drop"]) {
  drop.addEventListener(eventName, (event) => { event.preventDefault(); drop.classList.remove("dragging"); });
}
drop.addEventListener("drop", (event) => addFiles(Array.from(event.dataTransfer.files)));
$("settings-form").addEventListener("submit", saveSettings);
$("settings-form").addEventListener("input", (event) => {
  if (event.target.id === "font-file") return;
  if (event.target.id === "auto-orient" || event.target.name === "orientation") {
    updateSettingsDisplay();
    saveOrientation();
    return;
  }
  dirty = true;
  $("settings-status").textContent = "Unsaved changes.";
  $("settings-error").hidden = true;
  updateSettingsDisplay();
});
$("font-file").addEventListener("change", uploadFont);
$("variant-select").addEventListener("change", async (event) => {
  const image = currentImage();
  if (!image || dirty && !confirm("Discard unsaved settings for this variant?")) {
    event.target.value = currentVariant()?.id || "";
    return;
  }
  dirty = false;
  selectedVariants.set(image.id, event.target.value);
  try {
    const response = await request(`/api/images/${image.id}/variants/${event.target.value}`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "select" }),
    });
    const updated = await response.json();
    images[images.findIndex((item) => item.id === image.id)] = updated;
    render();
  } catch (error) {
    message(error.message);
  }
});
$("add-variant").addEventListener("click", addVariant);
$("duplicate-variant").addEventListener("click", async () => {
  const name = prompt("Duplicate name", `${currentVariant()?.name || "Variant"} copy`);
  if (name) await variantAction("duplicate", { name });
});
$("rename-variant").addEventListener("click", async () => {
  const variant = currentVariant();
  if (!variant) return;
  const name = prompt("Variant name", variant.name);
  if (!name) return;
  const filename = prompt("PDF filename", variant.filename);
  if (!filename) return;
  await variantAction("rename", { name, filename });
});
$("remove-variant").addEventListener("click", async () => {
  if (currentVariant() && confirm("Remove this variant?")) await variantAction("remove");
});
$("apply-selected").addEventListener("click", async () => {
  if (!selectedTargets.size) return;
  const imageIds = Array.from(selectedTargets);
  if (!confirm(`Apply the settings currently shown to ${imageIds.length} selected image${imageIds.length === 1 ? "" : "s"}' active variant${imageIds.length === 1 ? "" : "s"}? Other variants, filenames, and destinations will not change.`)) return;
  try {
    const settings = readSettings();
    saving = true;
    document.querySelectorAll("#settings-form input, #settings-form select, #settings-form button, #file-picker")
      .forEach((control) => { control.disabled = true; });
    renderImages();
    const response = await request("/api/apply-settings-selected", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ image_ids: imageIds, settings }),
    });
    const result = await response.json();
    result.forEach((image) => {
      images[images.findIndex((item) => item.id === image.id)] = image;
    });
    if (imageIds.includes(selected)) {
      dirty = false;
      render();
    } else {
      renderImages();
    }
    message(`Settings applied to ${imageIds.length} selected image${imageIds.length === 1 ? "" : "s"}.`, true);
  } catch (error) {
    presentSettingsError(error);
  } finally {
    saving = false;
    document.querySelectorAll("#settings-form input, #settings-form select, #settings-form button, #file-picker")
      .forEach((control) => { control.disabled = false; });
    renderImages();
  }
});
for (const radio of document.querySelectorAll('input[name="batch-destination"]')) {
  radio.addEventListener("change", async () => {
    $("folder-controls").hidden = radio.value !== "folder";
    if (radio.value === "browser") await setBatchDestination("browser");
  });
}
$("choose-folder").addEventListener("click", async () => {
  try {
    const manual = $("folder-path").value.trim();
    const response = await request("/api/folders/choose", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(manual ? { folder: manual } : {}),
    });
    const data = await response.json();
    $("folder-path").value = data.folder;
    await setBatchDestination("folder", data.folder);
  } catch (error) {
    message(error.message);
  }
});
$("folder-path").addEventListener("change", async () => {
  if (!$("folder-path").value.trim()) return;
  try {
    await setBatchDestination("folder", $("folder-path").value.trim());
  } catch (error) {
    message(error.message);
  }
});
$("check-collisions").addEventListener("click", checkCollisions);
let jobPoll = null;

function renderJobs(jobs) {
  const container = $("job-status");
  container.replaceChildren();
  let completed = 0;
  for (const job of jobs) {
    if (job.status === "completed") completed++;
    const row = document.createElement("div");
    row.className = `job-row ${job.status}`;
    const title = document.createElement("strong");
    title.textContent = `${job.filename} — ${job.status}`;
    row.append(title);
    if (job.message) {
      const message = document.createElement("p");
      message.className = "muted";
      message.textContent = job.message;
      row.append(message);
    }
    if (job.status === "completed") {
      const actions = document.createElement("div");
      actions.className = "button-row";
      const preview = document.createElement("button");
      preview.type = "button";
      preview.className = "secondary";
      preview.textContent = "Preview";
      preview.addEventListener("click", () => {
        $("pdf-preview").src = `/api/jobs/${job.id}/preview`;
        $("pdf-preview-section").hidden = false;
        $("pdf-preview-section").scrollIntoView({ behavior: "smooth" });
      });
      const download = document.createElement("a");
      download.className = "secondary";
      download.textContent = "Download";
      download.href = `/api/jobs/${job.id}/download`;
      download.download = job.filename;
      actions.append(preview, download);
      row.append(actions);
    }
    if (job.status === "queued" || job.status === "running") {
      const cancel = document.createElement("button");
      cancel.type = "button";
      cancel.className = "secondary";
      cancel.textContent = "Cancel";
      cancel.addEventListener("click", async () => {
        await request(`/api/jobs/${job.id}/cancel`, { method: "POST", body: "" });
        pollJobs();
      });
      row.append(cancel);
    }
    container.append(row);
  }
  $("download-zip").disabled = completed === 0;
}

async function pollJobs() {
  try {
    const jobs = await (await request("/api/jobs")).json();
    renderJobs(jobs);
    if (jobs.some((job) => ["queued", "running", "cancel_requested"].includes(job.status))) {
      jobPoll = setTimeout(pollJobs, 500);
    } else if (jobPoll) {
      clearTimeout(jobPoll);
      jobPoll = null;
    }
  } catch (error) {
    message(`Unable to read job status: ${error.message}`);
  }
}

async function startGeneration() {
  try {
    const report = await (await request("/api/collisions")).json();
    let policy = "ask";
    if (report.conflicts.length) {
      const choice = prompt(
        `${report.conflicts.length} filename conflict(s). Enter replace, rename, or skip.`,
        "rename",
      );
      if (!choice) return;
      policy = choice.trim().toLowerCase();
      if (!["replace", "rename", "skip"].includes(policy)) {
        $("collision-status").textContent = "Choose replace, rename, or skip.";
        return;
      }
    }
    const response = await request("/api/jobs/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ collision_policy: policy }),
    });
    await response.json();
    if (jobPoll) clearTimeout(jobPoll);
    await pollJobs();
  } catch (error) {
    message(error.message);
  }
}

$("generate").addEventListener("click", startGeneration);
$("cancel-all").addEventListener("click", async () => {
  await request("/api/jobs/cancel-all", { method: "POST", body: "" });
  pollJobs();
});
$("download-zip").addEventListener("click", () => {
  location.href = "/api/jobs.zip";
});
window.addEventListener("beforeunload", (event) => {
  if (dirty) event.preventDefault();
});
$("close-session").addEventListener("click", async () => {
  if (dirty && !confirm("Close the session and discard unsaved settings?")) return;
  try {
    await request("/api/shutdown", { method: "POST", body: "" });
    sessionStorage.removeItem("ascii-session-token");
    document.querySelector("main").replaceChildren();
    const closed = document.createElement("p");
    closed.textContent = "Session closed. You can close this tab.";
    document.querySelector("main").append(closed);
  } catch (error) {
    message(`Unable to close session: ${error.message}`);
  }
});

async function restore() {
  try {
    fonts = await (await request("/api/fonts")).json();
    const response = await request("/api/images");
    for (const image of await response.json()) {
      images.push(image);
      try { await loadThumbnail(image); }
      catch (error) { message(`${image.name}: thumbnail unavailable: ${error.message}`); }
    }
    selected = images[0]?.id || null;
    render();
  } catch (error) {
    message(`Unable to connect to the local session: ${error.message}`);
  }
}
restore();
