"""Tests for the queue rules, the YouTube parsing and the HTTP layer.

Run from the project folder:

    python3 -m unittest
"""

import http.client
import json
import random
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import oiapeda
from oiapeda import App, Jukebox, Refused, Server

ANA, BIA, CAIO, DUDA = "token-ana", "token-bia", "token-caio", "token-duda"


def song(number, **extra):
    return dict({"id": f"vid{number:08d}", "title": f"Song {number}", "channel": "Band", "duration": 200}, **extra)


def jukebox(**options):
    box = Jukebox(rng=random.Random(7), **options)
    box.at = 1000.0
    box.time = lambda: box.at
    return box


def here(box, *tokens):
    for token in tokens:
        box.join(token)


def titles(box):
    return [track["title"] for track in box.queue()]


class QueueRules(unittest.TestCase):
    def test_first_song_starts_playing(self):
        box = jukebox()
        box.add(ANA, song(1), "Ana")
        state = box.snapshot(ANA)
        self.assertEqual(state["now"]["title"], "Song 1")
        self.assertEqual(state["now"]["by"], "Ana")
        self.assertEqual(state["now"]["seq"], 1)
        self.assertFalse(state["now"]["auto"])
        self.assertEqual(state["queue"], [])

    def test_most_votes_first_then_oldest(self):
        box = jukebox()
        box.add(ANA, song(1))  # playing
        box.add(ANA, song(2))
        box.add(ANA, song(3))
        box.add(ANA, song(4))
        self.assertEqual(titles(box), ["Song 2", "Song 3", "Song 4"])
        box.vote(BIA, song(4)["id"])
        self.assertEqual(titles(box), ["Song 4", "Song 2", "Song 3"])
        box.vote(BIA, song(3)["id"])
        self.assertEqual(titles(box), ["Song 3", "Song 4", "Song 2"])

    def test_adding_a_queued_song_is_a_vote(self):
        box = jukebox()
        box.add(ANA, song(1))
        box.add(ANA, song(2), "Ana")
        box.add(BIA, song(2), "Bia")
        box.add(BIA, song(2), "Bia")  # twice changes nothing
        waiting = box.snapshot(BIA)["queue"]
        self.assertEqual(len(waiting), 1)
        self.assertEqual(waiting[0]["votes"], 2)
        self.assertEqual(waiting[0]["by"], "Ana")

    def test_adding_the_playing_song_votes_to_keep_it(self):
        box = jukebox()
        box.add(ANA, song(1))
        box.add(BIA, song(1))
        self.assertEqual(box.snapshot()["now"]["votes"], 2)
        self.assertEqual(box.snapshot()["queue"], [])

    def test_taking_the_last_vote_back_removes_the_song(self):
        box = jukebox()
        box.add(ANA, song(1))
        box.add(ANA, song(2))
        box.vote(BIA, song(2)["id"])
        box.unvote(ANA, song(2)["id"])
        self.assertEqual(titles(box), ["Song 2"])
        box.unvote(BIA, song(2)["id"])
        self.assertEqual(titles(box), [])
        self.assertIsNone(box.details(song(2)["id"]), "a song that never played is forgotten")

    def test_cannot_vote_for_a_song_that_is_not_queued(self):
        box = jukebox()
        with self.assertRaises(Refused) as refusal:
            box.vote(ANA, song(9)["id"])
        self.assertEqual(refusal.exception.status, 404)

    def test_limit_per_person(self):
        box = jukebox(max_per_person=2)
        box.add(ANA, song(1))  # playing: does not count as waiting
        box.add(ANA, song(2))
        box.add(ANA, song(3))
        with self.assertRaises(Refused) as refusal:
            box.add(ANA, song(4))
        self.assertEqual(refusal.exception.code, "limit")
        box.add(BIA, song(4))  # someone else still can
        box.add(ANA, song(4))  # and voting for a queued song is always allowed
        self.assertEqual(len(box.queue()), 3)

    def test_snapshot_is_personal_and_leaks_no_tokens(self):
        box = jukebox()
        box.add(ANA, song(1))
        box.add(ANA, song(2))
        self.assertTrue(box.snapshot(ANA)["queue"][0]["voted"])
        self.assertFalse(box.snapshot(BIA)["queue"][0]["voted"])
        self.assertNotIn(ANA, json.dumps(box.snapshot(BIA)))


class Skipping(unittest.TestCase):
    def test_whoever_added_a_song_can_skip_it_alone(self):
        box = jukebox()
        here(box, ANA, BIA, CAIO)
        box.add(ANA, song(1))
        box.add(ANA, song(2))
        box.request_skip(ANA, 1)
        self.assertEqual(box.snapshot()["now"]["title"], "Song 2")

    def test_others_need_one_more_request_than_the_song_has_votes(self):
        box = jukebox()
        here(box, ANA, BIA, CAIO)
        box.add(ANA, song(1))
        box.add(ANA, song(2))
        box.request_skip(BIA, 1)
        now = box.snapshot(BIA)["now"]
        self.assertEqual((now["title"], now["skips"], now["needed"], now["skipped"]), ("Song 1", 1, 2, True))
        box.request_skip(BIA, 1)  # asking twice does not count twice
        self.assertEqual(box.snapshot()["now"]["title"], "Song 1")
        box.request_skip(CAIO, 1)
        self.assertEqual(box.snapshot()["now"]["title"], "Song 2")

    def test_two_people_at_home(self):
        box = jukebox()
        here(box, ANA, BIA)
        box.add(ANA, song(1))
        box.add(BIA, song(2))
        box.request_skip(BIA, 1)
        self.assertEqual(box.snapshot()["now"]["title"], "Song 1", "one against one: the song stays")
        box.unvote(ANA, song(1)["id"])  # Ana gives in
        self.assertEqual(box.snapshot()["now"]["title"], "Song 2")

    def test_votes_from_people_who_left_do_not_block_a_skip(self):
        box = jukebox()
        here(box, ANA, BIA, CAIO, DUDA)
        box.add(ANA, song(1))
        box.vote(BIA, song(1)["id"])
        box.vote(CAIO, song(1)["id"])
        box.add(DUDA, song(2))
        for gone in (ANA, BIA, CAIO):
            box.leave(gone)

        box.request_skip(DUDA, 1)
        self.assertEqual(box.snapshot()["now"]["title"], "Song 1", "locked phones still count for a while")

        box.at += oiapeda.PRESENCE_SECONDS + 1
        box.settle()
        self.assertEqual(box.snapshot()["now"]["title"], "Song 2")

    def test_skip_request_for_a_song_that_is_over_is_ignored(self):
        box = jukebox()
        here(box, ANA)
        box.add(ANA, song(1))
        box.add(ANA, song(2))
        box.request_skip(ANA, 1)
        box.request_skip(ANA, 1)  # arrives late: must not skip Song 2
        self.assertEqual(box.snapshot()["now"]["title"], "Song 2")

    def test_voting_to_keep_withdraws_your_skip_request(self):
        box = jukebox()
        here(box, ANA, BIA, CAIO)
        box.add(ANA, song(1))
        box.request_skip(BIA, 1)
        box.vote(BIA, song(1)["id"])
        now = box.snapshot(BIA)["now"]
        self.assertEqual((now["votes"], now["skips"], now["skipped"]), (2, 0, False))

    def test_auto_dj_pick_goes_with_one_request(self):
        box = jukebox()
        here(box, ANA, BIA, CAIO)
        box.add(ANA, song(1))
        box.add(ANA, song(2))
        box.finished(1)
        box.finished(2)  # queue is empty: Auto-DJ brings Song 1 back
        self.assertTrue(box.snapshot()["now"]["auto"])
        self.assertEqual(box.snapshot()["now"]["needed"], 1)


class Player(unittest.TestCase):
    def test_finishing_a_song_plays_the_top_of_the_queue(self):
        box = jukebox()
        box.add(ANA, song(1))
        box.add(ANA, song(2))
        box.add(ANA, song(3))
        box.vote(BIA, song(3)["id"])
        box.finished(1)
        self.assertEqual(box.snapshot()["now"]["title"], "Song 3")
        self.assertEqual(box.snapshot()["now"]["seq"], 2)
        self.assertEqual(titles(box), ["Song 2"])

    def test_repeated_report_does_not_skip_the_next_song(self):
        box = jukebox()
        for number in (1, 2, 3):
            box.add(ANA, song(number))
        box.finished(1)
        box.finished(1)
        self.assertEqual(box.snapshot()["now"]["title"], "Song 2")

    def test_video_that_cannot_be_embedded_is_never_queued_again(self):
        box = jukebox()
        box.add(ANA, song(1))
        box.add(ANA, song(2))
        box.finished(1, error=150)
        self.assertEqual(box.snapshot()["now"]["title"], "Song 2")
        with self.assertRaises(Refused) as refusal:
            box.add(BIA, song(1))
        self.assertEqual(refusal.exception.code, "unplayable")
        box.finished(2)
        self.assertIsNone(box.snapshot()["now"], "Auto-DJ must not pick it either")

    def test_passing_errors_do_not_condemn_a_video(self):
        box = jukebox()
        box.add(ANA, song(1))
        box.add(ANA, song(2))
        box.finished(1, error=5)
        box.add(BIA, song(1))
        self.assertEqual(titles(box), ["Song 1"])

    def test_start_begins_with_the_history_when_nothing_is_queued(self):
        box = jukebox()
        box.add(ANA, song(1))
        box.add(ANA, song(2))
        box.finished(1)
        box.finished(2, no_auto=True)  # host: skip, and never auto-play Song 2
        box.finished(box.seq, no_auto=False)  # Song 1 came back by Auto-DJ; it ends
        self.assertIsNone(box.snapshot()["now"], "only Song 2 is left and it is excluded")
        box.start()
        self.assertEqual(box.snapshot()["now"]["title"], "Song 1")

    def test_pause_is_reported_and_cleared_by_the_next_song(self):
        box = jukebox()
        box.add(ANA, song(1))
        box.add(ANA, song(2))
        box.set_paused(True)
        self.assertTrue(box.snapshot()["paused"])
        box.finished(1)
        self.assertFalse(box.snapshot()["paused"])

    def test_player_presence(self):
        box = jukebox()
        self.assertFalse(box.snapshot()["player"])
        box.join("token-host", player=True)
        self.assertTrue(box.snapshot()["player"])
        self.assertEqual(box.snapshot()["listeners"], 0, "the player page is not a guest")
        box.leave("token-host", player=True)
        self.assertFalse(box.snapshot()["player"])


class AutoDj(unittest.TestCase):
    def played(self, box, count):
        order = []
        for _ in range(count):
            box.finished(box.seq)
            order.append(box.snapshot()["now"]["title"])
        return order

    def test_plays_the_history_without_repeating_itself(self):
        box = jukebox()
        for number in range(1, 6):
            box.add(ANA, song(number))
        for _ in range(4):
            box.finished(box.seq)  # Song 5 is now playing and the queue is empty
        order = self.played(box, 40)
        for before, after in zip(order, order[1:]):
            self.assertNotEqual(before, after, "the same song twice in a row")
        for start in range(0, 36, 4):
            self.assertEqual(len(set(order[start : start + 4])), 4, f"a repeat inside one round: {order}")
        self.assertEqual(set(order), {f"Song {n}" for n in range(1, 6)})

    def test_queued_songs_always_come_before_auto_dj(self):
        box = jukebox()
        box.add(ANA, song(1))
        box.add(ANA, song(2))
        box.finished(1)
        box.finished(2)
        self.assertTrue(box.snapshot()["now"]["auto"])
        box.add(BIA, song(3), "Bia")
        box.finished(box.seq)
        now = box.snapshot()["now"]
        self.assertEqual((now["title"], now["auto"], now["by"]), ("Song 3", False, "Bia"))

    def test_can_be_switched_off(self):
        box = jukebox(auto_dj=False)
        box.add(ANA, song(1))
        box.add(ANA, song(2))
        box.finished(1)
        box.finished(2)
        self.assertIsNone(box.snapshot()["now"])
        box.add(ANA, song(1))
        self.assertEqual(box.snapshot()["now"]["title"], "Song 1", "adding a song breaks the silence")

    def test_a_single_song_is_not_looped(self):
        box = jukebox()
        box.add(ANA, song(1))
        box.finished(1)
        self.assertIsNone(box.snapshot()["now"])


class Remembering(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "data.json"

    def test_queue_and_history_survive_a_restart(self):
        box = Jukebox(self.path)
        box.add(ANA, song(1), "Ana")
        box.add(ANA, song(2), "Ana")
        box.add(BIA, song(3), "Bia")
        box.vote(ANA, song(3)["id"])
        box.finished(1)  # Song 3 plays, Song 1 is history

        again = Jukebox(self.path)
        state = again.snapshot(ANA)
        self.assertEqual(state["now"]["title"], "Song 3")
        self.assertEqual(state["now"]["seq"], 2)
        self.assertTrue(state["now"]["voted"])
        self.assertEqual([t["title"] for t in state["queue"]], ["Song 2"])
        self.assertIsNotNone(again.details(song(1)["id"]))

    def test_unreadable_file_is_set_aside(self):
        self.path.write_text("{ not json")
        with mock.patch("sys.stderr"):
            box = Jukebox(self.path)
        self.assertEqual(box.snapshot()["queue"], [])
        self.assertTrue(self.path.with_name("data.json.broken").exists())
        box.add(ANA, song(1))
        self.assertEqual(Jukebox(self.path).snapshot()["now"]["title"], "Song 1")


class YouTube(unittest.TestCase):
    def test_lengths(self):
        self.assertEqual(oiapeda.clock_seconds("4:09"), 249)
        self.assertEqual(oiapeda.clock_seconds("1:02:03"), 3723)
        self.assertEqual(oiapeda.iso_seconds("PT4M9S"), 249)
        self.assertEqual(oiapeda.iso_seconds("PT1H2M3S"), 3723)
        self.assertEqual(oiapeda.iso_seconds("PT45S"), 45)
        self.assertEqual(oiapeda.iso_seconds("P0D"), 0)
        self.assertEqual(oiapeda.iso_seconds("nonsense"), 0)

    def test_links(self):
        for link in (
            "https://www.youtube.com/watch?v=5NV6Rdv1a3I",
            "https://youtube.com/watch?list=PL123&v=5NV6Rdv1a3I&t=10s",
            "https://music.youtube.com/watch?v=5NV6Rdv1a3I&si=abc",
            "https://m.youtube.com/watch?v=5NV6Rdv1a3I",
            "https://youtu.be/5NV6Rdv1a3I?si=abc",
            "https://www.youtube.com/shorts/5NV6Rdv1a3I",
            "look at this https://www.youtube.com/embed/5NV6Rdv1a3I ok",
        ):
            self.assertEqual(oiapeda.video_id_in(link), "5NV6Rdv1a3I", link)
        self.assertIsNone(oiapeda.video_id_in("daft punk get lucky"))
        self.assertIsNone(oiapeda.video_id_in("https://example.com/watch?v=5NV6Rdv1a3I"))

    def test_reading_a_keyless_search(self):
        document = {
            "contents": {
                "sectionListRenderer": {
                    "contents": [
                        {
                            "videoRenderer": {
                                "videoId": "5NV6Rdv1a3I",
                                "title": {"runs": [{"text": "Get "}, {"text": "Lucky"}]},
                                "ownerText": {"runs": [{"text": "Daft Punk"}]},
                                "lengthText": {"simpleText": "4:09"},
                            }
                        },
                        {"videoRenderer": {"videoId": "liveliveliv", "title": {"simpleText": "Live now"}}},
                        {"shelfRenderer": {"items": [{"videoRenderer": {
                            "videoId": "CCHdMIEGaaM",
                            "title": {"simpleText": "Another"},
                            "longBylineText": {"runs": [{"text": "Someone"}]},
                            "lengthText": {"simpleText": "1:00:01"},
                        }}]}},
                        {"videoRenderer": {"videoId": "bad id", "lengthText": {"simpleText": "1:00"}}},
                    ]
                }
            }
        }
        self.assertEqual(
            oiapeda.read_search(document),
            [
                {"id": "5NV6Rdv1a3I", "title": "Get Lucky", "channel": "Daft Punk", "duration": 249},
                {"id": "CCHdMIEGaaM", "title": "Another", "channel": "Someone", "duration": 3601},
            ],
        )

    def test_reading_an_official_search(self):
        document = {
            "items": [
                {"id": "bbbbbbbbbbb", "snippet": {"title": "B", "channelTitle": "Chan"}, "contentDetails": {"duration": "PT3M"}},
                {"id": "livelivelive", "snippet": {"title": "Live"}, "contentDetails": {"duration": "P0D"}},
                {"id": "aaaaaaaaaaa", "snippet": {"title": "A"}, "contentDetails": {"duration": "PT1M1S"}},
            ]
        }
        found = oiapeda.read_official(document, ["aaaaaaaaaaa", "livelivelive", "bbbbbbbbbbb"])
        self.assertEqual([(d["id"], d["duration"]) for d in found], [("aaaaaaaaaaa", 61), ("bbbbbbbbbbb", 180)])

    def test_nicknames_are_cleaned(self):
        self.assertEqual(oiapeda.clean_name("  Ana \n Maria\t"), "Ana Maria")
        self.assertEqual(oiapeda.clean_name("x" * 50), "x" * 20)
        self.assertEqual(oiapeda.clean_name(None), "")
        self.assertEqual(oiapeda.clean_name(123), "123")

    def test_only_the_host_computer_counts_as_host(self):
        self.assertTrue(oiapeda.on_this_computer("127.0.0.1", "localhost:8080"))
        self.assertTrue(oiapeda.on_this_computer("127.0.0.1", "127.0.0.1:8080"))
        self.assertFalse(oiapeda.on_this_computer("192.168.1.20", "192.168.1.5:8080"))
        self.assertFalse(oiapeda.on_this_computer("192.168.1.20", "localhost:8080"), "a guest faking the Host header")
        self.assertFalse(oiapeda.on_this_computer("127.0.0.1", "evil.example:8080"), "another site pointed at 127.0.0.1")
        self.assertFalse(oiapeda.on_this_computer("127.0.0.1", None))


class Http(unittest.TestCase):
    """The real server on a spare port, with YouTube replaced by fixed answers."""

    def setUp(self):
        self.box = Jukebox()
        self.app = App(self.box, max_seconds=600)
        self.server = Server(("127.0.0.1", 0), self.app)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

        self.found = [song(1), song(2), song(3, duration=4000)]
        for name, replacement in (
            ("search_keyless", mock.Mock(side_effect=lambda query: list(self.found))),
            ("oembed", mock.Mock(side_effect=lambda video_id: song(0, id=video_id, title="Pasted"))),
            ("length_of", mock.Mock(return_value=120)),
        ):
            patch = mock.patch.object(oiapeda, name, replacement)
            setattr(self, name, patch.start())
            self.addCleanup(patch.stop)

    def call(self, method, path, body=None, token=ANA, host=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(connection.close)
        headers = {"Host": host or f"localhost:{self.port}"}
        if token:
            headers["X-Token"] = token
        connection.request(method, path, json.dumps(body) if body is not None else None, headers)
        response = connection.getresponse()
        text = response.read().decode()
        kind = response.getheader("Content-Type", "")
        return response.status, (json.loads(text) if kind.startswith("application/json") else text), response

    def first_state(self, token=ANA, role="guest", host=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(connection.close)
        headers = {"Host": host or f"localhost:{self.port}"}
        connection.request("GET", f"/api/events?token={token}&role={role}", headers=headers)
        response = connection.getresponse()
        self.assertEqual(response.getheader("Content-Type"), "text/event-stream")
        line = response.fp.readline()
        self.assertTrue(line.startswith(b"data: "), line)
        return json.loads(line[6:])

    def test_pages(self):
        status, page, _ = self.call("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("guest.js", page)
        status, page, _ = self.call("GET", "/player")
        self.assertEqual(status, 200)
        self.assertIn("player.js", page)
        for name in ("style.css", "strings.js", "common.js", "guest.js", "player.js", "qrcode.js"):
            self.assertEqual(self.call("GET", f"/static/{name}")[0], 200, name)

    def test_player_page_is_only_for_the_host_computer(self):
        status, _, response = self.call("GET", "/player", host="192.168.1.5:8080")
        self.assertEqual((status, response.getheader("Location")), (302, "/"))

    def test_nothing_outside_static_is_served(self):
        for path in ("/static/../oiapeda.py", "/static/..%2Foiapeda.py", "/static/missing.js", "/oiapeda.py", "/data.json", "/static/"):
            self.assertEqual(self.call("GET", path)[0], 404, path)

    def test_changes_need_a_token(self):
        self.assertEqual(self.call("POST", "/api/tracks", {"id": song(1)["id"]}, token=None)[0], 400)
        self.assertEqual(self.call("POST", "/api/tracks", {"id": song(1)["id"]}, token="short")[0], 400)
        self.assertEqual(self.call("GET", "/api/events?token=short")[0], 400)

    def test_search_add_vote_skip(self):
        status, found, _ = self.call("GET", "/api/search?q=song")
        self.assertEqual(status, 200)
        self.assertEqual([(r["title"], r["too_long"]) for r in found["results"]], [("Song 1", False), ("Song 2", False), ("Song 3", True)])
        self.call("GET", "/api/search?q=SONG")
        self.assertEqual(self.search_keyless.call_count, 1, "a repeated search is answered from memory")

        self.assertEqual(self.call("POST", "/api/tracks", {"id": song(1)["id"], "name": " Ana "})[1], {"ok": True})
        self.assertEqual(self.call("POST", "/api/tracks", {"id": song(2)["id"], "name": "Ana"})[0], 200)
        self.assertEqual(self.call("POST", "/api/tracks", {"id": song(3)["id"]}), (400, {"error": "too_long"}, mock.ANY))
        self.assertEqual(self.call("POST", f"/api/tracks/{song(2)['id']}/vote", token=BIA)[0], 200)

        state = self.first_state(BIA)
        self.assertEqual((state["now"]["title"], state["now"]["by"]), ("Song 1", "Ana"))
        self.assertEqual((state["queue"][0]["votes"], state["queue"][0]["voted"]), (2, True))
        self.assertEqual(state["listeners"], 1)
        self.assertNotIn("join_url", state)

        self.assertEqual(self.call("DELETE", f"/api/tracks/{song(2)['id']}/vote", token=BIA)[0], 200)
        self.assertEqual(self.call("POST", "/api/tracks/nope/vote")[0], 404)
        self.assertEqual(self.call("POST", "/api/skip", {"seq": 1})[0], 200)  # Ana skips her own song
        self.assertEqual(self.first_state()["now"]["title"], "Song 2")

    def test_pasted_link(self):
        link = "https://youtu.be/5NV6Rdv1a3I"
        status, found, _ = self.call("GET", "/api/search?q=" + link)
        self.assertEqual((status, found["results"][0]["id"], found["results"][0]["duration"]), (200, "5NV6Rdv1a3I", 120))
        self.search_keyless.assert_not_called()
        self.assertEqual(self.call("POST", "/api/tracks", {"id": "5NV6Rdv1a3I"})[0], 200)
        self.assertEqual(self.first_state()["now"]["title"], "Pasted")

    def test_video_that_cannot_be_embedded_is_refused(self):
        self.call("GET", "/api/search?q=song")
        self.oembed.side_effect = Refused("not_embeddable")
        self.assertEqual(self.call("POST", "/api/tracks", {"id": song(1)["id"]})[:2], (400, {"error": "not_embeddable"}))
        self.assertIsNone(self.first_state()["now"])

    def test_song_from_a_search_is_let_in_when_the_check_cannot_be_made(self):
        self.call("GET", "/api/search?q=song")
        self.oembed.side_effect = TimeoutError
        self.assertEqual(self.call("POST", "/api/tracks", {"id": song(1)["id"]})[0], 200)
        self.assertEqual(self.call("POST", "/api/tracks", {"id": "unknownvid1"})[:2], (502, {"error": "search_failed"}))

    def test_search_failure_is_reported(self):
        self.search_keyless.side_effect = TimeoutError
        self.assertEqual(self.call("GET", "/api/search?q=song")[:2], (502, {"error": "search_failed"}))

    def test_live_stream_link_is_refused(self):
        self.length_of.return_value = 0
        self.assertEqual(self.call("GET", "/api/search?q=https://youtu.be/5NV6Rdv1a3I")[:2], (400, {"error": "live"}))

    def test_player_controls(self):
        self.call("GET", "/api/search?q=song")
        self.call("POST", "/api/tracks", {"id": song(1)["id"]})
        self.call("POST", "/api/tracks", {"id": song(2)["id"]})

        state = self.first_state("token-host", role="player")
        self.assertTrue(state["player"])
        self.assertTrue(state["join_url"].startswith("http://"))
        self.assertTrue(state["join_url"].endswith(f":{self.app.port}"))

        self.assertEqual(self.call("POST", "/api/player/status", {"paused": True})[0], 200)
        self.assertTrue(self.box.snapshot()["paused"])
        self.assertEqual(self.call("POST", "/api/player/next", {"seq": 1, "error": 150})[0], 200)
        self.assertEqual(self.box.snapshot()["now"]["title"], "Song 2")
        self.assertEqual(self.call("POST", "/api/tracks", {"id": song(1)["id"]})[:2], (400, {"error": "unplayable"}))
        self.assertEqual(self.call("POST", "/api/player/start")[0], 200)
        self.assertEqual(self.call("POST", "/api/player/dance")[0], 404)

    def test_player_controls_are_refused_from_elsewhere(self):
        self.call("GET", "/api/search?q=song")
        self.call("POST", "/api/tracks", {"id": song(1)["id"]})
        for host in ("192.168.1.5:8080", "evil.example"):
            self.assertEqual(self.call("POST", "/api/player/next", {"seq": 1}, host=host)[:2], (403, {"error": "forbidden"}))
        self.assertEqual(self.box.snapshot()["now"]["title"], "Song 1")
        pretender = self.first_state("token-fake", role="player", host="192.168.1.5:8080")
        self.assertFalse(pretender["player"], "claiming to be the player from elsewhere makes you a guest")
        self.assertNotIn("join_url", pretender)

    def test_bad_requests(self):
        self.assertEqual(self.call("POST", "/api/tracks", [1, 2])[0], 400)
        self.assertEqual(self.call("POST", "/api/tracks", {"id": "short"})[0], 400)
        self.assertEqual(self.call("POST", "/api/tracks", {})[0], 400)
        self.assertEqual(self.call("POST", "/api/nothing")[0], 404)
        self.assertEqual(self.call("POST", "/somewhere")[0], 404)
        self.assertEqual(self.call("POST", "/api/tracks", {"id": "x" * 5000})[0], 400)


if __name__ == "__main__":
    unittest.main()
