import os
import re
import time
import json
import random
import requests
from playwright.sync_api import sync_playwright

# ---------------------------------------------------------------------------
# 1. 환경 변수 및 Cloudflare D1 설정
# ---------------------------------------------------------------------------
CF_ACCOUNT_ID = os.environ.get("CF_ACCOUNT_ID", "").strip()
CF_DATABASE_ID = os.environ.get("CF_DATABASE_ID", "").strip()
CF_API_TOKEN = os.environ.get("CF_API_TOKEN", "").strip()

D1_API_URL = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}/d1/database/{CF_DATABASE_ID}/query"
HEADERS = {
    "Authorization": f"Bearer {CF_API_TOKEN}",
    "Content-Type": "application/json"
}

def execute_d1_query(sql, params=None):
    if params is None:
        params = []
    payload = {"sql": sql, "params": params}
    try:
        res = requests.post(D1_API_URL, headers=HEADERS, json=payload, timeout=20)
        if res.status_code == 200:
            data = res.json()
            if data.get("success"):
                return data["result"][0].get("results", [])
            print(f"      ❌ [D1 에러] SQL 실패: {data.get('errors')}")
        else:
            print(f"      ❌ [D1 에러] HTTP [{res.status_code}]: {res.text[:200]}")
    except Exception as e:
        print(f"      ❌ [D1 예외] 통신 에러: {e}")
    return None

# ---------------------------------------------------------------------------
# 2. 검색 쿼리 빌더 & 지역 매칭 검증기
# ---------------------------------------------------------------------------
def normalize_hospital_name(name):
    clean = re.sub(r'\(주\)|\(유\)|(의료|재단|사단)?법인|(?:[가-힣]+)?의료재단|(?:[가-힣]+)?재단', '', name)
    return re.sub(r'\s+', ' ', clean).strip()

def build_search_queries(name, address):
    clean_name = normalize_hospital_name(name)
    addr_parts = address.split() if address else []
    
    province = addr_parts[0] if len(addr_parts) > 0 else ""
    city_gun = addr_parts[1] if len(addr_parts) > 1 else ""
    dong_eup = addr_parts[2] if len(addr_parts) > 2 else ""

    # 시/도 축약형 보정 (예: 서울특별시 -> 서울, 경기도 -> 경기)
    short_prov = re.sub(r'(특별자치시|특별자치도|특별시|광역시|도)$', '', province)

    queries = []
    if short_prov and city_gun:
        queries.append(f"{clean_name} {short_prov} {city_gun}")
    if city_gun and dong_eup:
        queries.append(f"{clean_name} {city_gun} {dong_eup}")
    if city_gun:
        queries.append(f"{clean_name} {city_gun}")
    if short_prov:
        queries.append(f"{clean_name} {short_prov}")
    queries.append(clean_name)

    seen = set()
    return [q for q in queries if q and not (q in seen or seen.add(q))]

def extract_region_tokens(address):
    """주소에서 오매칭 검증용 핵심 행정구역 토큰 추출"""
    if not address:
        return []
    tokens = []
    for part in address.split()[:3]:
        clean = re.sub(r'(특별자치시|특별자치도|특별시|광역시|시|군|구|읍|면|동)$', '', part)
        if len(clean) >= 2:
            tokens.append(clean)
    return tokens

def pick_best_place_id(html_content, target_name, target_address):
    """검색 결과 HTML에서 병원명과 지역이 일치하는 최적의 Place ID 선택"""
    candidates = re.findall(r'(?:hospital/|place/|data-id=")(\d{7,11})', html_content)
    if not candidates:
        return None

    # 중복 제거하되 노출 순서 유지
    unique_ids = list(dict.fromkeys(candidates))
    if len(unique_ids) == 1:
        return unique_ids[0]

    region_tokens = extract_region_tokens(target_address)
    clean_target = normalize_hospital_name(target_name).replace(" ", "")

    best_id = unique_ids[0]
    best_score = -1

    for pid in unique_ids[:5]:
        # 해당 ID 주변 600자 컨텍스트에서 이름/지역 일치도 점수 계산
        idx = html_content.find(pid)
        if idx == -1:
            continue
        snippet = re.sub(r'<[^>]+>', ' ', html_content[max(0, idx - 300):idx + 400])
        snippet_compact = snippet.replace(" ", "")

        score = 0
        if clean_target and clean_target in snippet_compact:
            score += 5
        for token in region_tokens:
            if token in snippet:
                score += 3

        if score > best_score:
            best_score = score
            best_id = pid

    return best_id

# ---------------------------------------------------------------------------
# 3. 텍스트 정제 및 구조화 JSON 파서 (Home + Information 병합)
# ---------------------------------------------------------------------------
def clean_naver_ui_text(text):
    if not text:
        return None
    text = re.sub(r'<[^>]+>', ' ', str(text))
    garbage_patterns = [
        r'정보\s*수정\s*제안하기',
        r'알고\s*계신\s*정보가\s*다르다면.*',
        r'홈\s*리뷰\s*사진\s*지도\s*주변\s*정보',
        r'(?:방문자|블로그)?\s*리뷰\s*\d*[건여]*',
        r'사진\s*\d*[건여]*',
        r'(?:거리뷰|내비게이션|길찾기|주변\s*정보|공유|저장|전화|톡톡|내용\s*더보기|접기|상세보기|제보|펼쳐보기)',
    ]
    for pattern in garbage_patterns:
        text = re.sub(pattern, ' ', text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text if len(text) >= 8 else None

def extract_apollo_objects(raw_html):
    if not raw_html:
        return {}
    patterns = [
        r'__APOLLO_STATE__\s*=\s*(\{.+?\});\s*(?:window\.|<\/script>)',
        r'__APOLLO_STATE__\s*=\s*(\{.+?\})<\/script>'
    ]
    for pat in patterns:
        match = re.search(pat, raw_html, re.DOTALL)
        if match:
            try:
                return json.loads(match.group(1))
            except Exception:
                continue
    return {}

def parse_merged_apollo_state(home_html, info_html):
    """홈과 정보탭의 Apollo JSON을 병합해 고밀도 의료기관 데이터 추출"""
    merged_data = {}
    merged_data.update(extract_apollo_objects(home_html))
    merged_data.update(extract_apollo_objects(info_html))

    if not merged_data:
        return None

    target_place = None
    for key, val in merged_data.items():
        if isinstance(val, dict) and any(k in key for k in ["HospitalBase", "Hospital:", "PlaceBase", "Place:"]):
            if "id" in val or "name" in val:
                target_place = val
                break

    if not target_place:
        for key, val in merged_data.items():
            if isinstance(val, dict) and "name" in val and ("businessHours" in val or "description" in val):
                target_place = val
                break

    if not target_place:
        return None

    result = {
        'raw_intro': None,
        'business_hours': None,
        'lunch_time': None,
        'conveniences': [],
        'keywords': [],
        'parking_info': None,
        'road_guide': None,
    }

    # 1. 소개글 & 찾아가는 길 & 주차 상세 추출
    intro_candidates = [
        target_place.get("description"),
        target_place.get("introduction"),
        target_place.get("microReview"),
    ]
    valid_intros = [clean_naver_ui_text(c) for c in intro_candidates if clean_naver_ui_text(c)]
    if valid_intros:
        # 가장 길고 상세한 소개문 선택
        result['raw_intro'] = max(valid_intros, key=len)

    road = clean_naver_ui_text(target_place.get("road") or target_place.get("wayToGo"))
    if road:
        result['road_guide'] = road

    parking = clean_naver_ui_text(target_place.get("parking") or target_place.get("parkingInfo"))
    if parking:
        result['parking_info'] = parking

    # 2. 편의시설 및 진료 키워드 추출
    conveniences = target_place.get("conveniences") or target_place.get("facilityInfo") or []
    if isinstance(conveniences, list):
        result['conveniences'] = [str(c).strip() for c in conveniences if c]

    keywords = target_place.get("keywords") or target_place.get("medicalSubjects") or []
    if isinstance(keywords, list):
        result['keywords'] = [str(k).strip() for k in keywords if k]

    # 3. 요일별 진료시간 & 휴게시간 정밀 파싱
    weekdays_order = ['월요일', '화요일', '수요일', '목요일', '금요일', '토요일', '일요일', '공휴일']
    parsed_hours = {}

    for k, v in merged_data.items():
        if isinstance(v, dict) and ("BusinessHour" in k or ("day" in v and ("startTime" in v or "isDayOff" in v))):
            day = v.get("day")
            if not day:
                continue
            day_kor = f"{day}요일" if not day.endswith("요일") and day != "공휴일" else day

            if v.get("isDayOff", False):
                parsed_hours[day_kor] = "정기휴무"
            else:
                start = v.get("startTime") or v.get("start") or ""
                end = v.get("endTime") or v.get("end") or ""
                desc_time = v.get("description") or ""
                if start and end:
                    parsed_hours[day_kor] = f"{start} ~ {end}"
                elif desc_time:
                    parsed_hours[day_kor] = desc_time

            break_time = v.get("breakTime") or v.get("breakStartTime")
            if break_time and not result['lunch_time']:
                if isinstance(break_time, str):
                    result['lunch_time'] = break_time
                elif isinstance(break_time, dict):
                    b_start = break_time.get("startTime", "")
                    b_end = break_time.get("endTime", "")
                    if b_start and b_end:
                        result['lunch_time'] = f"{b_start} ~ {b_end}"

    if parsed_hours:
        ordered_lines = [f"{d}: {parsed_hours[d]}" for d in weekdays_order if d in parsed_hours]
        for d, val in parsed_hours.items():
            if d not in weekdays_order:
                ordered_lines.append(f"{d}: {val}")
        if ordered_lines:
            result['business_hours'] = "\n".join(ordered_lines)

    return result

# ---------------------------------------------------------------------------
# 4. DOM 폴백 파서 & 고가치 요약 빌더
# ---------------------------------------------------------------------------
def parse_from_text_fallback(text):
    flags = {'raw_intro': None, 'business_hours': None, 'lunch_time': None}
    if not text:
        return flags

    intro_match = re.search(
        r'(?:병원소개|소개|진료안내)\s*(.*?)(?:영업시간|진료시간|휴무일|편의|전화번호|홈\s*리뷰|블로그|제보|정보\s*수정)',
        text,
        re.DOTALL
    )
    if intro_match:
        flags['raw_intro'] = clean_naver_ui_text(intro_match.group(1))

    weekdays = ['월요일', '화요일', '수요일', '목요일', '금요일', '토요일', '일요일']
    schedule = {}
    time_pattern = re.compile(
        r'(월|화|수|목|금|토|일)(?:요일)?\s*[:]?\s*'
        r'(\d{1,2}:\d{2}\s*[~–\-]\s*\d{1,2}:\d{2}|휴무|휴진|정기휴무)'
    )
    for m in time_pattern.finditer(text):
        day = f"{m.group(1)}요일"
        val = m.group(2).replace('–', '~').replace('-', '~').strip()
        if day not in schedule:
            schedule[day] = val

    formatted = [f"{d}: {schedule[d]}" for d in weekdays if d in schedule]
    if formatted:
        flags['business_hours'] = "\n".join(formatted)

    lunch_match = re.search(
        r'(?:휴게시간|점심시간|휴게|브레이크\s*타임)\s*[:]?\s*(\d{1,2}:\d{2})\s*[~–\-]\s*(\d{1,2}:\d{2})',
        text
    )
    if lunch_match:
        sh, eh = lunch_match.group(1), lunch_match.group(2)
        try:
            if 11 <= int(sh.split(':')[0]) <= 14:
                flags['lunch_time'] = f"{sh} ~ {eh}"
        except Exception:
            pass

    return flags

def build_enriched_description(apollo_res, fallback_intro):
    """find.haniw.com 상세 페이지에 바로 노출해도 가치 있는 구조화 소개문 생성"""
    sections = []

    main_intro = (apollo_res.get('raw_intro') if apollo_res else None) or fallback_intro
    if main_intro:
        sections.append(main_intro)

    if apollo_res:
        if apollo_res.get('keywords'):
            sections.append(f"[주요 진료] {', '.join(apollo_res['keywords'][:8])}")
        if apollo_res.get('conveniences'):
            sections.append(f"[편의시설] {', '.join(apollo_res['conveniences'][:8])}")
        if apollo_res.get('parking_info'):
            sections.append(f"[주차안내] {apollo_res['parking_info']}")
        if apollo_res.get('road_guide') and (not main_intro or apollo_res['road_guide'] not in main_intro):
            sections.append(f"[오시는길] {apollo_res['road_guide']}")

    combined = "\n".join(sections).strip()
    return combined if combined else None

def determine_hanbang_type(name, full_corpus):
    n = name.lower()
    if "한의원" in n or "한방병원" in n:
        return "한방"
    cooperation_keywords = r'(한양방|한·양방|양한방|한양방협진|한·양방협진|양·한방협진|협진병원|협진진료|의사·한의사|한의사·의사)'
    if re.search(cooperation_keywords, full_corpus):
        return "한양방"
    return "양방"

def analyze_hospital_data(home_text, info_text, home_html, info_html, name=""):
    flags = {
        'is_silbi': 0, 'has_chuna': 0, 'has_night': 0, 'has_365': 0,
        'has_yakchim': 0, 'is_cheopyak': 0, 'has_parking': 0,
        'has_ward': 0, 'is_traffic_acc': 0, 'business_hours': None, 'lunch_time': None,
        'description': None, 'is_hanbang': '양방',
        '_parser_source': 'DOM Fallback'
    }

    combined_text = f"{home_text or ''}\n{info_text or ''}".strip()
    combined_html = f"{home_html or ''}\n{info_html or ''}".strip()
    if not combined_text and not combined_html:
        return flags

    apollo_res = parse_merged_apollo_state(home_html, info_html)
    fallback_res = parse_from_text_fallback(combined_text)

    if apollo_res:
        flags['_parser_source'] = 'Apollo JSON (Home+Info)'
        flags['business_hours'] = apollo_res.get('business_hours') or fallback_res.get('business_hours')
        flags['lunch_time'] = apollo_res.get('lunch_time') or fallback_res.get('lunch_time')
    else:
        flags['business_hours'] = fallback_res.get('business_hours')
        flags['lunch_time'] = fallback_res.get('lunch_time')

    flags['description'] = build_enriched_description(apollo_res, fallback_res.get('raw_intro'))

    # 태그 판별용 정제 코퍼스 (메뉴 찌꺼기가 아닌 실제 소개/편의/키워드 중심)
    conveniences_str = " ".join(apollo_res.get('conveniences', [])) if apollo_res else ""
    keywords_str = " ".join(apollo_res.get('keywords', [])) if apollo_res else ""
    parking_str = (apollo_res.get('parking_info') or "") if apollo_res else ""
    signal_corpus = f"{name} {flags['description'] or ''} {conveniences_str} {keywords_str} {parking_str}".lower()

    flags['is_hanbang'] = determine_hanbang_type(name, f"{signal_corpus} {combined_text.lower()}")

    # 진료시간 기반 야간/365 판별
    biz_hours_str = flags['business_hours'] or ""
    night_found = any(int(h) >= 20 for h, _ in re.findall(r'~\s*(\d{1,2}):(\d{2})', biz_hours_str))
    flags['has_night'] = 1 if (night_found or "야간진료" in name) else 0

    has_sat = "토요일:" in biz_hours_str and "휴무" not in biz_hours_str.split("토요일:")[1].split("\n")[0]
    has_sun = "일요일:" in biz_hours_str and "휴무" not in biz_hours_str.split("일요일:")[1].split("\n")[0]
    flags['has_365'] = 1 if (has_sat and has_sun) or "365" in name else 0

    # 특화 진료 및 편의 플래그
    flags['has_parking'] = 1 if ('주차' in conveniences_str or '주차' in parking_str or '주차가능' in signal_corpus) else 0
    flags['has_ward'] = 1 if (('병원' in name and '의원' not in name) or re.search(r'(입원실|병상|입원집중)', signal_corpus)) else 0
    flags['has_chuna'] =
