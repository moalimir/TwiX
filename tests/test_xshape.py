"""xshape: posts from X's new web app parse with twscrape like classic posts. Synthetic data
shaped like a December 2026 SearchByRawQuery capture; no browser, no X.

Run standalone:  python tests/test_xshape.py
"""
from __future__ import annotations

import copy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from twscrape import models  # noqa: E402

from services.worker.xshape import classic  # noqa: E402


def _user(rest_id: str, handle: str, followers: int) -> dict:
    return {"__typename": "User", "rest_id": rest_id, "id": "VXNlcjox",
            "core": {"name": handle.title(), "screen_name": handle},
            "avatar": {"image_url": "https://pbs.twimg.com/profile_images/1/a.jpg"},
            "location": {"location": "Earth"}, "privacy": {"protected": False},
            "profile_bio": {"description": "Builds LLM inference"}, "verification": {"is_blue_verified": False},
            "relationship_counts": {"followers": followers, "following": 12}, "tweet_counts": {"tweets": 99}}


def _post(rest_id: str, text: str, *, reply_to: str | None = None, quote: dict | None = None) -> dict:
    post = {
        "__typename": "Tweet", "__isTweetResult": "Tweet", "rest_id": rest_id, "id": "VHdlZXQ6MQ==",
        "core": {"user_results": {"id": "x", "result": _user("100", "ada", 321)}},
        "counts": {"bookmark_count": 2, "favorite_count": 7, "quote_count": 1, "reply_count": 3, "retweet_count": 4},
        "details": {"created_at_ms": 1796566178000, "display_text_range": [0, len(text)], "full_text": text,
                    "hashtag_entities": [{"indices": [0, 3], "text": "AI"}], "cashtag_entities": []},
        "legacy": {"conversation_id_str": reply_to or rest_id, "entities": {}, "lang": "en"},
        "mention_entities": [{"id_str": "200", "indices": [0, 4], "screen_name": "bob"}],
        "url_entities": [], "media_entities2": [], "views": {"count": "55"},
    }
    if reply_to:
        post["reply_to_results"] = {"__typename": "TweetResults", "rest_id": reply_to}
        post["reply_to_user_results"] = {"rest_id": "200", "result": {"__typename": "User", "core": {"screen_name": "bob"}}}
    if quote:
        post["quoted_tweet_results"] = {"result": quote}
    return post


def _response(*posts: dict) -> dict:
    entries = [{"entryId": f"tweet-{p['rest_id']}", "content": {"__typename": "TimelineTimelineItem",
               "itemContent": {"__typename": "TimelineTweet", "tweet_results": {"result": p}}}} for p in posts]
    return {"data": {"search_by_raw_query": {"search_timeline": {"timeline": {
        "instructions": [{"type": "TimelineAddEntries", "entries": entries}]}}}}}


def test_new_app_posts_parse() -> None:
    quoted = _post("30", "The quoted one")
    doc = _response(_post("10", "#AI inference is cheap now"), _post("20", "@bob agreed", reply_to="10", quote=quoted))
    tweets = {t.id: t for t in models.parse_tweets(classic(doc))}
    first, reply = tweets[10], tweets[20]
    assert first.rawContent == "#AI inference is cheap now" and first.lang == "en"
    assert first.date.isoformat() == "2026-12-06T14:09:38+00:00"
    assert (first.likeCount, first.replyCount, first.retweetCount, first.quoteCount, first.bookmarkedCount) == (7, 3, 4, 1, 2)
    assert first.user.username == "ada" and first.user.followersCount == 321 and first.user.rawDescription
    assert first.hashtags == ["AI"] and first.viewCount == 55 and first.inReplyToTweetId is None
    assert reply.inReplyToTweetId == 10 and reply.inReplyToScreenName == "bob" and reply.conversationId == 10
    assert [u.username for u in reply.mentionedUsers] == ["bob"]
    assert reply.quotedTweetId == 30 and reply.quotedTweet.rawContent == "The quoted one"

    stub = {"__typename": "Tweet", "rest_id": "50", "details": {"full_text": "deep"}, "legacy": {}}  # no author
    doc = _response(_post("40", "quotes a quote", quote=_post("30", "middle", quote=stub)))
    (outer,) = [t for t in models.parse_tweets(classic(doc)) if t.id == 40]
    assert outer.quotedTweet.rawContent == "middle" and outer.quotedTweet.quotedTweetId == 50
    assert outer.quotedTweet.quotedTweet is None

    stub = {"__typename": "Tweet", "rest_id": "55", "legacy": {}, "core": {"user_results": {  # live shape
        "result": {"__typename": "User", "id": "y", "rest_id": "300", "core": {"screen_name": "cy"}}}}}
    doc = _response(_post("45", "quotes a quote", quote=_post("35", "middle", quote=stub)))
    (outer,) = [t for t in models.parse_tweets(classic(doc)) if t.id == 45]
    assert outer.quotedTweet.quotedTweetId == 55 and outer.quotedTweet.quotedTweet is None

    for partial in ({"__typename": "User", "id": "y", "rest_id": "300"},  # quotes carry partial authors
                    {"__typename": "User", "id": "y", "rest_id": "300", "core": {"screen_name": "cy"}}):
        deep = _post("60", "partial author")
        deep["core"]["user_results"]["result"] = partial
        doc = _response(_post("70", "quotes it", quote=_post("65", "middle", quote=deep)))
        (outer,) = [t for t in models.parse_tweets(classic(doc)) if t.id == 70]
        assert outer.quotedTweet.quotedTweet.rawContent == "partial author"
        assert outer.quotedTweet.quotedTweet.user.id == 300


def test_classic_shaped_post_with_partial_author() -> None:
    """The new app also sends classic-shaped posts (text in legacy) whose author has only a handle."""
    post = {"__typename": "Tweet", "rest_id": "80", "core": {"user_results": {"result": {
        "__typename": "User", "id": "y", "rest_id": "400", "core": {"screen_name": "cy"}}}},
        "legacy": {"full_text": "classic shape", "created_at": "Sun Dec 06 14:09:38 +0000 2026",
                   "conversation_id_str": "80", "entities": {}, "lang": "en"}}
    nulled = {"__typename": "Tweet", "rest_id": "81", "legacy": None}  # X sends legacy: null too
    (got,) = [t for t in models.parse_tweets(classic(_response(post, nulled)))]
    assert got.id == 80 and got.rawContent == "classic shape" and got.user.id == 400


def test_new_app_link_card() -> None:
    """New-app card values carry no `type` and withheld images arrive empty."""
    post = _post("90", "read this https://t.co/x")
    post["card"] = {"rest_id": "https://t.co/x", "legacy": {"name": "summary_large_image", "url": "https://t.co/x",
        "binding_values": [{"key": "title", "value": {"string_value": "Cheap inference"}},
                           {"key": "description", "value": {"string_value": "How and why"}},
                           {"key": "thumbnail_image", "value": {}},
                           {"key": "site", "value": {"user_value": {"id_str": "7"}}}]}}
    (got,) = models.parse_tweets(classic(_response(post)))
    assert got.card is not None and got.card.title == "Cheap inference" and got.card.description == "How and why"
    classic_card = {"binding_values": [{"key": "title", "value": {"type": "STRING", "string_value": "t"}}]}
    assert classic(copy.deepcopy(classic_card)) == classic_card


def test_classic_posts_unchanged() -> None:
    classic_post = {"__typename": "Tweet", "rest_id": "1", "legacy": {"full_text": "hi", "created_at": "x"}}
    doc = {"data": {"tweet": classic_post}}
    assert classic(copy.deepcopy(doc)) == doc


if __name__ == "__main__":
    test_new_app_posts_parse()
    test_classic_shaped_post_with_partial_author()
    test_new_app_link_card()
    test_classic_posts_unchanged()
    print("xshape tests passed")
