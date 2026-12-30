#!/usr/bin/env python
"""
Tests for poster.py.

Run them with:

    $ python -m unittest test_poster.py -v

They use a fake Redis, and a fake Twitter, so you don't need a Redis server,
any API credentials, or any network access to run them.

The tests about the "last run time" cover the duplicate posting in issue #6:
two runs that start close together must only send the posts once.
"""
import datetime
import logging
import os
import tempfile
import unittest
from zoneinfo import ZoneInfo

import poster

logging.getLogger("poster-test").setLevel(logging.CRITICAL)


class FakeRedis:
    """Just enough of a redis.Redis for Poster, with the data in a dict."""

    def __init__(self):
        self.store = {}
        self.closed = False

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value, *args, **kwargs):
        self.store[key] = value
        return True

    def eval(self, script, numkeys, *keys_and_args):
        # The only script that Poster uses checks that the current value is
        # the one we expect, and sets the new value if it is.
        key, expected, new_value = keys_and_args
        if self.store.get(key) == expected:
            self.store[key] = new_value
            return 1
        return 0

    def close(self):
        self.closed = True


class FakeResponse:
    def __init__(self, tweet_id):
        self.data = {"id": tweet_id}


class FakeTwitter:
    """Records the tweets it's asked to send."""

    def __init__(self):
        self.sent = []

    def create_tweet(self, text, in_reply_to_tweet_id=None):
        self.sent.append(text)
        return FakeResponse(str(len(self.sent)))


class PosterTestCase(unittest.TestCase):
    def setUp(self):
        # Don't really pause between posts.
        self.original_sleep = poster.time.sleep
        poster.time.sleep = lambda seconds: None

        self.tmp = tempfile.TemporaryDirectory()
        self.project_root = self.tmp.name
        self.redis = FakeRedis()
        self.local_tz = ZoneInfo("UTC")
        self.last_run_time_key = getattr(
            poster.Poster, "last_run_time_key", "last_run_time"
        )
        self.last_run_time_format = getattr(
            poster.Poster, "last_run_time_format", "%Y-%m-%d %H:%M:%S"
        )

    def tearDown(self):
        poster.time.sleep = self.original_sleep
        self.tmp.cleanup()

    def make_poster(self):
        """A Poster that uses our fake Redis and doesn't load a config file."""
        p = poster.Poster.__new__(poster.Poster)
        p.logger = logging.getLogger("poster-test")
        p.project_root = self.project_root
        p.local_tz = self.local_tz
        p.redis = self.redis
        p.twitter_api = None
        p.mastodon_api = None
        p.atproto_handle = ""
        return p

    def set_last_run_time(self, minutes_ago):
        """
        Put a 'last run time' in our fake Redis, `minutes_ago` minutes ago.
        """
        when = datetime.datetime.now(datetime.UTC) - datetime.timedelta(
            minutes=minutes_ago
        )
        value = when.strftime(self.last_run_time_format)
        self.redis.set(self.last_run_time_key, value)
        return value

    def write_posts_file(self, minutes_ago, text="Hello, world."):
        """
        Write a posts file for this month, containing one post that is
        `minutes_ago` minutes ago.

        It goes in the file that `start()` will look at, whatever the date of
        the post is.
        """
        post_time = datetime.datetime.now(datetime.UTC) - datetime.timedelta(
            minutes=minutes_ago
        )
        now = datetime.datetime.now(self.local_tz)

        year_dir = os.path.join(self.project_root, "posts", now.strftime("%Y"))
        os.makedirs(year_dir, exist_ok=True)

        path = os.path.join(year_dir, now.strftime("%m") + ".txt")

        with open(path, "w", encoding="utf-8") as file:
            file.write(f"{post_time.strftime('%Y-%m-%d %H:%M')}   {text}\n")

        return path

    def test_first_run_sets_last_run_time_and_does_not_exit(self):
        "The first ever run sets the last run time and returns."
        p = self.make_poster()

        # Shouldn't raise SystemExit, which would stop a process like
        # clock.py running again. See issue #3.
        p.start()

        self.assertIn(self.last_run_time_key, self.redis.store)

    def test_second_run_does_not_send_the_same_post_again(self):
        "A post is only sent once, however often the script runs."
        self.set_last_run_time(minutes_ago=5)
        self.write_posts_file(minutes_ago=2)

        twitter = FakeTwitter()
        p = self.make_poster()
        p.twitter_api = twitter

        p.start()
        self.assertEqual(twitter.sent, ["Hello, world."])

        p.start()
        self.assertEqual(twitter.sent, ["Hello, world."])

    def test_only_the_first_of_two_simultaneous_runs_moves_the_time_on(self):
        """
        Two runs that read the same last run time can't both move it on, so
        only one of them sends the posts. See issue #6.
        """
        run_time = self.set_last_run_time(minutes_ago=5)

        first = self.make_poster()
        second = self.make_poster()

        # Both runs read the last run time before either of them has
        # finished, like two processes starting at the same time.
        first_run_time = first.get_last_run_time()
        second_run_time = second.get_last_run_time()

        self.assertEqual(first_run_time.strftime(self.last_run_time_format), run_time)
        self.assertEqual(first_run_time, second_run_time)

        self.assertTrue(first.advance_last_run_time(first_run_time))
        self.assertFalse(second.advance_last_run_time(second_run_time))

    def test_a_run_started_while_another_is_sending_does_nothing(self):
        """
        A second run that starts while the first is still sending posts
        doesn't send them all over again. See issue #6.
        """
        self.set_last_run_time(minutes_ago=5)
        self.write_posts_file(minutes_ago=2)

        twitter = FakeTwitter()

        first = self.make_poster()
        second = self.make_poster()
        first.twitter_api = twitter
        second.twitter_api = twitter

        first_get_posts_to_send = first.get_posts_to_send

        def get_posts_to_send_while_starting_another_run(*args, **kwargs):
            # This is the awkward bit: this run has worked out which posts to
            # send, but hasn't sent them yet, when another run starts and
            # does the whole thing from the beginning.
            posts = first_get_posts_to_send(*args, **kwargs)
            second.start()
            return posts

        first.get_posts_to_send = get_posts_to_send_while_starting_another_run

        first.start()

        self.assertEqual(twitter.sent, ["Hello, world."])

    def test_missing_posts_file_does_not_stop_the_run(self):
        "A missing posts file logs an error but doesn't crash. See issue #2."
        last_run_time = self.set_last_run_time(minutes_ago=5)

        # There are no files in the posts/ directory.
        p = self.make_poster()
        p.start()

        # We haven't moved the last run time on, so we try again next time.
        self.assertEqual(self.redis.store[self.last_run_time_key], last_run_time)

    def test_close_closes_the_redis_connection(self):
        "Closing a Poster closes its Redis connection. See issue #4."
        p = self.make_poster()
        p.close()

        self.assertTrue(self.redis.closed)

    def test_parse_post_line(self):
        "Parsing lines of a posts file hasn't changed."
        p = self.make_poster()

        post = p.parse_post_line("1666-02-09 14:08 r This is my reply.")
        self.assertEqual(post["time"], "1666-02-09 14:08")
        self.assertEqual(post["text"], "This is my reply.")
        self.assertTrue(post["is_reply"])

        post = p.parse_post_line("1666-02-09 14:08   This is a post.")
        self.assertFalse(post["is_reply"])

        self.assertFalse(p.parse_post_line("# 1666-02-09 14:08 Commented out"))


if __name__ == "__main__":
    unittest.main()
