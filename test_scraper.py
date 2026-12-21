import sys
import unittest
from threading import Event
from unittest.mock import MagicMock, Mock, patch

# No application startup, database or scraping credentials.
with patch.dict(sys.modules, config=MagicMock(), utils=MagicMock()):
    import scraper


def response(status, **data):
    result = Mock(status_code=status)
    if status >= 400:
        result.raise_for_status.side_effect = scraper.requests.HTTPError(str(status))
    result.json.return_value = data
    return result


class TwitterFallbackTest(unittest.TestCase):
    def start_patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def setUp(self):
        self.get = self.start_patch(patch.object(scraper.requests, "get"))
        self.start_patch(patch.object(scraper.time, "sleep"))
        self.start_patch(patch.object(scraper, "_twitterapi_retired", Event(), create=True))
        self.creds = self.start_patch(patch.object(
            scraper.utils, "get_scraping_credentials",
            return_value=[{"api_key": "fake-a"}, {"api_key": "fake-b"}]))
        self.gone = response(410, code="service_discontinued")

    def test_single_shutdown_skips_other_keys_and_keeps_primary_available(self):
        self.get.side_effect = [self.gone, response(200, text="hello", user_screen_name="a")]
        self.assertIn("shut down", scraper.get_tweet_text("1"))
        self.assertEqual(scraper.get_tweet_text("2", tweet_url="https://x.com/a/status/2"),
                         "@a | hello")
        self.assertIn("shut down", scraper.get_tweet_text("3"))
        self.assertEqual(self.get.call_count, 2)
        self.creds.assert_called_once()

    def test_batch_keeps_primary_hits_without_requesting_a_cooldown(self):
        self.get.side_effect = [response(200, text="ok", user_screen_name="b"),
                                response(404), self.gone, response(404)]
        self.assertEqual(scraper.get_tweets_batch(["1", "2"]), {"1": "@b | ok"})
        self.assertEqual(self.get.call_count, 3)
        self.assertEqual(scraper.get_tweets_batch(["3"]), {})
        self.creds.assert_called_once()

    def test_unrelated_gone_does_not_disable_fallback(self):
        self.get.side_effect = [response(410, code="post_gone"), response(404)]
        self.assertIn("not found", scraper.get_tweet_text("1"))
        self.assertEqual(self.get.call_count, 2)
