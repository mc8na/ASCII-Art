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
const thumbnailModes = new Map();
const deletingImages = new Set();
let fonts = [];
let selected = null;
const selectedVariants = new Map();
const asciiPreviewStates = new Map();
const asciiPreviewObjectUrls = new Map();
let asciiPreviewSequence = 0;
const settingsApplyTimers = new Map();
const settingsApplyPending = new Map();
const settingsApplyRunning = new Map();
const appliedSettings = new Map();
let detailDefaultSequence = 0;
let detailDefaultPending = false;
const editedDetailFields = new Set();
let activeSettingsTab = "appearance";
const informationalNotifications = [];
const maxInformationalNotifications = 3;
let overflowCount = 0;
let overflowMessage = "";
const persistentErrors = new Map();
let destinationRequestSequence = 0;
let savedBatchDestination = { mode: "browser", folder: null };

function currentImage() {
  return images.find((item) => item.id === selected) || null;
}

function currentVariant() {
  const image = currentImage();
  if (!image) return null;
  const id = selectedVariants.get(image.id) || image.selected_variant || image.variant?.id;
  return image.variants?.find((variant) => variant.id === id) || image.variant;
}

function canonicalSettings(settings) {
  if (!settings) return null;
  const numberValue = (value) => {
    if (value === null || value === undefined || String(value).trim() === "") return null;
    const number = Number(value);
    return Number.isFinite(number) ? number : String(value);
  };
  const mode = settings.detail_mode;
  const charset = settings.charset;
  const pageSize = settings.page_size;
  return {
    color_aware: Boolean(settings.color_aware), invert: Boolean(settings.invert),
    auto_orient: Boolean(settings.auto_orient), use_stored_orientation: Boolean(settings.use_stored_orientation),
    color_managed: Boolean(settings.color_managed), retry_without_color_profile: Boolean(settings.retry_without_color_profile),
    tone_map: String(settings.tone_map ?? ""), contrast: String(settings.contrast ?? ""),
    detail_mode: String(mode ?? ""), block_size: mode === "block" ? numberValue(settings.block_size) : null,
    font_size: mode === "font" ? numberValue(settings.font_size) : null,
    charset: String(charset ?? ""), characters: charset === "custom" ? String(settings.characters ?? "") : "",
    font_path: String(settings.font_path ?? ""), page_size: String(pageSize ?? ""),
    page_width: pageSize === "custom" ? numberValue(settings.page_width) : null,
    page_height: pageSize === "custom" ? numberValue(settings.page_height) : null,
    orientation_mode: String(settings.orientation_mode ?? ""),
    margin: numberValue(settings.margin), leading_em: numberValue(settings.leading_em),
    dpi: numberValue(settings.dpi), palette_cache: Boolean(settings.palette_cache),
    converter: String(settings.converter ?? ""), verbose: Boolean(settings.verbose),
  };
}

function previewSettingsKey(settings) {
  return JSON.stringify(canonicalSettings(settings));
}

function compactPreviewError(detail) {
  const text = String(detail || "").toLowerCase();
  if (text.includes("empty rendered cell") || text.includes("unable to measure")) {
    return "Preview too detailed. Increase font size or DPI, reduce margins, or choose Automatic detail.";
  }
  if (text.includes("image grid cannot fit") || text.includes("page is too small")) {
    return "Preview is too large for the page. Increase page size or reduce margins.";
  }
  if (text.includes("timed out") || text.includes("timeout")) {
    return "Preview took too long. Reduce the detail level or try again.";
  }
  if (text.includes("could not be decoded") || text.includes("unable to decode") || text.includes("unsupported image")) {
    return "The image could not be previewed. Try another image or export a copy.";
  }
  if (text.includes("selected font") || (text.includes("font") && /missing|cannot|does not contain|load|unsupported|compat/.test(text))) {
    return "Selected font cannot be used. Choose another font and try again.";
  }
  if (text.includes("converter") && (text.includes("unavailable") || text.includes("executable"))) {
    return "The preview converter is unavailable. Reinstall the app dependencies and try again.";
  }
  return "Preview could not be generated. Check the settings and try again.";
}

function showAsciiPreviewState(status, message = "") {
  const image = $("ascii-preview-image");
  const empty = $("ascii-preview-empty");
  const generate = $("ascii-preview-generate");
  const hasImage = image.hasAttribute("src");
  generate.disabled = status === "ready" || status === "pending" || status === "running";
  if (status === "ready") {
    image.hidden = false;
    empty.hidden = true;
  } else if (status === "pending" || status === "running") {
    if (!hasImage) {
      image.hidden = true;
      empty.hidden = false;
      empty.textContent = "Generating preview…";
    } else {
      empty.hidden = true;
      image.hidden = false;
    }
  } else if (status === "stale") {
    image.hidden = !hasImage;
    empty.hidden = hasImage;
    empty.textContent = "Generate a preview for the current settings.";
  } else if (status === "failed") {
    image.hidden = !hasImage;
    empty.hidden = false;
    empty.textContent = compactPreviewError(message);
  } else {
    image.hidden = true;
    empty.hidden = false;
    empty.textContent = "Generate a preview to see the current settings.";
  }
}

async function loadAsciiPreviewImage(image, variant, key, settingsKey, sequence) {
  if (sequence !== asciiPreviewSequence) return;
  if (currentImage()?.id !== image.id || currentVariant()?.id !== variant.id) return;
  if (previewSettingsKey(variant.settings) !== settingsKey) return;
  const response = await request(`/api/images/${image.id}/variants/${variant.id}/preview/${key}.png`);
  if (sequence !== asciiPreviewSequence) return;
  if (currentImage()?.id !== image.id || currentVariant()?.id !== variant.id) return;
  if (previewSettingsKey(currentVariant().settings) !== settingsKey) return;
  const blob = await response.blob();
  if (sequence !== asciiPreviewSequence) return;
  if (currentImage()?.id !== image.id || currentVariant()?.id !== variant.id) return;
  if (previewSettingsKey(currentVariant().settings) !== settingsKey) return;
  const oldUrl = asciiPreviewObjectUrls.get(key);
  if (oldUrl) URL.revokeObjectURL(oldUrl);
  const url = URL.createObjectURL(blob);
  asciiPreviewObjectUrls.set(key, url);
  const state = asciiPreviewStates.get(variant.id);
  asciiPreviewStates.set(variant.id, {
    ...(state || {}), settingsKey, requestSettingsKey: null, requestStatus: null,
    key, status: "ready", url,
  });
  $("ascii-preview-image").src = url;
  showAsciiPreviewState("ready");
}

async function refreshAsciiPreviewStatus(image, variant, settingsKey, sequence) {
  try {
    const response = await request(`/api/images/${image.id}/variants/${variant.id}/preview/status`);
    const data = await response.json();
    if (sequence !== asciiPreviewSequence) return;
    if (currentImage()?.id !== image.id || currentVariant()?.id !== variant.id) return;
    if (previewSettingsKey(currentVariant().settings) !== settingsKey) return;
    const state = asciiPreviewStates.get(variant.id);
    if (!state || state.requestSettingsKey !== settingsKey) return;
    if (data.status === "ready") {
      await loadAsciiPreviewImage(image, variant, data.key, settingsKey, sequence);
    } else if (data.status === "pending" || data.status === "running") {
      asciiPreviewStates.set(variant.id, { ...state, key: data.key, status: data.status, requestStatus: data.status });
      showAsciiPreviewState(data.status);
      setTimeout(() => refreshAsciiPreviewStatus(image, variant, settingsKey, sequence), 900);
    } else if (data.status === "failed") {
      asciiPreviewStates.set(variant.id, {
        ...state, key: data.key, status: "failed", requestStatus: "failed",
        error: data.error, metadata_error: data.metadata_error,
      });
      showAsciiPreviewState("failed", data.error);
    } else {
      asciiPreviewStates.set(variant.id, { ...state, status: "stale", requestStatus: null });
      showAsciiPreviewState(state.settingsKey ? "stale" : "empty");
    }
  } catch (error) {
    if (sequence !== asciiPreviewSequence) return;
    if (currentImage()?.id === image.id && currentVariant()?.id === variant.id) {
      const state = asciiPreviewStates.get(variant.id) || {};
      const previewError = compactPreviewError(error.message);
      asciiPreviewStates.set(variant.id, {
        ...state, requestSettingsKey: settingsKey, requestStatus: "failed",
        status: "failed", error: previewError,
      });
      showAsciiPreviewState("failed", previewError);
    }
  }
}

async function requestAsciiPreview(image, variant) {
  const sequence = ++asciiPreviewSequence;
  const settingsKey = previewSettingsKey(variant.settings);
  const previous = asciiPreviewStates.get(variant.id);
  asciiPreviewStates.set(variant.id, {
    ...previous, requestSettingsKey: settingsKey, requestStatus: "pending", status: "pending",
  });
  showAsciiPreviewState("pending");
  try {
    const response = await request(`/api/images/${image.id}/variants/${variant.id}/preview`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
    });
    const data = await response.json();
    if (sequence !== asciiPreviewSequence) return;
    if (currentImage()?.id !== image.id || currentVariant()?.id !== variant.id) return;
    if (previewSettingsKey(currentVariant().settings) !== settingsKey) return;
    if (data.status === "ready") {
      await loadAsciiPreviewImage(image, variant, data.key, settingsKey, sequence);
    } else if (data.status === "failed") {
      asciiPreviewStates.set(variant.id, {
        ...previous, requestSettingsKey: settingsKey, requestStatus: "failed",
        key: data.key, status: "failed", error: data.error, metadata_error: data.metadata_error,
      });
      showAsciiPreviewState("failed", data.error);
    } else {
      asciiPreviewStates.set(variant.id, {
        ...previous, requestSettingsKey: settingsKey, requestStatus: data.status,
        key: data.key, status: data.status,
      });
      showAsciiPreviewState(data.status);
      setTimeout(() => refreshAsciiPreviewStatus(image, variant, settingsKey, sequence), 900);
    }
  } catch (error) {
    if (sequence !== asciiPreviewSequence) return;
    if (currentImage()?.id === image.id && currentVariant()?.id === variant.id) {
      const previewError = compactPreviewError(error.message);
      asciiPreviewStates.set(variant.id, {
        ...previous, requestSettingsKey: settingsKey, requestStatus: "failed",
        status: "failed", error: previewError,
      });
      showAsciiPreviewState("failed", previewError);
    }
  }
}

function renderAsciiPreview(image, variant) {
  const sequence = ++asciiPreviewSequence;
  const settingsKey = previewSettingsKey(variant.settings);
  const state = asciiPreviewStates.get(variant.id);
  if (state?.url) $("ascii-preview-image").src = state.url;
  if (state?.requestSettingsKey === settingsKey && state.requestStatus) {
    state.status = state.requestStatus;
  } else if (state?.requestStatus || (state?.settingsKey && state.settingsKey !== settingsKey)) {
    state.status = "stale";
  }
  if (state?.settingsKey === settingsKey && state.url) {
    showAsciiPreviewState("ready");
  } else if (state?.requestSettingsKey === settingsKey && state.status === "failed") {
    showAsciiPreviewState("failed", state.error);
  } else if (state?.requestSettingsKey === settingsKey &&
      (state.status === "pending" || state.status === "running")) {
    showAsciiPreviewState(state.status);
    refreshAsciiPreviewStatus(image, variant, settingsKey, sequence);
  } else if (state?.url) {
    showAsciiPreviewState("stale");
  } else if (state?.requestSettingsKey === settingsKey && state.status === "failed") {
    showAsciiPreviewState("failed", state.error);
  } else {
    $("ascii-preview-image").removeAttribute("src");
    showAsciiPreviewState("empty");
  }
}

function updateAsciiPreviewUnsavedIndicator() {
  const variant = currentVariant();
  if (!variant) return;
  const state = asciiPreviewStates.get(variant.id);
  let visibleSettings = variant.settings;
  try {
    visibleSettings = readSettings();
  } catch {
    // Invalid form values stay local and do not change the preview state.
  }
  const settingsKey = previewSettingsKey(visibleSettings);
  if (state?.requestSettingsKey === settingsKey && state.requestStatus) {
    state.status = state.requestStatus;
  } else if (state?.requestStatus || (state?.settingsKey && state.settingsKey !== settingsKey)) {
    state.status = "stale";
  } else if (state?.settingsKey === settingsKey && state.url) {
    state.status = "ready";
  }
  if (state?.settingsKey === settingsKey && state.url) {
    showAsciiPreviewState("ready");
  } else if (state?.requestSettingsKey === settingsKey && state.status === "failed") {
    showAsciiPreviewState("failed", state.error);
  } else if (state?.requestSettingsKey === settingsKey &&
      (state.status === "pending" || state.status === "running")) {
    showAsciiPreviewState(state.status);
  } else if (state?.url) {
    showAsciiPreviewState("stale");
  } else if (state?.status === "failed") {
    showAsciiPreviewState("failed", state.error);
  } else {
    showAsciiPreviewState("empty");
  }
}

function updateSettingsState() {
  const variantId = currentVariant()?.id;
  const applying = variantId && (settingsApplyTimers.has(variantId) ||
    settingsApplyPending.has(variantId) || settingsApplyRunning.has(variantId));
  $("settings-status").textContent = applying ? "Applying settings…" : "";
  updateAsciiPreviewUnsavedIndicator();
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

function clearPersistentError(key) {
  const entry = persistentErrors.get(key);
  if (!entry) return;
  persistentErrors.delete(key);
  entry.node.remove();
}

function persistentError(key, text) {
  clearPersistentError(key);
  const entry = document.createElement("div");
  entry.className = "message notification-error";
  entry.setAttribute("role", "alert");
  const copy = document.createElement("p");
  copy.textContent = text;
  const dismiss = document.createElement("button");
  dismiss.type = "button";
  dismiss.className = "notification-dismiss secondary";
  dismiss.setAttribute("aria-label", `Dismiss notification: ${text}`);
  dismiss.textContent = "Dismiss";
  dismiss.addEventListener("click", () => clearPersistentError(key));
  entry.append(copy, dismiss);
  $("messages").append(entry);
  persistentErrors.set(key, { node: entry });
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
  const entry = document.createElement("div");
  entry.className = "message notification-error";
  entry.setAttribute("role", "alert");
  const copy = document.createElement("p");
  copy.textContent = text;
  entry.append(copy);
  $("messages").append(entry);
  setTimeout(() => entry.remove(), 8000);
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
  const settings = image.variant?.settings || {};
  const autoOrient = Boolean(settings.auto_orient && !settings.use_stored_orientation);
  const colorManaged = Boolean(settings.color_managed && !settings.retry_without_color_profile);
  const supportsNativeMetadata = image.media_type !== "image/x-portable-pixmap";
  const mode = supportsNativeMetadata ? `${autoOrient}:${colorManaged}` : "source";
  if (thumbnailModes.get(image.id) === mode) return;
  thumbnailModes.set(image.id, mode);
  const query = supportsNativeMetadata
    ? `?auto_orient=${Number(autoOrient)}&color_managed=${Number(colorManaged)}`
    : "";
  try {
    const response = await request(`/api/images/${image.id}/source${query}`);
    const objectUrl = URL.createObjectURL(await response.blob());
    if (thumbnailModes.get(image.id) !== mode) {
      URL.revokeObjectURL(objectUrl);
      return;
    }
    const previous = thumbnails.get(image.id);
    if (previous) URL.revokeObjectURL(previous);
    thumbnails.set(image.id, objectUrl);
    if (selected === image.id) render();
  } catch (error) {
    if (thumbnailModes.get(image.id) === mode) thumbnailModes.delete(image.id);
    throw error;
  }
}

function updateImageActionButtons() {
  const variantCount = images.reduce((count, image) =>
    count + (image.variants || (image.variant ? [image.variant] : [])).length, 0);
  $("generate").disabled = variantCount === 0;
  $("check-collisions").disabled = variantCount === 0;
}

function trashIcon() {
  const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  icon.setAttribute("class", "trash-icon");
  icon.setAttribute("viewBox", "0 0 24 24");
  icon.setAttribute("aria-hidden", "true");
  icon.setAttribute("focusable", "false");
  icon.innerHTML = '<path d="M4.5 7.5h15M9 7.5V5.75c0-.97.78-1.75 1.75-1.75h2.5C14.22 4 15 4.78 15 5.75V7.5"/><path class="trash-body" d="m6.75 7.75.8 11.05c.05.68.62 1.2 1.3 1.2h6.3c.68 0 1.25-.52 1.3-1.2l.8-11.05"/><path d="M10 10.5v6.25M14 10.5v6.25"/>';
  return icon;
}

async function deleteImage(image, button) {
  if (deletingImages.has(image.id)) return;
  const count = image.variants?.length || 1;
  if (!confirm(`Delete ${image.name} and its ${count} variant${count === 1 ? "" : "s"}?`)) return;
  const focusedAtStart = document.activeElement === button;
  deletingImages.add(image.id);
  button.disabled = true;
  try {
    await Promise.all((image.variants || [image.variant]).map((variant) => flushPendingSettings(variant.id)));
    await request(`/api/images/${image.id}`, { method: "DELETE" });
    const index = images.findIndex((item) => item.id === image.id);
    if (index < 0) return;
    const focusRow = ($("image-list").contains(document.activeElement) &&
      document.activeElement.closest("[data-image-id]")?.dataset.imageId === image.id) ||
      (focusedAtStart && (document.activeElement === document.body || !document.activeElement.isConnected));
    const [removed] = images.splice(index, 1);
    const thumbnail = thumbnails.get(image.id);
    if (thumbnail) URL.revokeObjectURL(thumbnail);
    thumbnails.delete(image.id);
    thumbnailModes.delete(image.id);
    selectedVariants.delete(image.id);
    const previewKeys = new Set();
    for (const variant of removed.variants || [removed.variant]) {
      const state = asciiPreviewStates.get(variant.id);
      if (state?.key) previewKeys.add(state.key);
      for (const [key, url] of asciiPreviewObjectUrls) {
        if (state?.url === url) previewKeys.add(key);
      }
      asciiPreviewStates.delete(variant.id);
      appliedSettings.delete(variant.id);
      const timer = settingsApplyTimers.get(variant.id);
      if (timer) clearTimeout(timer);
      settingsApplyTimers.delete(variant.id);
      settingsApplyPending.delete(variant.id);
    }
    for (const key of previewKeys) {
      const url = asciiPreviewObjectUrls.get(key);
      if ([...asciiPreviewStates.values()].some((state) => state.key === key || (url && state.url === url))) continue;
      if (url) URL.revokeObjectURL(url);
      asciiPreviewObjectUrls.delete(key);
    }
    if (selected === image.id) {
      ++asciiPreviewSequence;
      selected = images[Math.min(index, images.length - 1)]?.id || null;
      if (!selected) {
        $("preview").removeAttribute("src");
        $("ascii-preview-image").removeAttribute("src");
      }
    }
    render();
    if (focusRow) {
      const next = images[Math.min(index, images.length - 1)];
      const row = Array.from($("image-list").children).find((item) => item.dataset.imageId === next?.id);
      (row?.querySelector(".image-select") || $("file-picker")).focus();
    }
  } catch (error) {
    message(`Unable to delete ${image.name}: ${error.message}`);
    button.disabled = false;
  } finally {
    deletingImages.delete(image.id);
    const row = Array.from($("image-list").children).find((item) => item.dataset.imageId === image.id);
    if (row) {
      const discard = row.querySelector(".image-discard");
      discard.disabled = false;
      if (focusedAtStart && document.activeElement === document.body) discard.focus();
    }
  }
}

function renderImages() {
  updateImageActionButtons();
  $("image-count").textContent = images.length;
  $("empty-list").hidden = images.length !== 0;
  const list = $("image-list");
  const focusedControl = list.contains(document.activeElement) ? {
    imageId: document.activeElement.closest("[data-image-id]")?.dataset.imageId,
    selector: document.activeElement.classList.contains("image-discard") ? ".image-discard" : ".image-select",
  } : null;
  list.replaceChildren();
  for (const image of images) {
    const row = document.createElement("div");
    row.className = `image-item${image.id === selected ? " selected" : ""}`;
    row.dataset.imageId = image.id;
    const button = document.createElement("button");
    button.type = "button";
    button.className = "image-select";
    button.dataset.imageId = image.id;
    button.setAttribute("aria-current", String(image.id === selected));
    button.setAttribute("aria-label", image.id === selected ? `Editing ${image.name}` : `Edit ${image.name}`);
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
    if (image.id === selected) {
      const editing = document.createElement("span");
      editing.className = "editing-badge";
      editing.textContent = "Editing";
      text.append(editing);
    }
    button.append(thumb, text);
    button.addEventListener("click", async () => {
      if (selected === image.id) return;
      await flushPendingSettings();
      selected = image.id;
      render();
    });
    const discard = document.createElement("button");
    discard.type = "button";
    discard.className = "job-discard image-discard";
    discard.disabled = deletingImages.has(image.id);
    discard.setAttribute("aria-label", `Delete ${image.name}`);
    discard.title = `Delete ${image.name}`;
    discard.append(trashIcon());
    discard.addEventListener("click", () => deleteImage(image, discard));
    row.append(button, discard);
    list.append(row);
  }
  if (focusedControl?.imageId) {
    Array.from(list.querySelectorAll("[data-image-id]")).find((row) => row.dataset.imageId === focusedControl.imageId)?.querySelector(focusedControl.selector)?.focus();
  }
}

function render(options = {}) {
  renderImages();
  const image = images.find((item) => item.id === selected);
  $("remove-variant").disabled = !image || (image.variants?.length || 1) <= 1;
  $("settings").hidden = !image;
  $("empty-settings").hidden = !!image;
  if (!image) {
    renderVariantFiles();
    updateSettingsState();
    return;
  }
  const variant = currentVariant();
  if (!variant) return;
  if (!appliedSettings.has(variant.id)) appliedSettings.set(variant.id, canonicalSettings(variant.settings));
  selectedVariants.set(image.id, variant.id);
  image.selected_variant = variant.id;
  image.variant = variant;
  void loadThumbnail(image).catch((error) => {
    if (selected === image.id) message(`${image.name}: thumbnail unavailable: ${error.message}`);
  });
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
  if (!options.preserveSettings) loadSettings(variant.settings);
  else updateSettingsState();
  renderVariantFiles();
  const src = thumbnails.get(image.id);
  $("preview").hidden = !src;
  $("preview-fallback").hidden = !!src;
  $("preview-fallback").textContent = "Preview unavailable";
  if (src) {
    $("preview").src = src;
    $("preview").alt = `Preview of ${image.name}`;
    $("preview").classList.toggle("unoriented", !image.variant.auto_orient);
  } else {
    $("preview").removeAttribute("src");
    $("preview").alt = "";
  }
  renderAsciiPreview(image, variant);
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
        const activeVariantId = currentVariant()?.id;
        if (activeVariantId && (settingsApplyTimers.has(activeVariantId) ||
          settingsApplyPending.has(activeVariantId) || settingsApplyRunning.has(activeVariantId))) renderImages();
        else render();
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
  invert: "invert", use_stored_orientation: "use-stored-orientation",
  retry_without_color_profile: "retry-without-color-profile",
  detail_mode: "detail-mode", block_size: "block-size", font_size: "font-size",
  charset: "charset", characters: "characters", font_path: "font-path",
  page_size: "page-size", page_width: "page-width", page_height: "page-height",
  margin: "margin", leading_em: "leading-em", dpi: "dpi",
  verbose: "verbose",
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

function tonalTreatmentForSettings(settings) {
  if (settings.color_aware) {
    return settings.tone_map === "absolute" ? "match-source-colors" : "preserve-color-differences";
  }
  if (settings.tone_map === "absolute") {
    return settings.contrast === "1" ? "increase-contrast" : "preserve-brightness";
  }
  return "emphasize-detail";
}

function applyTonalTreatmentToSettings(settings, treatment) {
  const result = { ...settings };
  const choices = {
    "emphasize-detail": [false, "palette-range", "0"],
    "preserve-brightness": [false, "absolute", "0"],
    "increase-contrast": [false, "absolute", "1"],
    "preserve-color-differences": [true, "palette-range", "0"],
    "match-source-colors": [true, "absolute", "0"],
  };
  if (!choices[treatment]) throw fieldValidationError("Choose a valid tonal treatment.", "tonal-treatment");
  [result.color_aware, result.tone_map, result.contrast] = choices[treatment];
  return result;
}

function loadSettings(settings) {
  detailDefaultSequence++;
  detailDefaultPending = false;
  editedDetailFields.clear();
  populateFonts(settings.font_path);
  for (const [key, id] of Object.entries(settingsFields)) {
    const control = $(id);
    if (control.type === "checkbox") control.checked = settings[key];
    else control.value = settings[key] ?? "";
  }
  $("output-mode").value = settings.color_aware ? "color" : "mono";
  $("retry-without-color-profile").checked = Boolean(settings.retry_without_color_profile);
  $("use-stored-orientation").checked = Boolean(settings.use_stored_orientation);
  updateSettingsDisplay();
  $("tonal-treatment").value = tonalTreatmentForSettings(settings);
  document.querySelector(`input[name="orientation"][value="${settings.orientation_mode}"]`).checked = true;
  const variant = currentVariant();
  if (variant) appliedSettings.set(variant.id, canonicalSettings(settings));
  $("settings-error").hidden = true;
  updateSettingsDisplay();
  updateSettingsState();
}

async function initializeDetailField(mode) {
  const sequence = ++detailDefaultSequence;
  detailDefaultPending = false;
  const image = currentImage();
  const variant = currentVariant();
  if (!image || !variant || !["block", "font"].includes(mode)) return;
  const saved = canonicalSettings(variant.settings);
  const fieldId = mode === "block" ? "block-size" : "font-size";
  const field = $(fieldId);
  const key = mode === "block" ? "block_size" : "font_size";
  if (editedDetailFields.has(fieldId)) {
    applyCurrentForm(0);
    return;
  }
  if (saved?.detail_mode === mode) {
    field.value = saved[key] ?? "";
    applyCurrentForm(0);
    return;
  }
  field.value = "";
  if (mode === "block" && saved?.detail_mode === "automatic") field.value = "1";
  const initialValue = field.value;
  detailDefaultPending = true;
  updateSettingsState();
  try {
    const response = await request(
      `/api/images/${image.id}/variants/${variant.id}/detail-equivalents`,
    );
    const values = await response.json();
    if (sequence !== detailDefaultSequence || currentVariant()?.id !== variant.id ||
        $("detail-mode").value !== mode || field.value !== initialValue) return;
    field.value = values[key];
  } catch {
    // Leave the field empty when the saved settings cannot be resolved.
  } finally {
    if (sequence === detailDefaultSequence) {
      detailDefaultPending = false;
      if (currentVariant()?.id === variant.id) applyCurrentForm(0);
      else updateSettingsState();
    }
  }
}

function updateSettingsDisplay() {
  const color = $("output-mode").value === "color";
  const treatment = $("tonal-treatment").value;
  const previousTreatment = treatment;
  $("tonal-treatment").replaceChildren();
  const choices = color ? [
    ["preserve-color-differences", "Preserve color differences"],
    ["match-source-colors", "Match source colors"],
  ] : [
    ["emphasize-detail", "Emphasize detail"],
    ["preserve-brightness", "Preserve brightness"],
    ["increase-contrast", "Increase contrast"],
  ];
  for (const [value, label] of choices) {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = label;
    $("tonal-treatment").append(option);
  }
  const validPrevious = choices.some(([value]) => value === previousTreatment);
  $("tonal-treatment").value = validPrevious ? previousTreatment : (color ? "preserve-color-differences" : "emphasize-detail");
  const selectedTreatment = $("tonal-treatment").value;
  $("tone-help").textContent = color ?
    (selectedTreatment === "preserve-color-differences" ?
      "Lightens colors to accommodate the available character coverage." :
      "Matches source colors directly. Dark or saturated colors may lose distinction.") :
    (selectedTreatment === "emphasize-detail" ?
      "Spreads image brightness across the available characters." :
      selectedTreatment === "preserve-brightness" ?
        "Matches source brightness directly." :
        "Stretches the image brightness before matching it to available characters.");
  const variant = currentVariant();
  const previewState = variant ? asciiPreviewStates.get(variant.id) : null;
  $("color-profile-recovery").hidden = !(previewState?.metadata_error === "color-profile" || variant?.settings?.retry_without_color_profile);
  $("orientation-recovery").hidden = !(variant?.orientation_metadata_error || variant?.settings?.use_stored_orientation);
  $("block-field").hidden = $("detail-mode").value !== "block";
  $("font-size-field").hidden = $("detail-mode").value !== "font";
  $("characters-field").hidden = $("charset").value !== "custom";
  $("custom-page").hidden = $("page-size").value !== "custom";
  const image = images.find((item) => item.id === selected);
  if (!image) return;
  const useStored = $("use-stored-orientation").checked;
  const dimensions = useStored ? image.stored_dimensions : (image.oriented_dimensions || image.stored_dimensions);
  $("dimensions").textContent = `Effective image: ${dimensions[0]} × ${dimensions[1]} pixels`;
  $("preview").classList.toggle("unoriented", useStored);
  let orientation = document.querySelector('input[name="orientation"]:checked')?.value || "auto";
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
  const field = error.fieldId === "orientation" ?
    document.querySelector('input[name="orientation"]') : error.fieldId && $(error.fieldId);
  const panel = field?.closest('[role="tabpanel"]');
  if (panel) activateSettingsTab(panel.id.slice("panel-".length));
  $("settings-error").textContent = error.message;
  $("settings-error").hidden = false;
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
  let settings = {
    color_aware: $("output-mode").value === "color", invert: $("invert").checked,
    auto_orient: true, use_stored_orientation: $("use-stored-orientation").checked,
    color_managed: true, retry_without_color_profile: $("retry-without-color-profile").checked,
    tone_map: "palette-range", contrast: "0", detail_mode: mode,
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
    palette_cache: true, converter: currentVariant()?.settings?.converter || "", verbose: $("verbose").checked,
  };
  settings = applyTonalTreatmentToSettings(settings, $("tonal-treatment").value);
  if (charset === "custom" && (!settings.characters || [...settings.characters].some((c) => c.charCodeAt(0) < 32 || c.charCodeAt(0) > 126) ||
      new Set(settings.characters).size !== settings.characters.length)) throw fieldValidationError("Custom characters must be unique printable ASCII characters.", "characters");
    if (!settings.font_path) throw fieldValidationError("Choose a compatible local TrueType font.", "font-path");
  const dimensions = page === "Letter" ? [8.5, 11] : page === "A4" ? [210 / 25.4, 297 / 25.4] : [settings.page_width, settings.page_height];
    if (settings.margin * 2 >= Math.min(...dimensions)) throw fieldValidationError("Margins must leave usable space on the page.", "margin");
  return settings;
}

function clearSettingsErrors() {
  document.querySelectorAll("#settings-form [aria-invalid='true']").forEach((control) => {
    control.removeAttribute("aria-invalid");
  });
  $("settings-error").hidden = true;
}

function settingsErrorField(error) {
  if (error.fieldId) return error.fieldId;
  const text = String(error.message || "").toLowerCase();
  const fields = [
    ["block", "block-size"], ["font size|target font", "font-size"],
    ["character", "characters"], ["font", "font-path"],
    ["page width", "page-width"], ["page height", "page-height"],
    ["page size", "page-size"], ["margin", "margin"],
    ["line spacing|leading", "leading-em"], ["dpi|measurement", "dpi"],
    ["orientation", "orientation"], ["contrast|color-aware|tonal", "tonal-treatment"],
    ["color profile", "retry-without-color-profile"],
  ];
  return fields.find(([pattern]) => new RegExp(pattern).test(text))?.[1] || null;
}

function showSettingsError(error) {
  const fieldId = settingsErrorField(error);
  if (fieldId === "orientation") {
    document.querySelectorAll('input[name="orientation"]').forEach((radio) => radio.setAttribute("aria-invalid", "true"));
  } else if (fieldId) {
    const control = $(fieldId);
    if (control) control.setAttribute("aria-invalid", "true");
  }
  presentSettingsError({ message: error.message, fieldId });
}

function queueSettingsApply(image, variant, settings, delay = 350) {
  const variantId = variant.id;
  settingsApplyPending.set(variantId, {
    imageId: image.id, variantId, settings: canonicalSettings(settings),
  });
  const previous = settingsApplyTimers.get(variantId);
  if (previous) clearTimeout(previous);
  const timer = setTimeout(() => {
    settingsApplyTimers.delete(variantId);
    void flushSettingsUpdate(variantId);
  }, delay);
  settingsApplyTimers.set(variantId, timer);
  updateSettingsState();
}

async function flushSettingsUpdate(variantId) {
  const active = settingsApplyRunning.get(variantId);
  if (active) {
    await active;
    return flushSettingsUpdate(variantId);
  }
  const pending = settingsApplyPending.get(variantId);
  if (!pending) return;
  settingsApplyPending.delete(variantId);
  const work = (async () => {
    const response = await request(`/api/images/${pending.imageId}/variants/${variantId}/settings`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(pending.settings),
    });
    const updated = await response.json();
    const imageIndex = images.findIndex((item) => item.id === pending.imageId);
    if (imageIndex < 0) return;
    images[imageIndex] = updated;
    const appliedVariant = updated.variants?.find((item) => item.id === variantId);
    if (!appliedVariant) return;
    appliedSettings.set(variantId, canonicalSettings(appliedVariant.settings));
    clearSettingsErrors();
    if (selected === pending.imageId && currentVariant()?.id === variantId) {
      updateSettingsDisplay();
      updateSettingsState();
      renderImages();
    }
  })();
  settingsApplyRunning.set(variantId, work);
  try {
    await work;
  } catch (error) {
    if (!settingsApplyPending.has(variantId)) {
      if (selected === pending.imageId && currentVariant()?.id === variantId) {
        const lastValid = appliedSettings.get(variantId);
        if (lastValid) loadSettings(lastValid);
        showSettingsError(error);
      } else {
        message(`${currentImage()?.name || "Settings"}: ${error.message}`);
      }
    }
  } finally {
    settingsApplyRunning.delete(variantId);
    updateSettingsState();
  }
  if (settingsApplyPending.has(variantId)) return flushSettingsUpdate(variantId);
}

async function flushPendingSettings(onlyVariantId = null) {
  const variantIds = onlyVariantId ? [onlyVariantId] :
    [...new Set([...settingsApplyPending.keys(), ...settingsApplyRunning.keys()])];
  await Promise.all(variantIds.map(async (variantId) => {
    const timer = settingsApplyTimers.get(variantId);
    if (timer) clearTimeout(timer);
    settingsApplyTimers.delete(variantId);
    await flushSettingsUpdate(variantId);
  }));
}

function applyCurrentForm(delay = 350) {
  const image = currentImage();
  const variant = currentVariant();
  if (!image || !variant) return false;
  try {
    clearSettingsErrors();
    const settings = readSettings();
    const previewState = asciiPreviewStates.get(variant.id);
    const settingsKey = previewSettingsKey(settings);
    if (previewState?.requestSettingsKey && previewState.requestSettingsKey !== settingsKey) {
      ++asciiPreviewSequence;
    }
    if (previewState?.settingsKey && previewState.settingsKey !== settingsKey) {
      previewState.status = "stale";
    }
    if (!settingsApplyPending.has(variant.id) && !settingsApplyRunning.has(variant.id) &&
        JSON.stringify(canonicalSettings(variant.settings)) === JSON.stringify(settings)) {
      updateSettingsState();
      return true;
    }
    queueSettingsApply(image, variant, settings, delay);
    return true;
  } catch (error) {
    const field = error.fieldId && $(error.fieldId);
    field?.setAttribute("aria-invalid", "true");
    settingsApplyPending.delete(variant.id);
    const timer = settingsApplyTimers.get(variant.id);
    if (timer) clearTimeout(timer);
    settingsApplyTimers.delete(variant.id);
    showSettingsError(error);
    updateSettingsState();
    return false;
  }
}

async function variantAction(action, extra = {}) {
  const image = currentImage();
  const variant = currentVariant();
  if (!image || !variant) return;
  await flushPendingSettings(variant.id);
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
  render(action === "rename" ? { preserveSettings: true } : {});
  message(`Variant ${action}d.`, true);
}

async function addVariant() {
  const image = currentImage();
  if (!image) return;
  await flushPendingSettings(currentVariant()?.id);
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
            const folder = await chooseLocalFolder();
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

async function chooseLocalFolder() {
  const response = await request("/api/folders/choose", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  });
  const data = await response.json();
  return data.canceled ? null : data.folder;
}

async function setBatchDestination(mode, folder) {
  const requestId = ++destinationRequestSequence;
  const payload = { mode };
  if (mode === "folder" && folder) payload.folder = folder;
  try {
    const response = await request("/api/destination", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json();
    if (requestId !== destinationRequestSequence) return data;
    savedBatchDestination = { mode: data.mode, folder: data.folder || null };
    clearPersistentError("batch-destination");
    clearPersistentError("folder-selection");
    syncBatchDestinationControls(savedBatchDestination);
    renderVariantFiles();
    message("Batch destination updated.", true);
    return data;
  } catch (error) {
    if (requestId !== destinationRequestSequence) return null;
    syncBatchDestinationControls(savedBatchDestination);
    persistentError("batch-destination", `Unable to update batch destination: ${error.message}`);
    throw error;
  }
}

function syncBatchDestinationControls(destination) {
  const radio = document.querySelector(`input[name="batch-destination"][value="${destination.mode}"]`);
  if (radio) radio.checked = true;
  $("choose-folder").hidden = destination.mode !== "folder";
  $("batch-destination-info").textContent = destination.mode === "folder" && destination.folder ?
    `Destination folder: ${destination.folder}` : "Browser delivery";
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
    $("collision-status").textContent = "";
    message(error.message);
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
      updateSettingsState();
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
$("settings-form").addEventListener("submit", (event) => {
  event.preventDefault();
  applyCurrentForm(0);
});
$("settings-form").addEventListener("input", (event) => {
  if (event.target.id === "font-file") return;
  if (event.target.tagName === "SELECT" || event.target.type === "checkbox" || event.target.type === "radio") return;
  if (["block-size", "font-size"].includes(event.target.id)) {
    editedDetailFields.add(event.target.id);
  }
  if (detailDefaultPending && ["block-size", "font-size"].includes(event.target.id)) {
    detailDefaultSequence++;
    detailDefaultPending = false;
  }
  updateSettingsDisplay();
  applyCurrentForm(350);
});
$("settings-form").addEventListener("change", (event) => {
  if (event.target.id === "font-file") return;
  updateSettingsDisplay();
  if (event.target.id === "detail-mode") {
    initializeDetailField(event.target.value);
    if (event.target.value === "automatic") applyCurrentForm(0);
    return;
  }
  applyCurrentForm(0);
});
$("font-file").addEventListener("change", uploadFont);
async function generateCurrentPreview() {
  const image = currentImage();
  const variant = currentVariant();
  if (!image || !variant || !applyCurrentForm(0)) return;
  await flushPendingSettings(variant.id);
  const updatedImage = currentImage();
  const updatedVariant = currentVariant();
  if (updatedImage && updatedVariant && updatedVariant.id === variant.id) {
    requestAsciiPreview(updatedImage, updatedVariant);
  }
}
$("ascii-preview-generate").addEventListener("click", generateCurrentPreview);
$("variant-select").addEventListener("change", async (event) => {
  const image = currentImage();
  if (!image) {
    event.target.value = currentVariant()?.id || "";
    return;
  }
  const previousVariantId = currentVariant()?.id || "";
  await flushPendingSettings(previousVariantId);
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
    selectedVariants.set(image.id, previousVariantId);
    event.target.value = previousVariantId;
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
for (const radio of document.querySelectorAll('input[name="batch-destination"]')) {
  radio.addEventListener("change", async () => {
    if (radio.value === "browser") {
      try { await setBatchDestination("browser"); }
      catch (_) { /* The keyed error remains; the controls reflect saved state. */ }
    } else {
      $("choose-folder").hidden = false;
    }
  });
}
$("choose-folder").addEventListener("click", async () => {
  try {
    const folder = await chooseLocalFolder();
    if (!folder) {
      clearPersistentError("folder-selection");
      syncBatchDestinationControls(savedBatchDestination);
      return;
    }
    await setBatchDestination("folder", folder);
  } catch (error) {
    syncBatchDestinationControls(savedBatchDestination);
    persistentError("folder-selection", error.message);
  }
});
$("check-collisions").addEventListener("click", checkCollisions);
let jobPoll = null;
let pdfPreviewUrl = null;
let pdfPreviewSequence = 0;
let pdfPreviewJobId = null;

async function downloadFile(path, filename) {
  const response = await request(path);
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}

function renderJobs(jobs) {
  const container = $("job-status");
  container.replaceChildren();
  let browserCompleted = 0;
  for (const job of jobs) {
    const localDestination = job.destination?.mode === "folder";
    if (job.status === "completed" && !localDestination) browserCompleted++;
    const row = document.createElement("div");
    row.className = `job-row ${job.status}`;
    const details = document.createElement("div");
    details.className = "job-details";
    const title = document.createElement("strong");
    title.textContent = `${job.filename} — ${job.status}`;
    details.append(title);
    const destination = document.createElement("p");
    destination.className = "muted job-destination";
    destination.textContent = localDestination ?
      `Destination: ${job.destination.folder}` : "Destination: Browser";
    details.append(destination);
    if (job.message) {
      const message = document.createElement("p");
      message.className = "muted";
      message.textContent = job.message;
      details.append(message);
    }
    row.append(details);
    const actions = document.createElement("div");
    actions.className = "job-row-actions";
    if (job.status === "completed") {
      if (!localDestination) {
        const preview = document.createElement("button");
        preview.type = "button";
        preview.className = "secondary";
        preview.textContent = "Preview";
        preview.addEventListener("click", async () => {
          const sequence = ++pdfPreviewSequence;
          try {
            const response = await request(`/api/jobs/${job.id}/preview`);
            const blob = await response.blob();
            if (sequence !== pdfPreviewSequence) return;
            const url = URL.createObjectURL(blob);
            $("pdf-preview").src = url;
            if (pdfPreviewUrl) URL.revokeObjectURL(pdfPreviewUrl);
            pdfPreviewUrl = url;
            pdfPreviewJobId = job.id;
            $("pdf-preview-section").hidden = false;
            $("pdf-preview-section").scrollIntoView({ behavior: "smooth" });
          } catch (error) {
            if (sequence === pdfPreviewSequence) message(`Unable to preview PDF: ${error.message}`);
          }
        });
        const download = document.createElement("button");
        download.type = "button";
        download.className = "secondary";
        download.textContent = "Download";
        download.addEventListener("click", async () => {
          try { await downloadFile(`/api/jobs/${job.id}/download`, job.filename); }
          catch (error) { message(`Unable to download PDF: ${error.message}`); }
        });
        actions.append(preview, download);
      }
      const discard = document.createElement("button");
      discard.type = "button";
      discard.className = "job-discard";
      discard.setAttribute("aria-label", `Discard ${job.filename}`);
      discard.title = localDestination ? "Remove job; keep local PDF" : "Delete session PDF and remove job";
      discard.append(trashIcon());
      discard.addEventListener("click", async () => {
        const confirmation = localDestination ?
          `Remove ${job.filename} from this list? The PDF will remain in ${job.destination.folder}.` :
          `Delete the session copy of ${job.filename} and remove this completed job?`;
        if (!confirm(confirmation)) return;
        try {
          await request(`/api/jobs/${job.id}`, { method: "DELETE" });
          if (pdfPreviewJobId === job.id) {
            ++pdfPreviewSequence;
            $("pdf-preview").removeAttribute("src");
            $("pdf-preview-section").hidden = true;
            if (pdfPreviewUrl) URL.revokeObjectURL(pdfPreviewUrl);
            pdfPreviewUrl = null;
            pdfPreviewJobId = null;
          }
          await pollJobs();
        } catch (error) {
          message(`Unable to discard completed job: ${error.message}`);
        }
      });
      actions.append(discard);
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
      actions.append(cancel);
    }
    if (actions.childElementCount) row.append(actions);
    container.append(row);
  }
  $("download-zip").disabled = browserCompleted === 0;
  $("cancel-all").disabled = !jobs.some((job) => ["queued", "running"].includes(job.status));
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
        message("Choose replace, rename, or skip.");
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
$("download-zip").addEventListener("click", async () => {
  try { await downloadFile("/api/jobs.zip", "ascii-art-pdfs.zip"); }
  catch (error) { message(`Unable to download ZIP: ${error.message}`); }
});
$("close-session").addEventListener("click", async () => {
  try {
    await flushPendingSettings();
    await request("/api/shutdown", { method: "POST", body: "" });
    $("close-session").disabled = true;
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
    const destination = await (await request("/api/destination")).json();
    savedBatchDestination = { mode: destination.mode, folder: destination.folder || null };
    syncBatchDestinationControls(savedBatchDestination);
    fonts = await (await request("/api/fonts")).json();
    const response = await request("/api/images");
    for (const image of await response.json()) {
      images.push(image);
      try { await loadThumbnail(image); }
      catch (error) { message(`${image.name}: thumbnail unavailable: ${error.message}`); }
    }
    selected = images[0]?.id || null;
    render();
    await pollJobs();
  } catch (error) {
    message(`Unable to connect to the local session: ${error.message}`);
  }
}
restore();
