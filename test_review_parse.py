"""리뷰 수(방문자/블로그) 파싱 및 D1 UPDATE 동작 단위 테스트.

실행: python3 -m unittest discover -p "test_review_parse.py" -v
"""
import json
import sqlite3
import unittest

import main


def apollo_html(state):
    return (
        "<html><head><script>window.__APOLLO_STATE__ = "
        + json.dumps(state, ensure_ascii=False)
        + ";</script></head><body></body></html>"
    )


def sample_state(visitor=3183, cafe_blog=810, fsas_total=811, stats_total=3183):
    base = {
        "__typename": "PlaceDetailBase",
        "id": "11686909",
        "name": "가톨릭대학교 성빈센트병원",
        "visitorReviewsTotal": visitor,
        "cafeBlogReviewsTotal": cafe_blog,
        "visitorReviewsTextReviewTotal": 2129,
    }
    place_detail = {
        "__typename": "PlaceDetail",
        "base": {"__ref": "PlaceDetailBase:11686909"},
        "fsasReviews": {"__typename": "FsasReviewsResult", "total": fsas_total, "items": []},
    }
    state = {
        "PlaceDetailBase:11686909": base,
        "ROOT_QUERY": {
            "__typename": "Query",
            'placeDetail({"input":{"businessType":"hospital","deviceType":"mobile","id":"11686909"}})': place_detail,
        },
        # 하위 안내 항목의 블로그 리뷰 수(본원 값이 아님) — 절대 선택되면 안 된다
        "DirectoriesItem:1587156663": {"__typename": "DirectoriesItem", "blogCafeReviewCount": "29"},
    }
    if fsas_total is not None:
        state["ROOT_QUERY"][
            'placeDetail({"input":{"businessType":"hospital","deviceType":"mobile","id":"11686909"}})'
        ]["fsasReviews"]["total"] = fsas_total
    else:
        state["ROOT_QUERY"][
            'placeDetail({"input":{"businessType":"hospital","deviceType":"mobile","id":"11686909"}})'
        ].pop("fsasReviews", None)
    if stats_total is not None:
        state["VisitorReviewStatsResult:11686909"] = {
            "__typename": "VisitorReviewStatsResult",
            "id": "11686909",
            "review": {"__typename": "VisitorReviewStats", "totalCount": stats_total},
            "visitorReviewsTotal": stats_total,
        }
    return state


class ParseReviewCountTest(unittest.TestCase):
    def test_commas_plus_geon_and_numbers(self):
        cases = [
            ("1,234", 1234),
            ("3,183", 3183),
            ("999+", 999),
            ("12건", 12),
            (" 7 ", 7),
            ("0", 0),
            (1234, 1234),
            (0, 0),
            (12.0, 12),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(main.parse_review_count(raw), expected)

    def test_unparsable_returns_none(self):
        for raw in (None, "", "  ", "리뷰없음", "-", "N/A", True, False, 1.5, -3, "-5"):
            with self.subTest(raw=raw):
                self.assertIsNone(main.parse_review_count(raw))


class ExtractFromApolloTest(unittest.TestCase):
    def test_prefers_main_place_and_displayed_blog_total(self):
        html = apollo_html(sample_state())
        visitor, blog = main.extract_review_counts("", "", html, "")
        self.assertEqual((visitor, blog), (3183, 811))

    def test_ignores_directory_item_decoy(self):
        state = sample_state(visitor=None, cafe_blog=None, fsas_total=None, stats_total=None)
        html = apollo_html(state)
        visitor, blog = main.extract_review_counts("", "", html, "")
        # DirectoriesItem의 "29"가 아니라 값 없음(None)이어야 한다
        self.assertEqual((visitor, blog), (None, None))

    def test_base_only_without_fsas(self):
        html = apollo_html(sample_state(visitor=148, cafe_blog=1, fsas_total=None, stats_total=None))
        self.assertEqual(main.extract_review_counts("", "", html, ""), (148, 1))

    def test_string_counts_with_commas_and_plus(self):
        state = sample_state(visitor="1,234", cafe_blog="999+", fsas_total=None, stats_total=None)
        html = apollo_html(state)
        self.assertEqual(main.extract_review_counts("", "", html, ""), (1234, 999))

    def test_visitor_fallback_to_review_stats(self):
        state = sample_state(visitor=None, cafe_blog=5, fsas_total=None, stats_total=77)
        html = apollo_html(state)
        self.assertEqual(main.extract_review_counts("", "", html, ""), (77, 5))

    def test_garbage_state_never_crashes(self):
        html = "<html><script>window.__APOLLO_STATE__ = {broken json;</script></html>"
        self.assertEqual(main.extract_review_counts("", "", html, ""), (None, None))


class ExtractFromTextTest(unittest.TestCase):
    def test_og_description_meta(self):
        html = (
            '<html><head><meta property="og:description" '
            'content="방문자리뷰 3,183 · 블로그리뷰 811"/></head><body></body></html>'
        )
        self.assertEqual(main.extract_review_counts("", "", html, ""), (3183, 811))

    def test_body_text_with_spaces_and_geon(self):
        text = "홈 리뷰 사진 지도\n방문자 리뷰 1,234건\n블로그 리뷰 56건\n"
        self.assertEqual(main.extract_review_counts(text, "", "", ""), (1234, 56))

    def test_plus_display(self):
        text = "방문자리뷰 999+\n블로그리뷰 999+"
        self.assertEqual(main.extract_review_counts(text, "", "", ""), (999, 999))

    def test_no_review_text_returns_none(self):
        self.assertEqual(main.extract_review_counts("병원 소개만 있는 본문", "", "<html></html>", ""), (None, None))

    def test_apollo_wins_over_text(self):
        state = sample_state(visitor=3183, cafe_blog=810, fsas_total=811)
        html = apollo_html(state) + '<meta property="og:description" content="방문자리뷰 9 · 블로그리뷰 9"/>'
        self.assertEqual(main.extract_review_counts("", "", html, ""), (3183, 811))

    def test_apollo_missing_field_filled_by_text(self):
        state = sample_state(visitor=None, cafe_blog=None, fsas_total=None, stats_total=None)
        html = apollo_html(state) + '<meta property="og:description" content="방문자리뷰 42 · 블로그리뷰 7"/>'
        self.assertEqual(main.extract_review_counts("", "", html, ""), (42, 7))


class AnalyzeHospitalDataTest(unittest.TestCase):
    def test_flags_include_review_counts(self):
        html = apollo_html(sample_state())
        flags = main.analyze_hospital_data("", "", html, "", "가톨릭대학교 성빈센트병원")
        self.assertEqual(flags["visitor_review_count"], 3183)
        self.assertEqual(flags["blog_review_count"], 811)

    def test_empty_input_returns_none_counts(self):
        flags = main.analyze_hospital_data("", "", "", "", "테스트의원")
        self.assertIsNone(flags["visitor_review_count"])
        self.assertIsNone(flags["blog_review_count"])


class UpdateSqlTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            """CREATE TABLE hospitals (
                id TEXT PRIMARY KEY, description TEXT, navermap_url TEXT,
                is_silbi INTEGER, has_chuna INTEGER, has_night INTEGER, has_365 INTEGER,
                has_yakchim INTEGER, is_cheopyak INTEGER, has_parking INTEGER,
                has_ward INTEGER, is_traffic_acc INTEGER, business_hours TEXT,
                lunch_time TEXT, is_hanbang TEXT,
                visitor_review_count INTEGER, blog_review_count INTEGER, review_updated_at TEXT,
                updated_at TEXT
            )"""
        )
        self.conn.execute("INSERT INTO hospitals (id, description) VALUES ('h1', '기존 설명')")
        self.conn.commit()

    def flags(self, visitor, blog):
        return {
            "description": "새 설명",
            "is_silbi": 0, "has_chuna": 0, "has_night": 0, "has_365": 0,
            "has_yakchim": 0, "is_cheopyak": 0, "has_parking": 1, "has_ward": 0,
            "is_traffic_acc": 0, "business_hours": None, "lunch_time": None,
            "is_hanbang": "양방",
            "visitor_review_count": visitor, "blog_review_count": blog,
        }

    def run_update(self, flags):
        self.conn.execute(main.UPDATE_HOSPITAL_SQL, main.build_update_params(flags, "https://m.place.naver.com/hospital/1/home", "h1"))
        self.conn.commit()
        return self.conn.execute("SELECT * FROM hospitals WHERE id='h1'").fetchone()

    def test_first_write_sets_counts_and_timestamp(self):
        row = self.run_update(self.flags(3183, 811))
        self.assertEqual((row["visitor_review_count"], row["blog_review_count"]), (3183, 811))
        self.assertIsNotNone(row["review_updated_at"])
        self.assertEqual(row["description"], "새 설명")

    def test_transient_miss_keeps_previous_counts_and_timestamp(self):
        first = self.run_update(self.flags(3183, 811))
        self.conn.execute("UPDATE hospitals SET review_updated_at='2027-01-01 00:00:00' WHERE id='h1'")
        self.conn.commit()
        row = self.run_update(self.flags(None, None))
        self.assertEqual((row["visitor_review_count"], row["blog_review_count"]), (3183, 811))
        self.assertEqual(row["review_updated_at"], "2027-01-01 00:00:00")

    def test_partial_miss_updates_only_parsed_one(self):
        self.conn.execute("UPDATE hospitals SET visitor_review_count=10, blog_review_count=20 WHERE id='h1'")
        self.conn.commit()
        row = self.run_update(self.flags(None, 25))
        self.assertEqual((row["visitor_review_count"], row["blog_review_count"]), (10, 25))
        self.assertIsNotNone(row["review_updated_at"])


if __name__ == "__main__":
    unittest.main()
