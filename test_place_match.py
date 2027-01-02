"""오매칭 방지 가드(플레이스 신원 대조) 단위 테스트.

실행: python3 -m unittest discover -p "test_*.py" -v
"""
import json
import unittest

import main


def apollo_place_html(
    name="가라사대한의원",
    phone="042-826-7582",
    road_address="대전 유성구 반석로 16 반석크리닉빌딩",
    address="대전 유성구 반석동 638-6",
    og_title=None,
    og_description="방문자리뷰 148 · 블로그리뷰 1",
    place_id="13247282",
):
    """실제 m.place.naver.com 구조(PlaceDetail.placeDetail -> base.__ref -> PlaceDetailBase) 재현"""
    base = {
        "__typename": "PlaceDetailBase",
        "id": place_id,
        "name": name,
        "phone": phone,
        "virtualPhone": None,
        "roadAddress": road_address,
        "address": address,
        "visitorReviewsTotal": 148,
        "cafeBlogReviewsTotal": 1,
    }
    place_detail = {"__typename": "PlaceDetail", "base": {"__ref": f"PlaceDetailBase:{place_id}"}}
    state = {
        f"PlaceDetailBase:{place_id}": base,
        "ROOT_QUERY": {
            "__typename": "Query",
            f'placeDetail({{"input":{{"businessType":"hospital","deviceType":"mobile","id":"{place_id}"}}}})': place_detail,
        },
    }
    title = og_title if og_title is not None else f"{name} : 네이버\x1c"
    return (
        "<html><head>"
        f'<meta property="og:title" content="{title}">'
        f'<meta property="og:description" content="{og_description}">'
        f"<script>window.__APOLLO_STATE__ = {json.dumps(state, ensure_ascii=False)};</script>"
        "</head><body></body></html>"
    )


class PhoneMatchTest(unittest.TestCase):
    def test_normalize_strips_non_digits(self):
        self.assertEqual(main.normalize_phone_digits("031-506-1636"), "0315061636")
        self.assertEqual(main.normalize_phone_digits(" 031.506.1636 "), "0315061636")
        self.assertEqual(main.normalize_phone_digits(""), "")

    def test_exact_and_suffix_matches(self):
        self.assertTrue(main.phones_match("031-506-1636", "0315061636"))
        # D1에 '031-1577-8588'처럼 시도번호가 붙고 네이버에는 '1577-8588'만 있는 실제 사례
        self.assertTrue(main.phones_match("031-1577-8588", "1577-8588"))
        self.assertTrue(main.phones_match("042-826-7582", "0428267582"))

    def test_different_or_missing_phones_do_not_match(self):
        self.assertFalse(main.phones_match("031-506-1636", "031-416-0714"))
        self.assertFalse(main.phones_match("031-506-1636", ""))
        self.assertFalse(main.phones_match("", "031-506-1636"))
        self.assertFalse(main.phones_match("031-506-1636", "0507-1400-1234"))


class NameMatchTest(unittest.TestCase):
    def test_normalize_removes_corporate_and_branch_noise(self):
        self.assertEqual(main.normalize_place_name("생명마루한의원 안산점"), "생명마루한의원")
        self.assertEqual(main.normalize_place_name("(주)누리한의원강남점"), "누리한의원")
        self.assertEqual(main.normalize_place_name("의료법인 효정의료재단 효정병원"), "효정병원")

    def test_unrelated_names_do_not_match(self):
        self.assertFalse(main.names_match("중앙이비인후과의원", "열린외과병원"))
        self.assertFalse(main.names_match("준이비인후과의원", "대구칠곡한의원"))
        self.assertFalse(main.names_match("준정형외과의원", "태평최선마취통증의학과의원"))

    def test_overlap_and_typo_level_names_match(self):
        self.assertTrue(main.names_match("생명마루한의원", "생명마루한의원 안산점"))
        self.assertTrue(main.names_match("성빈센트병원", "가톨릭대학교 성빈센트병원"))
        # 보험 청구명과 네이버 상호 표기가 1글자 다른 실제 사례(유사도 0.875)
        self.assertTrue(main.names_match("가라사대의원한의원", "가라사대한의원"))


class RegionMatchTest(unittest.TestCase):
    def test_region_tokens_extract_sido_sigungu_dong(self):
        profile = main.extract_region_profile("경기도 안산시 단원구 광덕3로 178, 301호 (고잔동, 화승타운)")
        self.assertEqual(profile["sido"], "경기")
        self.assertIn("안산", profile["districts"])
        self.assertIn("단원", profile["districts"])
        self.assertIn("고잔", profile["neighborhoods"])

    def test_same_name_different_city_rejected(self):
        self.assertFalse(
            main.region_matches("서울특별시 강남구 테헤란로 123 (역삼동)", "부산광역시 해운대구 센텀로 1 (우동)")
        )

    def test_matching_sigungu_accepted_even_with_short_sido(self):
        # D1 '경기도 수원시 ...' vs 네이버 '경기 수원시 ...' (시도 약칭 차이)
        self.assertTrue(main.region_matches("경기도 수원시 팔달구 중부대로 93, (지동)", "경기 수원시 팔달구 중부대로 93 성빈센트병원"))

    def test_empty_address_rejected(self):
        self.assertFalse(main.region_matches("경기도 안산시 단원구 광덕3로 178", ""))


class VerifyPlaceMatchTest(unittest.TestCase):
    TARGET_NAME = "중앙이비인후과의원"
    TARGET_ADDR = "경기도 안산시 단원구 광덕3로 178, 301호 (고잔동, 화승타운)"
    TARGET_PHONE = "031-506-1636"

    def test_exact_mismatch_joongang_vs_yeollin_rejected(self):
        """실제 사고 재현: 안산 중앙이비인후과의원 자리에 열린외과병원이 매칭된 경우"""
        fetched = {
            "name": "열린외과병원",
            "phone": "031-416-0714",
            "address": "경기도 안산시 단원구 화랑로 376, B1 일부, 2~4층 (고잔동)",
        }
        res = main.verify_place_match(self.TARGET_NAME, self.TARGET_ADDR, self.TARGET_PHONE, fetched)
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "name_mismatch")

    def test_exact_mismatch_through_apollo_html_rejected(self):
        html = apollo_place_html(
            name="열린외과병원",
            phone="031-416-0714",
            road_address="경기도 안산시 단원구 화랑로 376",
            address="경기도 안산시 단원구 고잔동 123-4",
            place_id="35751400",
        )
        res = main.verify_place_match(self.TARGET_NAME, self.TARGET_ADDR, self.TARGET_PHONE, html)
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "name_mismatch")
        self.assertEqual(res.identity["name"], "열린외과병원")

    def test_same_name_different_city_rejected(self):
        fetched = {
            "name": "중앙이비인후과의원",
            "phone": "",
            "address": "부산광역시 해운대구 센텀로 1, 2층 (우동)",
        }
        res = main.verify_place_match(self.TARGET_NAME, "서울특별시 강남구 테헤란로 123 (역삼동)", "", fetched)
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "region_mismatch")

    def test_phone_match_with_slight_name_suffix_passes(self):
        fetched = {
            "name": "생명마루한의원 안산점",
            "phone": "031-123-4567",
            "address": "경기도 안산시 단원구 어딘가",
        }
        res = main.verify_place_match("생명마루한의원", "경기도 안산시 단원구 중앙대로 1", "031-123-4567", fetched)
        self.assertTrue(res.ok)
        self.assertEqual(res.matched_by, "phone")

    def test_phone_match_even_if_region_text_missing(self):
        fetched = {"name": "다른표기한의원", "phone": "031-123-4567", "address": ""}
        res = main.verify_place_match("생명마루한의원", "경기도 안산시 단원구 중앙대로 1", "031-123-4567", fetched)
        self.assertTrue(res.ok)
        self.assertEqual(res.matched_by, "phone")

    def test_phone_differs_falls_back_to_name_and_region(self):
        fetched = {
            "name": "중앙이비인후과의원",
            "phone": "031-999-9999",
            "address": "경기도 안산시 단원구 광덕3로 178",
        }
        res = main.verify_place_match(self.TARGET_NAME, self.TARGET_ADDR, self.TARGET_PHONE, fetched)
        self.assertTrue(res.ok)
        self.assertEqual(res.matched_by, "name+region")

    def test_exact_name_and_matching_sigungu_without_phone_passes(self):
        fetched = {
            "name": "중앙이비인후과의원",
            "phone": None,
            "address": "대전광역시 중구 중앙로 149, 3층 302호 (은행동, 한솔그린타워)",
        }
        res = main.verify_place_match(
            "중앙이비인후과의원",
            "대전광역시 중구 중앙로 149, 3층 302호 (은행동, 한솔그린타워)",
            "",
            fetched,
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.matched_by, "name+region")

    def test_name_matches_but_region_missing_rejected(self):
        fetched = {"name": "중앙이비인후과의원", "phone": "", "address": ""}
        res = main.verify_place_match(self.TARGET_NAME, self.TARGET_ADDR, self.TARGET_PHONE, fetched)
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "region_mismatch")

    def test_missing_identity_is_safe_fail_closed(self):
        cases = ["", "<html></html>", "<html><body>빈 페이지</body></html>", {}, None, {"name": "", "phone": "", "address": ""}]
        for raw in cases:
            with self.subTest(raw=raw):
                res = main.verify_place_match(self.TARGET_NAME, self.TARGET_ADDR, self.TARGET_PHONE, raw)
                self.assertFalse(res.ok)
                self.assertEqual(res.reason, "unparseable_identity")

    def test_apollo_state_dict_accepted_directly(self):
        state = {
            "PlaceDetailBase:12863507": {
                "__typename": "PlaceDetailBase",
                "name": "중앙이비인후과의원",
                "phone": "042-255-6112",
                "roadAddress": "대전 중구 중앙로 149 한솔그린타워",
                "address": "대전 중구 은행동 1-1",
            }
        }
        res = main.verify_place_match(
            "중앙이비인후과의원", "대전광역시 중구 중앙로 149 (은행동)", "", state
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.matched_by, "name+region")

    def test_verified_with_pages_extraction(self):
        html = apollo_place_html(
            name="가라사대한의원",
            phone="042-826-7582",
            road_address="대전 유성구 반석로 16 반석크리닉빌딩",
            address="대전 유성구 반석동 638-6",
        )
        identity = main.extract_place_identity_from_pages(html, "", "본문 텍스트", "")
        res = main.verify_place_match(
            "가라사대의원한의원", "대전광역시 유성구 반석로 16, (반석동)", "042-826-7582", identity
        )
        self.assertTrue(res.ok)


class IdentityExtractionTest(unittest.TestCase):
    def test_apollo_place_detail_base_preferred(self):
        html = apollo_place_html()
        ident = main.extract_place_identity_from_html(html)
        self.assertEqual(ident["name"], "가라사대한의원")
        self.assertEqual(ident["phone"], "042-826-7582")
        self.assertIn("대전 유성구 반석로 16 반석크리닉빌딩", ident["address"])
        self.assertIn("대전 유성구 반석동 638-6", ident["address"])

    def test_og_title_cleans_naver_suffix_and_control_chars(self):
        html = '<html><head><meta property="og:title" content="가톨릭대학교 성빈센트병원 : 네이버\x1c"></head></html>'
        ident = main.extract_place_identity_from_html(html)
        self.assertEqual(ident["name"], "가톨릭대학교 성빈센트병원")

    def test_og_description_fallback_for_phone_and_address(self):
        html = (
            '<html><head><meta property="og:title" content="중앙이비인후과의원 : 네이버">'
            '<meta property="og:description" content="경기도 안산시 단원구 광덕3로 178 · 031-506-1636"></head></html>'
        )
        ident = main.extract_place_identity_from_html(html)
        self.assertEqual(ident["name"], "중앙이비인후과의원")
        self.assertEqual(ident["phone"], "031-506-1636")
        self.assertIn("안산시", ident["address"])

    def test_raw_text_fallback_fills_phone_and_address(self):
        text = "열린외과병원\n경기도 안산시 단원구 화랑로 376\n전화 031-416-0714"
        ident = main.extract_place_identity_from_pages("", "", text, "")
        self.assertEqual(ident["phone"], "031-416-0714")
        self.assertIn("안산시", ident["address"])
        self.assertEqual(ident["name"], "")

    def test_empty_inputs_do_not_crash(self):
        ident = main.extract_place_identity_from_pages()
        self.assertEqual(ident, {"name": "", "phone": "", "address": ""})
        ident2 = main.extract_place_identity_from_html("<html><script>window.__APOLLO_STATE__ = {broken;</script></html>")
        self.assertEqual(ident2, {"name": "", "phone": "", "address": ""})


class PickBestPlaceIdTest(unittest.TestCase):
    def test_single_candidate_still_returned(self):
        html = '<a href="https://m.place.naver.com/hospital/12345678/home">x</a>'
        self.assertEqual(main.pick_best_place_id(html, "중앙이비인후과의원", "경기도 안산시 단원구"), "12345678")

    def test_excluded_candidate_skipped(self):
        html = (
            '<a href="https://m.place.naver.com/hospital/11111111/home">열린외과병원</a>'
            '<a href="https://m.place.naver.com/hospital/22222222/home">중앙이비인후과의원</a>'
        )
        self.assertEqual(
            main.pick_best_place_id(html, "중앙이비인후과의원", "경기도 안산시 단원구", exclude_ids={"11111111"}),
            "22222222",
        )
        self.assertIsNone(main.pick_best_place_id(html, "중앙이비인후과의원", "경기도 안산시 단원구", exclude_ids={"11111111", "22222222"}))

    def test_scoring_prefers_matching_name_and_region(self):
        filler = "<div>" + ("결과목록 " * 200) + "</div>"
        html = (
            '<a href="https://m.place.naver.com/hospital/33333333/home"> 서울 강남구 어딘가 </a>'
            + filler
            + '<a href="https://m.place.naver.com/hospital/44444444/home"> 경기도 안산시 단원구 중앙이비인후과의원 </a>'
        )
        self.assertEqual(
            main.pick_best_place_id(html, "중앙이비인후과의원", "경기도 안산시 단원구 광덕3로 178"),
            "44444444",
        )


if __name__ == "__main__":
    unittest.main()
