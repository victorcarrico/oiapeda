# oiapeda

A tiny jukebox for your home Wi-Fi.

One computer is connected to the speaker and plays the music. Everyone else
opens a page on their phone, searches YouTube, adds songs and votes on what
plays next. Nobody logs in, the host included.

It is one Python file and a plain web page. There is nothing to install: no
packages, no build step, no database, no cloud account, no API key.

<table>
<tr>
<td align="center" width="70%">
<img src="https://github.com/user-attachments/assets/40a138b6-e906-423c-a917-d114ffb1c8ca" alt="Player page, showing the now-playing song, the queue and the QR code" width="100%">
<br><sub>Player, on the computer by the speaker</sub>
</td>
<td align="center" width="30%">
<img src="https://github.com/user-attachments/assets/5109034c-81e6-429c-8cba-4ddf7acbf7a1" alt="Guest page on a phone, showing search and the queue" width="100%">
<br><sub>Guest page, on a phone</sub>
</td>
</tr>
</table>

## Start it

On the computer connected to the speaker:

```bash
git clone https://github.com/victorcarrico/oiapeda.git
cd oiapeda
python3 oiapeda.py
```

1. The player page opens in your browser at `http://localhost:8080/player`.
   Click **Start the jukebox** once (browsers only play sound after a click).
2. The page shows a QR code. Guests on the same Wi-Fi scan it and land on the
   guest page.
3. Guests search, add and vote. Leave the player tab open.

Any Python from 3.8 on works. Use Chrome or another Chromium browser for the
player page; see [Troubleshooting](#troubleshooting) for Firefox.

## How it behaves

- **Adding** a song counts as your vote for it. Adding a song that is already
  queued or playing is a vote for it.
- **The queue** is ordered by votes, then by who was first. You can take your
  vote back, and a song with no votes left leaves the queue.
- **Skipping** needs one more request than the song has votes. Asking to skip
  takes your own vote back, so whoever added a song can always skip it alone.
  The number needed never exceeds the number of guests around, so votes left by
  people who went home cannot make a song unskippable. A guest counts as around
  while their page is open and for 10 minutes after, because a locked phone
  drops its connection while its owner is still in the room.
- **Auto-DJ** takes over when the queue is empty: it plays songs from the
  history at random, and none repeats until all have had a turn. One skip
  request is enough to skip an Auto-DJ pick.
- **Nicknames** are optional and only shown next to the songs you add.
- **The host** is whoever sits at the computer running it. Play, pause, skip
  and "skip and never auto-play" are on the player page, and the server only
  accepts them from that computer.

Guests are told apart by a random id kept in their browser. That is enough for
friends at home and nothing more: it is not a security feature. Anyone on the
Wi-Fi can add songs, so run it on a network you trust.

## Options

```text
python3 oiapeda.py [options]

--port 8080          port to listen on
--max-minutes 10     longest song allowed; 0 for no limit
--max-per-person 0   songs one guest may have waiting; 0 for no limit
--no-auto-dj         stay silent when the queue runs out
--no-browser         do not open the player page
--url URL            address to show in the QR code, if the detected one is wrong
--bind 0.0.0.0       address to listen on
--data data.json     file that keeps the queue and the history
--verbose            log every request
```

The queue and the history live in `data.json`, next to the script. Delete the
file to start from nothing. It is plain JSON, so you can also edit it by hand
while the jukebox is stopped.

## Search

Search needs no key. The server asks YouTube the same way the YouTube website
does, which is unofficial and could stop working one day. Two things still work
if it does:

- **Paste a link.** Any YouTube link in the search box finds that one video.
  This uses YouTube's official oEmbed service.
- **Use the official API.** Create a YouTube Data API key and start with
  `YOUTUBE_API_KEY=... python3 oiapeda.py`. The free quota is about 100
  searches a day. This path is covered by tests on recorded answers, but it has
  not been run against the live API.

Songs are checked when they are added: videos whose owner does not allow
embedding are refused. If one slips through and fails on the player, it is
skipped, never queued again, and kept out of Auto-DJ.

## Troubleshooting

- **Phones cannot open the page.** They must be on the same Wi-Fi as the host
  computer. If the firewall is on, allow the port once:
  `sudo ufw allow 8080/tcp`. Some guest Wi-Fi networks stop devices from
  reaching each other; use the main network.
- **The QR code shows the wrong address.** Start with `--url http://<address>:8080`.
- **Nothing plays after Start.** Press play on the video once. In Firefox,
  allow audio and video autoplay for `localhost` in the site permissions.
- **Ads.** YouTube can show ads in embedded videos. They do not appear when
  the browser is signed in to YouTube Premium or blocks ads.
- **The music stops when the laptop sleeps.** Set it not to sleep while it
  hosts, and keep the player tab open.
- **A song keeps coming back in Auto-DJ.** On the player page, use
  **Skip and never auto-play** while it plays.

## What is in here

```text
oiapeda.py         the server: queue rules, YouTube lookups, HTTP
static/index.html  guest page
static/player.html player page, only served to the host computer
static/guest.js    guest page behaviour
static/player.js   drives the YouTube player
static/common.js   shared by both pages
static/strings.js  every word the pages show; translate this file to change the language
static/style.css
static/qrcode.js   QR code generator by Kazuhiko Arase, unmodified (MIT, see qrcode-LICENSE.txt)
tests/             python3 -m unittest
```

The pages stay in step through one long-lived connection each (server-sent
events): whenever anything changes, the server sends every page the whole
state again.

## Tests

```bash
python3 -m unittest
```

They cover the queue rules, the YouTube parsing and the HTTP layer, with
YouTube replaced by fixed answers so they run offline.

## Credits

Inspired by [hub.rocks](https://github.com/vintasoftware/hub.rocks) by Vinta
Software, which did this for an office with Django, Angular and a few hosted
services. This is a from-scratch rewrite for a living room.

## License

MIT, see [LICENSE](LICENSE).
