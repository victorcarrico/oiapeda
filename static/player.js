// The player page. It runs on the host computer and actually plays the songs.
// The server decides what should be playing; this page just follows it.

let state = null; // the latest state from the server
let player = null; // the YouTube player, once the host has pressed Start
let ready = false;
let started = false;
let loaded = 0; // number of the song the YouTube player is holding
let failures = 0; // songs in a row that would not play
let reported = null; // the last paused/playing status told to the server
let stallTimer;
let shownUrl = "";

// Fetch YouTube's player script straight away so it is ready when Start is pressed.
const youtube = new Promise((resolve, reject) => {
  window.onYouTubeIframeAPIReady = resolve;
  document.head.append(h("script", { src: "https://www.youtube.com/iframe_api", onerror: reject }));
});
youtube.catch(() => notice(T.noYouTube));

$("#start").addEventListener("click", async () => {
  started = true;
  draw();
  try {
    await youtube;
  } catch {
    return;
  }
  player = new YT.Player("video", {
    width: "100%",
    height: "100%",
    playerVars: { rel: 0, playsinline: 1 },
    events: {
      onReady: () => {
        ready = true;
        sync();
      },
      onStateChange: changed,
      onError: failed,
    },
  });
  tell("start");
});

const tell = (action, body) => api("POST", "/api/player/" + action, body).catch((error) => notice(describe(error)));

// Make the YouTube player follow the server.
function sync() {
  if (!ready || !state) return;
  const now = state.now;
  if (!now) {
    if (loaded) player.stopVideo();
    loaded = 0;
  } else if (now.seq !== loaded) {
    loaded = now.seq;
    player.loadVideoById(now.id);
    clearTimeout(stallTimer);
    stallTimer = setTimeout(() => [-1, 5].includes(player.getPlayerState()) && notice(T.blocked), 8000);
  }
}

// Tell the server the current song is over (or failed, or the host skipped it).
// It answers by changing the state, which arrives through sync().
function next(extra = {}) {
  const number = loaded;
  if (!number) return;
  api("POST", "/api/player/next", { seq: number, ...extra }).catch(() =>
    setTimeout(() => loaded === number && next(extra), 3000),
  );
}

function changed(event) {
  const is = YT.PlayerState;
  if (event.data === is.ENDED) next();
  if (event.data === is.PLAYING) {
    failures = 0;
    notice("");
    report(false);
  }
  if (event.data === is.PAUSED) report(true);
}

function report(paused) {
  if (paused === reported) return;
  reported = paused;
  tell("status", { paused });
}

// YouTube refused to play the song: skip it, unless everything is failing.
function failed(event) {
  const number = loaded;
  failures += 1;
  if (failures >= 3) {
    return notice(T.manyFailures(event.data), T.retry, () => {
      failures = 0;
      notice("");
      if (state.now) player.loadVideoById(state.now.id);
    });
  }
  notice(T.cannotPlay(state.now ? state.now.title : ""));
  setTimeout(() => loaded === number && next({ error: event.data }), 2000);
}

// Safety net: if the "song ended" event was missed, notice that the player is sitting at the end.
setInterval(() => ready && loaded && player.getPlayerState() === YT.PlayerState.ENDED && next(), 5000);

function notice(text, buttonText, action) {
  $("#notice").hidden = !text;
  $("#notice-text").textContent = text;
  const button = $("#notice-button");
  button.hidden = !buttonText;
  button.textContent = buttonText || "";
  button.onclick = action || null;
}

$("#toggle").addEventListener("click", () => {
  if (!ready) return;
  if (player.getPlayerState() === YT.PlayerState.PLAYING) player.pauseVideo();
  else player.playVideo();
});
$("#skip").addEventListener("click", () => next());
$("#forget").addEventListener("click", () => next({ no_auto: true }));

function draw() {
  const now = state && state.now;
  $("#cover").hidden = started && !!now;
  $("#start").hidden = started;
  $("#cover-text").textContent = started ? T.waiting : T.startHint;

  $("#label").textContent = !now ? "" : !started ? T.firstUp : state.paused ? T.paused : T.nowPlaying;
  $("#label").classList.toggle("live", !!now && started && !state.paused);
  $("#title").textContent = now ? now.title : "";
  $("#meta").textContent = now ? dots(now.channel, now.auto ? T.autoDj : now.by && T.addedBy(now.by)) : "";
  $("#toggle").textContent = state && state.paused ? T.play : T.pause;
  for (const button of [$("#toggle"), $("#skip"), $("#forget")]) button.disabled = !started || !now;
  if (!state) return;

  const queue = state.queue;
  const rows = queue.slice(0, 8).map((track) => row(track, h("span", { class: "tally" }, `▲ ${track.votes}`)));
  if (!queue.length) rows.push(h("li", { class: "empty" }, T.emptyQueue));
  if (queue.length > 8) rows.push(h("li", { class: "empty" }, `+ ${queue.length - 8}`));
  $("#queue").replaceChildren(...rows);
  $("#foot").textContent = T.listeners(state.listeners);

  if (state.join_url && state.join_url !== shownUrl) {
    shownUrl = state.join_url;
    const code = qrcode(0, "M");
    code.addData(shownUrl);
    code.make();
    // margin is in drawing units: 16 is four modules, the quiet border scanners expect
    $("#qr").innerHTML = code.createSvgTag({ cellSize: 4, margin: 16, scalable: true });
    $("#url").textContent = shownUrl.replace(/^https?:\/\//, "");
  }
}

draw();
listen(
  "player",
  (fresh) => {
    state = fresh;
    draw();
    sync();
  },
  () => {},
);
