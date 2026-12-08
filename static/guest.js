// The guest page: search, add, vote, ask to skip.

let state = null; // the latest state from the server
let found = null; // search results, or null when there is no search
let searching = false;
let searchNumber = 0;
let online = true;

const nameBox = $("#name");
const searchBox = $("#search");

// ---- your name ------------------------------------------------------------

try {
  nameBox.value = localStorage.getItem("oiapeda-name") || "";
} catch {}
nameBox.addEventListener("input", () => {
  try {
    localStorage.setItem("oiapeda-name", nameBox.value);
  } catch {}
});

// ---- actions --------------------------------------------------------------

const attempt = (promise) => promise.catch((error) => toast(describe(error)));

const toggleVote = (track) => attempt(api(track.voted ? "DELETE" : "POST", `/api/tracks/${track.id}/vote`));

const requestSkip = (track) => attempt(api("POST", "/api/skip", { seq: track.seq }));

// Adding a song that is already queued or playing counts as a vote for it.
async function add(track, queued) {
  try {
    await api("POST", "/api/tracks", { id: track.id, name: nameBox.value });
  } catch (error) {
    return toast(describe(error));
  }
  toast(queued ? T.voted : T.added);
  searchBox.value = "";
  search();
}

// ---- search ---------------------------------------------------------------

let typing;
searchBox.addEventListener("input", () => {
  clearTimeout(typing);
  typing = setTimeout(search, 350);
});
$("#find").addEventListener("submit", (event) => {
  event.preventDefault();
  clearTimeout(typing);
  search();
  searchBox.blur(); // put the phone keyboard away so the results are visible
});

async function search() {
  const text = searchBox.value.trim();
  const mine = ++searchNumber;
  if (text.length < 2) {
    found = null;
    searching = false;
    return drawResults();
  }
  searching = true;
  drawResults();
  let results = [];
  try {
    results = (await api("GET", "/api/search?q=" + encodeURIComponent(text))).results;
  } catch (error) {
    if (mine === searchNumber) toast(describe(error));
  }
  if (mine !== searchNumber) return; // a newer search has taken over
  found = results;
  searching = false;
  drawResults();
}

// ---- drawing --------------------------------------------------------------

function draw() {
  drawNow();
  drawQueue();
  drawResults();
  $("#foot").textContent = online ? T.listeners(state.listeners) : T.reconnecting;
}

function drawNow() {
  const now = state.now;
  const box = $("#now");
  box.classList.toggle("idle", !now);
  if (!now) return box.replaceChildren(h("p", { class: "empty" }, T.nothingPlaying));

  const progress = now.needed > 1 && T.skipProgress(now.skips, now.needed);
  const status = !state.player ? T.playerOffline : state.paused ? T.paused : T.nowPlaying;
  box.replaceChildren(
    h("img", { class: "art", src: thumbnail(now.id), alt: "" }),
    h(
      "div",
      { class: "info" },
      h("div", { class: "label" + (state.player && !state.paused ? " live" : "") }, status),
      h("div", { class: "title" }, now.title),
      h("div", { class: "meta" }, dots(now.channel, now.auto ? T.autoDj : now.by && T.addedBy(now.by))),
    ),
    h(
      "div",
      { class: "actions" },
      h(
        "button",
        { class: "pill" + (now.voted ? " on" : ""), "aria-pressed": String(now.voted), onclick: () => toggleVote(now) },
        `▲ ${T.keep}`,
        h("span", { class: "count" }, String(now.votes)),
      ),
      h(
        "button",
        { class: "pill", disabled: now.skipped, onclick: () => requestSkip(now) },
        dots(now.skipped ? T.skipRequested : T.skip, progress),
      ),
    ),
  );
}

function drawQueue() {
  const list = $("#queue");
  if (!state.queue.length) return list.replaceChildren(h("li", { class: "empty" }, T.emptyQueue));
  list.replaceChildren(
    ...state.queue.map((track) =>
      row(
        track,
        h(
          "button",
          {
            class: "pill vote" + (track.voted ? " on" : ""),
            "aria-pressed": String(track.voted),
            "aria-label": T.votes(track.votes),
            onclick: () => toggleVote(track),
          },
          "▲",
          h("span", { class: "count" }, String(track.votes)),
        ),
      ),
    ),
  );
}

function drawResults() {
  const list = $("#results");
  list.hidden = !searching && found === null;
  if (list.hidden) return list.replaceChildren();
  if (searching && !found) return list.replaceChildren(h("li", { class: "empty" }, T.searching));
  if (!found.length) return list.replaceChildren(h("li", { class: "empty" }, T.noResults));

  // A result that is already queued or playing gets a vote button instead.
  const active = new Map();
  if (state) for (const track of [state.now, ...state.queue]) if (track) active.set(track.id, track);
  list.replaceChildren(
    ...found.map((track) => {
      const queued = active.get(track.id);
      let button;
      if (track.too_long) button = h("button", { class: "pill", disabled: true }, T.tooLong);
      else if (queued && queued.voted) button = h("button", { class: "pill on", disabled: true }, T.inQueue);
      else button = h("button", { class: "pill go", onclick: () => add(track, queued) }, queued ? T.vote : T.add);
      return row(track, button);
    }),
  );
}

listen(
  "guest",
  (fresh) => {
    state = fresh;
    draw();
  },
  (up) => {
    online = up;
    if (state) draw();
  },
);
