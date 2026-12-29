"""Unit tests for the redirect check, the rate-limit helpers, the trend chart coordinates and the review queries."""

import time

from profpulse import stats
from profpulse.db import get_db
from profpulse.security import record_event, safe_next, too_many


def test_safe_next_allows_only_local_paths(app):
    with app.test_request_context():
        assert safe_next("/professors/1") == "/professors/1"
        # Anything that could leave the site falls back to the home page.
        for target in ("https://evil.example/", "//evil.example/", "evil.example", "", None):
            assert safe_next(target) == "/"


def test_trend_chart_places_points_on_a_fixed_1_to_5_axis():
    rows = [{"term": "F25", "n": 2, "overall": 1.0}, {"term": "W26", "n": 3, "overall": 5.0}]
    chart = stats.trend_chart(rows)
    low, high = chart["points"]
    assert low["y"] > high["y"]  # a higher score is drawn higher up
    assert low["x"] < high["x"]  # terms run left to right
    assert [g["score"] for g in chart["gridlines"]] == [1, 3, 5]


def test_trend_chart_centres_a_single_term():
    chart = stats.trend_chart([{"term": "F25", "n": 1, "overall": 3.0}])
    (point,) = chart["points"]
    assert point["x"] == round(28 + (340 - 28 - 14) / 2, 1)
    assert stats.trend_chart([])["points"] == []


def test_term_label_and_sort_key():
    from profpulse.config import TERMS, term_label, term_sort_key

    assert term_label("F26") == "Fall 2026"
    assert term_label("W25") == "Winter 2025"
    assert term_label("S24") == "Summer 2024"
    # Within one year the order is Winter, Summer, Fall; the year comes first.
    codes = ["F25", "W26", "S25", "W25"]
    assert sorted(codes, key=term_sort_key) == ["W25", "S25", "F25", "W26"]
    # TERMS is listed newest first, so sorting it in reverse must leave it unchanged.
    assert sorted(TERMS, key=term_sort_key, reverse=True) == TERMS


def test_like_patterns_escape_wildcards():
    assert stats._escape_like("50%_off\\") == "50\\%\\_off\\\\"
    assert stats._anywhere("a%b") == "%a\\%b%"
    assert stats._word_start("cs") == ["cs%", "% cs%"]


def test_rate_limit_counts_per_action_and_person(app):
    with app.app_context():
        limit = (2, 60)
        assert not too_many("login", "1.2.3.4", limit)
        record_event("login", "1.2.3.4")
        assert not too_many("login", "1.2.3.4", limit)
        record_event("login", "1.2.3.4")
        assert too_many("login", "1.2.3.4", limit)
        # A different person or a different action has its own count.
        assert not too_many("login", "5.6.7.8", limit)
        assert not too_many("register", "1.2.3.4", limit)


def test_rate_limit_ignores_events_outside_the_window(app):
    with app.app_context():
        db = get_db()
        db.execute(
            "INSERT INTO rate_events (action, who, created_at) VALUES (?, ?, ?)",
            ("login", "1.2.3.4", time.time() - 120),
        )
        db.commit()
        assert not too_many("login", "1.2.3.4", (1, 60))
        assert too_many("login", "1.2.3.4", (1, 600))


def test_record_event_deletes_rows_older_than_two_days(app):
    with app.app_context():
        db = get_db()
        db.execute(
            "INSERT INTO rate_events (action, who, created_at) VALUES (?, ?, ?)",
            ("login", "old", time.time() - 3 * 24 * 60 * 60),
        )
        db.commit()
        record_event("login", "new")
        who = [row[0] for row in db.execute("SELECT who FROM rate_events")]
        assert who == ["new"]


def test_recent_reviews_respects_limit_and_skips_hidden(app):
    with app.app_context():
        db = get_db()
        newest = db.execute("SELECT id FROM reviews ORDER BY created_at DESC, id DESC LIMIT 1").fetchone()[0]
        assert [r["id"] for r in stats.recent_reviews(limit=1)] == [newest]
        db.execute("UPDATE reviews SET is_hidden = 1 WHERE id = ?", (newest,))
        db.commit()
        shown = stats.recent_reviews(limit=1000)
        assert newest not in [r["id"] for r in shown]
        assert len(shown) == db.execute("SELECT COUNT(*) FROM reviews WHERE is_hidden = 0").fetchone()[0]


def test_course_ranking_orders_by_overall_and_puts_unreviewed_last(app):
    with app.app_context():
        db = get_db()
        course_id = db.execute(
            "SELECT course_id FROM teaches GROUP BY course_id HAVING COUNT(*) > 1 LIMIT 1"
        ).fetchone()[0]
        # Hide every review for this course so each instructor starts unreviewed.
        db.execute("UPDATE reviews SET is_hidden = 1 WHERE course_id = ?", (course_id,))
        db.commit()
        ranking = stats.course_ranking(course_id)
        assert all(row["n"] == 0 and row["overall"] is None for row in ranking)
        assert [row["name"] for row in ranking] == sorted(row["name"] for row in ranking)

        db.execute("UPDATE reviews SET is_hidden = 0 WHERE course_id = ?", (course_id,))
        db.commit()
        scores = [row["overall"] for row in stats.course_ranking(course_id) if row["overall"] is not None]
        assert scores == sorted(scores, reverse=True)


def test_reviews_for_sorts_and_falls_back_to_newest(app):
    with app.app_context():
        professor_id = get_db().execute(
            "SELECT professor_id FROM reviews GROUP BY professor_id ORDER BY COUNT(*) DESC LIMIT 1"
        ).fetchone()[0]
        highest = [r["overall"] for r in stats.reviews_for(professor_id, sort="highest")]
        lowest = [r["overall"] for r in stats.reviews_for(professor_id, sort="lowest")]
        assert highest == sorted(highest, reverse=True)
        assert lowest == sorted(lowest)
        # An unknown sort value must not break the query or change the result.
        assert stats.reviews_for(professor_id, sort="x; DROP TABLE reviews") == stats.reviews_for(professor_id)
        assert all(isinstance(r["tags"], list) for r in stats.reviews_for(professor_id))
