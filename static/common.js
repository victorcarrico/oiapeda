// Shared by the guest page and the player page.

const $ = (selector) => document.querySelector(selector);

// Who you are: a random id kept in this browser. There are no accounts.
const token = (() => {
  const make = () =>
    Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) => byte.toString(16).padStart(2, "0")).join("");
  try {
    let saved = localStorage.getItem("oiapeda-token");
    if (!saved) localStorage.setItem("oiapeda-token", (saved = make()));
    return saved;
  } catch {
    return make(); // storage is blocked (private mode): be someone new on each visit
  }
})();

// Call the server. On refusal it throws an Error whose message is the server's code.
async function api(method, path, body) {
  let response;
  try {
    response = await fetch(path, {
      method,
      headers: { "X-Token": token, "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new Error("offline");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || "server");
  return data;
}

const describe = (error) => T.errors[error.message] || T.errors.server;

// Keep a live connection open. `onState` gets the whole state every time
// anything changes; `onOnline` hears whether the connection is up.
function listen(role, onState, onOnline) {
  let source;
  let heard = 0;
  const open = () => {
    if (source) source.close();
    heard = Date.now();
    source = new EventSource(`/api/events?role=${role}&token=${token}`);
    source.onmessage = (event) => {
      heard = Date.now();
      onOnline(true);
      onState(JSON.parse(event.data));
    };
    source.addEventListener("ping", () => (heard = Date.now()));
    source.onerror = () => onOnline(false);
  };
  open();
  // The server says something at least every 15 seconds. A phone that slept can
  // be left holding a dead connection, so reopen it when the line goes quiet.
  setInterval(() => Date.now() - heard > 40000 && open(), 5000);
  document.addEventListener("visibilitychange", () => !document.hidden && Date.now() - heard > 20000 && open());
}

// Build an element. Text is always inserted as text, never as HTML.
function h(tag, attributes = {}, ...children) {
  const element = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes)) {
    if (name.startsWith("on")) element.addEventListener(name.slice(2), value);
    else if (value === true) element.setAttribute(name, "");
    else if (value !== false && value != null) element.setAttribute(name, value);
  }
  element.append(...children.flat().filter((child) => child != null && child !== false && child !== ""));
  return element;
}

// 249 -> "4:09"
function clock(seconds) {
  if (!seconds) return "";
  const pad = (number) => String(number).padStart(2, "0");
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  return (hours ? `${hours}:${pad(minutes)}` : `${minutes}`) + `:${pad(seconds % 60)}`;
}

const thumbnail = (id) => `https://i.ytimg.com/vi/${id}/mqdefault.jpg`;

const dots = (...parts) => parts.filter(Boolean).join(" · ");

// One song in a list: picture, title, details, and whatever goes on the right.
function row(track, ...extra) {
  return h(
    "li",
    { class: "row" },
    h("img", { class: "art", src: thumbnail(track.id), alt: "", loading: "lazy" }),
    h(
      "div",
      { class: "info" },
      h("div", { class: "title" }, track.title),
      h("div", { class: "meta" }, dots(track.channel, clock(track.duration), track.by)),
    ),
    ...extra,
  );
}

let toastTimer;
function toast(text) {
  const box = $("#toast");
  box.textContent = text;
  box.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => box.classList.remove("show"), 3500);
}

// Fill in the fixed text of the page from strings.js.
for (const element of document.querySelectorAll("[data-t]")) element.textContent = T[element.dataset.t];
for (const element of document.querySelectorAll("[data-t-placeholder]")) {
  element.placeholder = T[element.dataset.tPlaceholder];
  element.setAttribute("aria-label", T[element.dataset.tPlaceholder]);
}
