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
let selected = null;

function message(text, info = false) {
  const entry = document.createElement("p");
  entry.className = info ? "message info" : "message";
  entry.textContent = text;
  $("messages").append(entry);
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

function render() {
  $("image-count").textContent = images.length;
  $("empty-list").hidden = images.length !== 0;
  const list = $("image-list");
  const focusedImage = list.contains(document.activeElement) ? document.activeElement.dataset.imageId : null;
  list.replaceChildren();
  for (const image of images) {
    const button = document.createElement("button");
    button.type = "button";
    button.dataset.imageId = image.id;
    button.className = `image-item${image.id === selected ? " selected" : ""}`;
    button.setAttribute("aria-pressed", String(image.id === selected));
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
    detail.textContent = "Original variant · Not generated";
    text.append(name, detail);
    button.append(thumb, text);
    button.addEventListener("click", () => { selected = image.id; render(); });
    list.append(button);
  }
  if (focusedImage) {
    Array.from(list.children).find((button) => button.dataset.imageId === focusedImage)?.focus();
  }
  const image = images.find((item) => item.id === selected);
  $("settings").hidden = !image;
  $("empty-settings").hidden = !!image;
  if (!image) return;
  $("selected-name").textContent = image.name;
  $("dimensions").textContent = `Effective image: ${image.effective_dimensions[0]} × ${image.effective_dimensions[1]} pixels`;
  $("auto-orient").checked = image.variant.auto_orient;
  document.querySelector(`input[name="orientation"][value="${image.variant.orientation_mode}"]`).checked = true;
  $("effective-orientation").textContent = image.variant.page_orientation;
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
  for (const file of files) {
    try {
      if (file.size > 50 * 1024 * 1024) throw new Error("File exceeds the 50 MiB limit.");
      const response = await request("/api/images", {
        method: "POST", headers: { "Content-Type": "application/octet-stream", "X-File-Name": encodeURIComponent(file.name) },
        body: file,
      });
      const image = await response.json();
      images.push(image);
      selected = image.id;
      try {
        await loadThumbnail(image);
      } catch (error) {
        message(`${image.name}: thumbnail unavailable: ${error.message}`);
      }
      render();
      message(`Added ${image.name}.`, true);
    } catch (error) {
      message(`${file.name}: ${error.message}`);
    }
  }
}

async function updateOrientation() {
  const image = images.find((item) => item.id === selected);
  if (!image) return;
  const controls = document.querySelectorAll("#settings input");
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
  } catch (error) {
    message(`${image.name}: ${error.message}`);
  } finally {
    controls.forEach((control) => { control.disabled = false; });
    render();
  }
}

$("file-picker").addEventListener("change", (event) => {
  addFiles(Array.from(event.target.files));
  event.target.value = "";
});
const drop = $("drop-zone");
for (const eventName of ["dragenter", "dragover"]) {
  drop.addEventListener(eventName, (event) => { event.preventDefault(); drop.classList.add("dragging"); });
}
for (const eventName of ["dragleave", "drop"]) {
  drop.addEventListener(eventName, (event) => { event.preventDefault(); drop.classList.remove("dragging"); });
}
drop.addEventListener("drop", (event) => addFiles(Array.from(event.dataTransfer.files)));
$("auto-orient").addEventListener("change", updateOrientation);
document.querySelectorAll('input[name="orientation"]').forEach((input) => input.addEventListener("change", updateOrientation));
$("close-session").addEventListener("click", async () => {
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
