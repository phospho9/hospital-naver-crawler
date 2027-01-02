import os
import re
import time
import json
import random
import requests
from difflib import SequenceMatcher
from html import unescape as _html_unescape
from typing import NamedTuple
from playwright.sync_api import sync_playwright

# ---------------------------------------------------------------------------
# 1. 환경 변수 및 Cloudflare D1 / Gemini 설정
# ---------------------------------------------------------------------------
CF_ACCOUNT_ID = os.environ.get("CF_ACCOUNT_ID", "").strip()
CF_DATABASE_ID = os.environ.get("CF_DATABASE_ID", "").strip()
CF_API_TOKEN = os.environ.get("CF_API_TOKEN", "").strip()

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip()
GEMINI_MAX_RETRIES = max(1, int(os.environ.get("GEMINI_MAX_RETRIES", "3")))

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

def execute_d1_write(sql, params=None):
    if params is None:
        params = []
    payload = {"sql": sql, "params": params}
    try:
        res = requests.post(D1_API_URL, headers=HEADERS, json=payload, timeout=20)
        if res.status_code == 200:
            data = res.json()
            if data.get("success"):
                return True
            print(f"      ❌ [D1 쓰기 실패] {data.get('errors')}")
        else:
            print(f"      ❌ [D1 쓰기 HTTP {res.status_code}] {res.text[:200]}")
    except Exception as e:
        print(f"      ❌ [D1 쓰기 예외] {e}")
    return False

# ---------------------------------------------------------------------------
# 2. 검색 쿼리 빌더 & 지역 매칭 검증기
# ---------------------------------------------------------------------------
PROVINCE_MAP = {
    "서울특별시": "서울", "부산광역시": "부산", "대구광역시": "대구",
    "인천광역시": "인천", "광주광역시": "광주", "대전광역시": "대전",
    "울산광역시": "울산", "세종특별자치시": "세종", "경기도": "경기",
    "강원특별자치도": "강원", "강원도": "강원",
    "충청북도": "충북", "충청남도": "충남",
    "전북특별자치도": "전북", "전라북도": "전북", "전라남도": "전남",
    "경상북도": "경북", "경상남도": "경남",
    "제주특별자치도": "제주",
}
SHORT_PROVINCES = set(PROVINCE_MAP.values())

def normalize_hospital_name(name):
    clean = re.sub(r'\(주\)|\(유\)|(의료|재단|사단)?법인|(?:[가-힣]+)?의료재단|(?:[가-힣]+)?재단', '', name)
    return re.sub(r'\s+', ' ', clean).strip()

def build_search_queries(name, address):
    clean_name = normalize_hospital_name(name)
    addr_parts = address.split() if address else []
    
    province = addr_parts[0] if len(addr_parts) > 0 else ""
    city_gun = addr_parts[1] if len(addr_parts) > 1 else ""
    dong_eup = addr_parts[2] if len(addr_parts) > 2 else ""

    short_prov = PROVINCE_MAP.get(province, re.sub(r'(특별자치시|특별자치도|특별시|광역시|도)$', '', province))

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

# ---------------------------------------------------------------------------
# 2-1. 오매칭 방지 가드 (플레이스 실신원 ↔ D1 대상 병원 최종 대조 · 순수 함수)
# ---------------------------------------------------------------------------
NAME_SIMILARITY_THRESHOLD = 0.8

_PHONE_SEARCH_RE = re.compile(
    r'(?<!\d)(?:'
    r'050\d[-.\s]\d{3,4}[-.\s]\d{4}'
    r'|0\d{1,2}[-.\s]\d{3,4}[-.\s]\d{4}'
    r'|0\d{9,10}'
    r'|1[5-9]\d{2}[-.\s]\d{4}'
    r'|1[5-9]\d{2}\d{4}'
    r')(?!\d)'
)


def normalize_place_name(name):
    """상호명 대조용 정규화: 법인 표기·기호·공백·지점 접미어 제거"""
    if not name:
        return ''
    s = normalize_hospital_name(str(name))
    s = re.sub(r'\(의\)|\(사\)|\(재\)|㈜|㈲|주식회사|유한회사|유한책임회사', '', s)
    s = re.sub(r'[\s\W_]+', '', s)
    # 지점 표기 제거 (예: '생명마루한의원안산점' -> '생명마루한의원')
    s = re.sub(
        r'^(.+?(?:의원|한의원|병원|한방병원|요양병원|치과병원|치과의원|의료원|보건소|센터|클리닉|약국))'
        r'[가-힣A-Za-z0-9]{1,6}(?:점|분원|별관)$',
        r'\1', s
    )
    return s


def names_match(target_name, fetched_name):
    """상호명 일치/강한 겹침 판정 (무관한 이름은 절대 통과되지 않게)"""
    a = normalize_place_name(target_name)
    b = normalize_place_name(fetched_name)
    if not a or not b:
        return False
    if a == b:
        return True
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    if len(shorter) >= 4 and shorter in longer:
        return True
    return SequenceMatcher(None, a, b).ratio() >= NAME_SIMILARITY_THRESHOLD


def normalize_phone_digits(phone):
    """전화번호에서 숫자만 남김 (첫 번째 전화번호 토큰 기준)"""
    if not phone:
        return ''
    s = str(phone)
    m = _PHONE_SEARCH_RE.search(s)
    if m:
        return re.sub(r'\D', '', m.group(0))
    return re.sub(r'\D', '', s)


def phones_match(target_phone, fetched_phone):
    """양쪽 전화번호가 모두 있을 때 전체 자리 또는 끝 8자리 이상 일치하면 같은 번호"""
    a = normalize_phone_digits(target_phone)
    b = normalize_phone_digits(fetched_phone)
    if len(a) < 7 or len(b) < 7:
        return False
    if a == b:
        return True
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    return len(shorter) >= 8 and longer.endswith(shorter)


def find_phone_in_text(text):
    if not text:
        return ''
    m = _PHONE_SEARCH_RE.search(str(text))
    return m.group(0).strip() if m else ''


def _shorten_province(part):
    if not part:
        return ''
    p = str(part).strip().strip(',')
    if p in PROVINCE_MAP:
        return PROVINCE_MAP[p]
    if p in SHORT_PROVINCES:
        return p
    if len(p) >= 2 and re.search(r'(특별자치시|특별자치도|특별시|광역시|도)$', p):
        short = re.sub(r'(특별자치시|특별자치도|특별시|광역시|도)$', '', p)
        return short if len(short) >= 2 else ''
    return ''


def extract_region_profile(address):
    """주소 문자열에서 시도 / 시·군·구 / 동·읍·면 토큰을 분리"""
    profile = {'sido': '', 'districts': [], 'neighborhoods': []}
    if not address:
        return profile
    text = str(address).strip()
    parts = text.split()
    if not parts:
        return profile
    profile['sido'] = _shorten_province(parts[0].strip(','))
    for part in parts[1:4]:
        clean_part = part.strip(',()')
        if len(clean_part) >= 2 and re.search(r'(시|군|구)$', clean_part):
            tok = re.sub(r'(특별자치시|특별시|광역시|시|군|구)$', '', clean_part)
            if len(tok) >= 2:
                candidate = tok
            else:
                # '중구'·'동구'처럼 한 글자 지명은 구 접미어를 포함해 통째로 유지(오탐 방지)
                candidate = clean_part
            if candidate != profile['sido'] and candidate not in profile['districts']:
                profile['districts'].append(candidate)
    for m in re.finditer(r'(?:\(|,|\s)([가-힣]{1,5}(?:동|읍|면))(?=[,\s\)]|$)', text):
        raw = m.group(1)
        tok = re.sub(r'(동|읍|면)$', '', raw)
        candidate = tok if len(tok) >= 2 else raw
        if candidate not in profile['neighborhoods']:
            profile['neighborhoods'].append(candidate)
    return profile


def extract_region_tokens(address):
    """주소에서 오매칭 검증·후보 점수용 핵심 행정구역 토큰 추출 (시도 + 시·군·구 + 동·읍·면)"""
    profile = extract_region_profile(address)
    tokens = []
    if profile['sido']:
        tokens.append(profile['sido'])
    tokens.extend(profile['districts'])
    tokens.extend(profile['neighborhoods'])
    return tokens


def region_matches(target_address, fetched_address):
    """대상 주소의 시·군·구/동·읍·면 토큰이 수집한 주소(또는 텍스트)에 최소 1개 존재하는지 검사"""
    if not target_address or not fetched_address:
        return False
    target_profile = extract_region_profile(target_address)
    tokens = target_profile['districts'] + target_profile['neighborhoods']
    if not tokens:
        return False
    fetched_text = re.sub(r'\s+', '', str(fetched_address))
    if not fetched_text:
        return False
    fetched_profile = extract_region_profile(fetched_address)
    ts, fs = target_profile['sido'], fetched_profile['sido']
    if ts and fs and ts != fs and ts not in fs and fs not in ts:
        # 시도가 명확히 다르면 동명 시·군·구 오탐 방지
        return False
    return any(tok in fetched_text for tok in tokens)


def pick_best_place_id(html_content, target_name, target_address, exclude_ids=None):
    """검색 결과 HTML에서 병원명과 지역이 일치하는 최적의 Place ID 선택.
    후보가 1개여도 점수 계산을 건너뛰지 않으며, 최종 신원 검증은 verify_place_match가 담당한다."""
    candidates = re.findall(r'(?:hospital/|place/|data-id=")(\d{7,11})', html_content or '')
    excluded = set(exclude_ids or ())
    unique_ids = [pid for pid in dict.fromkeys(candidates) if pid not in excluded]
    if not unique_ids:
        return None

    region_tokens = extract_region_tokens(target_address)
    clean_target = normalize_place_name(target_name)

    best_id = unique_ids[0]
    best_score = -1

    for pid in unique_ids[:5]:
        idx = html_content.find(pid)
        if idx == -1:
            continue
        snippet = re.sub(r'<[^>]+>', ' ', html_content[max(0, idx - 300):idx + 400])
        snippet_compact = re.sub(r'[\s\W_]+', '', snippet)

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


def _extract_meta_content(html_content, prop):
    if not html_content:
        return ''
    patterns = (
        rf'<meta[^>]+(?:property|name)=["\']{re.escape(prop)}["\'][^>]*?content=["\']([^"\']*)["\']',
        rf'<meta[^>]+content=["\']([^"\']*)["\'][^>]*?(?:property|name)=["\']{re.escape(prop)}["\']',
    )
    for pat in patterns:
        m = re.search(pat, html_content, re.IGNORECASE | re.DOTALL)
        if m:
            return _html_unescape(m.group(1)).strip()
    return ''


def _clean_meta_title(raw):
    if not raw:
        return ''
    s = re.sub(r'[\x00-\x1f\x7f]+', ' ', str(raw))
    s = _html_unescape(s).strip()
    s = re.sub(r'\s*(?::|\||-)\s*네이버.*$', '', s).strip()
    s = re.sub(r'\s*-\s*Naver.*$', '', s, flags=re.IGNORECASE).strip()
    return s


def _first_str_field(obj, fields):
    if not isinstance(obj, dict):
        return ''
    for field in fields:
        val = obj.get(field)
        if isinstance(val, str) and val.strip() and val.strip().lower() not in ('none', 'null'):
            return val.strip()
        if isinstance(val, dict):
            for sub in ('name', 'value', 'text', 'phone', 'tel', 'number', 'roadAddress', 'address', 'jibunAddress', 'fullAddress'):
                sub_val = val.get(sub)
                if isinstance(sub_val, str) and sub_val.strip() and sub_val.strip().lower() not in ('none', 'null'):
                    return sub_val.strip()
    return ''


def extract_identity_from_apollo_state(state):
    """Apollo 상태에서 메인 장소(PlaceDetailBase 등)의 실제 상호·전화·주소 추출"""
    identity = {'name': '', 'phone': '', 'address': ''}
    if not isinstance(state, dict) or not state:
        return identity

    candidates = []
    # 1) placeDetail(...) -> base.__ref (메인 장소 기본객체)
    for key, val in state.items():
        if not isinstance(val, dict):
            continue
        if 'placeDetail(' in str(key) or val.get('__typename') == 'PlaceDetail':
            base_ref = val.get('base')
            if isinstance(base_ref, dict) and base_ref.get('__ref'):
                base = state.get(base_ref['__ref'])
                if isinstance(base, dict):
                    candidates.append(base)
    # 2) PlaceDetailBase / PlaceBase / HospitalBase 등 기본객체 키
    for key, val in state.items():
        if not isinstance(val, dict):
            continue
        typename = str(val.get('__typename') or '')
        if str(key).startswith(('PlaceDetailBase:', 'PlaceBase:', 'HospitalBase:', 'Hospital:', 'Place:')) or typename in (
            'PlaceDetailBase', 'PlaceBase', 'HospitalBase'
        ):
            if val not in candidates:
                candidates.append(val)

    for obj in candidates:
        if not identity['name']:
            identity['name'] = _first_str_field(obj, ('name', 'fullName', 'title', 'placeName', 'koName'))
        if not identity['phone']:
            identity['phone'] = _first_str_field(obj, ('phone', 'phoneInfo', 'tel', 'telephone', 'phoneNumber', 'virtualPhone'))
        if not identity['address']:
            addrs = []
            for field in ('roadAddress', 'fullAddress', 'address', 'jibunAddress', 'addressInfo', 'addr', 'koRoadAddress'):
                val = _first_str_field(obj, (field,))
                if val and val not in addrs:
                    addrs.append(val)
            identity['address'] = ' | '.join(addrs)
        if all(identity.values()):
            break
    return identity


def extract_place_identity_from_html(html_content):
    """플레이스 HTML 한 장에서 신원 추출 (Apollo 우선 → og:title/og:description 폴백)"""
    identity = {'name': '', 'phone': '', 'address': ''}
    if not html_content:
        return identity
    apollo = extract_apollo_objects(html_content)
    if apollo:
        from_apollo = extract_identity_from_apollo_state(apollo)
        for k in identity:
            if from_apollo.get(k):
                identity[k] = from_apollo[k]

    if not identity['name']:
        og_title = _extract_meta_content(html_content, 'og:title')
        if og_title:
            identity['name'] = _clean_meta_title(og_title)
        else:
            m = re.search(r'<title[^>]*>(.*?)</title>', html_content, re.IGNORECASE | re.DOTALL)
            if m:
                identity['name'] = _clean_meta_title(m.group(1))

    og_desc = _extract_meta_content(html_content, 'og:description') or _extract_meta_content(html_content, 'description')
    if not identity['phone'] and og_desc:
        identity['phone'] = find_phone_in_text(og_desc)
    if not identity['address'] and og_desc:
        identity['address'] = og_desc
    return identity


def extract_place_identity_from_raw_text(raw_text):
    """HTML 메타/Apollo로 못 채운 항목의 최후 폴백: 본문 텍스트 앞부분에서 전화번호·주소 단서 확보"""
    identity = {'name': '', 'phone': '', 'address': ''}
    if not raw_text:
        return identity
    text = str(raw_text)
    identity['phone'] = find_phone_in_text(text)
    identity['address'] = text[:2000]
    return identity


def extract_place_identity_from_pages(home_html='', info_html='', home_text='', info_text=''):
    """홈·정보탭 HTML(Apollo·og 메타) 우선, 부족하면 본문 텍스트 앞부분으로 보완해 신원 병합"""
    identity = {'name': '', 'phone': '', 'address': ''}
    address_candidates = []
    for html_content in (home_html, info_html):
        if not html_content:
            continue
        part = extract_place_identity_from_html(html_content)
        if not identity['name'] and part['name']:
            identity['name'] = part['name']
        if not identity['phone'] and part['phone']:
            identity['phone'] = part['phone']
        if part['address']:
            address_candidates.append(part['address'])
    for raw_text in (home_text, info_text):
        if not raw_text:
            continue
        part = extract_place_identity_from_raw_text(raw_text)
        if not identity['phone'] and part['phone']:
            identity['phone'] = part['phone']
        if part['address']:
            address_candidates.append(part['address'])

    seen = set()
    ordered = []
    for cand in address_candidates:
        cand = str(cand).strip()
        if cand and cand not in seen:
            seen.add(cand)
            ordered.append(cand)
    identity['address'] = ' | '.join(ordered)
    return identity


def _coerce_place_identity(source):
    """verify_place_match의 4번째 인자(신원 dict / Apollo dict / HTML / 원문 텍스트 / 리스트)를 신원 dict로 정규화"""
    empty = {'name': '', 'phone': '', 'address': ''}
    if source is None:
        return empty
    if isinstance(source, dict):
        is_apollo_state = any(
            str(k).startswith(('PlaceDetailBase:', 'PlaceBase:', 'HospitalBase:', 'placeDetail(')) for k in source
        )
        if not is_apollo_state and any(k in source for k in ('name', 'phone', 'address')):
            return {
                'name': str(source.get('name') or '').strip(),
                'phone': str(source.get('phone') or '').strip(),
                'address': str(source.get('address') or '').strip(),
            }
        return extract_identity_from_apollo_state(source)
    if isinstance(source, (list, tuple)):
        return extract_place_identity_from_pages(*source)
    if isinstance(source, str):
        if '<' in source:
            return extract_place_identity_from_html(source)
        return extract_place_identity_from_raw_text(source)
    return empty


class PlaceMatchResult(NamedTuple):
    ok: bool
    reason: str
    matched_by: str
    identity: dict


def verify_place_match(target_name, target_address, target_phone, apollo_or_text_identity):
    """수집한 네이버 플레이스가 D1 대상 병원과 '같은 곳'인지 최종 대조하는 순수 함수.

    판정 규칙(우선순위):
      1) 전화번호 일치(가장 강한 증거): 양쪽 전화번호의 숫자만 남겨 전체 또는 끝 8자리 이상이
         일치하면 상호명 표기가 살짝 달라도(예: '생명마루한의원' vs '생명마루한의원 안산점') 통과.
      2) 전화번호가 없거나 다르면: (상호명 일치) AND (지역 일치)를 모두 만족해야 통과.
         - 상호명: 법인표기·기호·공백·지점 접미어 제거 후 완전 일치 / 포함(4자 이상) / 유사도 0.8 이상.
         - 지역: 대상 주소의 시·군·구 또는 동·읍·면 토큰이 수집 주소(또는 본문 텍스트)에 최소 1개 존재
           (시도가 명확히 다르면 다른 지역 동명 병원으로 보고 거절).
      3) 수집한 신원을 하나도 해석할 수 없으면(빈 HTML 등) fail-closed로 거절한다.
         오매칭으로 D1을 덮어쓰는 것보다 이번 갱신을 건너뛰는 편이 안전하다.
    """
    identity = _coerce_place_identity(apollo_or_text_identity)
    fetched_name = (identity.get('name') or '').strip()
    fetched_phone = (identity.get('phone') or '').strip()
    fetched_address = (identity.get('address') or '').strip()

    if not (fetched_name or fetched_phone or fetched_address):
        return PlaceMatchResult(False, 'unparseable_identity', '', identity)

    if target_phone and fetched_phone and phones_match(target_phone, fetched_phone):
        return PlaceMatchResult(True, 'phone_match', 'phone', identity)

    if not fetched_name:
        return PlaceMatchResult(False, 'missing_fetched_name', '', identity)
    if not names_match(target_name, fetched_name):
        return PlaceMatchResult(False, 'name_mismatch', '', identity)
    if not region_matches(target_address, fetched_address):
        return PlaceMatchResult(False, 'region_mismatch', '', identity)
    return PlaceMatchResult(True, 'name_and_region_match', 'name+region', identity)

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

# ---------------------------------------------------------------------------
# 3-1. 리뷰 수 추출 (방문자 리뷰 / 블로그 리뷰) — 추가 요청 없이 이미 받은 HTML·텍스트에서만 파싱
# ---------------------------------------------------------------------------
REVIEW_TEXT_PATTERNS = {
    'visitor_review_count': re.compile(r'방문자\s*리뷰\s*([\d,]+\+?)'),
    'blog_review_count': re.compile(r'블로그\s*리뷰\s*([\d,]+\+?)'),
}

def parse_review_count(value):
    """'1,234' / '999+' / '12건' / 1234 → int. 비어 있거나 해석 불가면 None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not value.is_integer():
            return None
        return int(value) if value >= 0 else None
    s = str(value).strip()
    if s.startswith('-'):
        return None
    match = re.search(r'\d[\d,]*', s)
    if not match:
        return None
    try:
        count = int(match.group(0).replace(',', ''))
    except ValueError:
        return None
    return count if count >= 0 else None

def _pick_first_count(obj, fields):
    if not isinstance(obj, dict):
        return None
    for field in fields:
        if field in obj:
            parsed = parse_review_count(obj.get(field))
            if parsed is not None:
                return parsed
    return None

def extract_review_counts_from_apollo(merged_data):
    """Apollo 상태에서 메인 장소 객체의 리뷰 수만 추출 (DirectoriesItem 등 하위 목록 항목 제외)"""
    if not merged_data:
        return None, None

    place_detail = None
    for key, val in merged_data.items():
        if not isinstance(val, dict):
            continue
        if key.startswith('placeDetail('):
            place_detail = val
            break
        for sub_key, sub_val in val.items():
            if isinstance(sub_val, dict) and sub_key.startswith('placeDetail('):
                place_detail = sub_val
                break
        if place_detail:
            break

    base_obj = None
    blog = None
    if place_detail:
        base_ref = place_detail.get('base')
        if isinstance(base_ref, dict) and base_ref.get('__ref'):
            base_obj = merged_data.get(base_ref['__ref'])
        # 화면·og:description에 노출되는 블로그 리뷰 수
        fsas = place_detail.get('fsasReviews')
        if isinstance(fsas, dict):
            blog = parse_review_count(fsas.get('total'))

    if base_obj is None:
        for key, val in merged_data.items():
            if not isinstance(val, dict):
                continue
            if re.match(r'^(?:PlaceDetailBase|HospitalBase|PlaceBase|Place):', key) and ('name' in val or 'id' in val):
                base_obj = val
                break

    visitor = _pick_first_count(base_obj, ('visitorReviewsTotal', 'visitorReviewCount', 'visitorReviews'))
    if blog is None:
        blog = _pick_first_count(base_obj, ('cafeBlogReviewsTotal', 'blogCafeReviewCount', 'blogReviewCount'))

    if visitor is None:
        for key, val in merged_data.items():
            if isinstance(val, dict) and ('VisitorReviewStatsResult' in key or val.get('__typename') == 'VisitorReviewStatsResult'):
                review = val.get('review')
                if isinstance(review, dict):
                    visitor = parse_review_count(review.get('totalCount'))
                    if visitor is not None:
                        break

    if visitor is None or blog is None:
        for key, val in merged_data.items():
            if not isinstance(val, dict):
                continue
            if key.startswith(('DirectoriesItem:', 'FsasReview:', 'PlaceDetailTopPhotoItem:')):
                continue
            if visitor is None:
                visitor = _pick_first_count(val, ('visitorReviewsTotal', 'visitorReviewCount'))
            if blog is None:
                blog = _pick_first_count(val, ('cafeBlogReviewsTotal', 'blogReviewCount'))
            if visitor is not None and blog is not None:
                break

    return visitor, blog

def extract_review_counts_from_text(*raw_texts):
    visitor = None
    blog = None
    for raw in raw_texts:
        if not raw:
            continue
        if visitor is None:
            match = REVIEW_TEXT_PATTERNS['visitor_review_count'].search(raw)
            if match:
                visitor = parse_review_count(match.group(1))
        if blog is None:
            match = REVIEW_TEXT_PATTERNS['blog_review_count'].search(raw)
            if match:
                blog = parse_review_count(match.group(1))
        if visitor is not None and blog is not None:
            break
    return visitor, blog

def extract_review_counts(home_text, info_text, home_html, info_html):
    merged = {}
    merged.update(extract_apollo_objects(home_html))
    merged.update(extract_apollo_objects(info_html))
    visitor, blog = extract_review_counts_from_apollo(merged)
    if visitor is None or blog is None:
        text_visitor, text_blog = extract_review_counts_from_text(home_html, info_html, home_text, info_text)
        if visitor is None:
            visitor = text_visitor
        if blog is None:
            blog = text_blog
    return visitor, blog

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

    intro_candidates = [
        target_place.get("description"),
        target_place.get("introduction"),
        target_place.get("microReview"),
    ]
    valid_intros = [clean_naver_ui_text(c) for c in intro_candidates if clean_naver_ui_text(c)]
    if valid_intros:
        result['raw_intro'] = max(valid_intros, key=len)

    road = clean_naver_ui_text(target_place.get("road") or target_place.get("wayToGo"))
    if road:
        result['road_guide'] = road

    parking = clean_naver_ui_text(target_place.get("parking") or target_place.get("parkingInfo"))
    if parking:
        result['parking_info'] = parking

    conveniences = target_place.get("conveniences") or target_place.get("facilityInfo") or []
    if isinstance(conveniences, list):
        result['conveniences'] = [str(c).strip() for c in conveniences if c]

    keywords = target_place.get("keywords") or target_place.get("medicalSubjects") or []
    if isinstance(keywords, list):
        result['keywords'] = [str(k).strip() for k in keywords if k]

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
        'visitor_review_count': None, 'blog_review_count': None,
        '_parser_source': 'DOM Fallback'
    }

    combined_text = f"{home_text or ''}\n{info_text or ''}".strip()
    combined_html = f"{home_html or ''}\n{info_html or ''}".strip()
    if not combined_text and not combined_html:
        return flags

    apollo_res = parse_merged_apollo_state(home_html, info_html)
    fallback_res = parse_from_text_fallback(combined_text)

    visitor_review_count, blog_review_count = extract_review_counts(home_text, info_text, home_html, info_html)
    flags['visitor_review_count'] = visitor_review_count
    flags['blog_review_count'] = blog_review_count

    if apollo_res:
        flags['_parser_source'] = 'Apollo JSON (Home+Info)'
        flags['business_hours'] = apollo_res.get('business_hours') or fallback_res.get('business_hours')
        flags['lunch_time'] = apollo_res.get('lunch_time') or fallback_res.get('lunch_time')
    else:
        flags['business_hours'] = fallback_res.get('business_hours')
        flags['lunch_time'] = fallback_res.get('lunch_time')

    flags['description'] = build_enriched_description(apollo_res, fallback_res.get('raw_intro'))

    conveniences_str = " ".join(apollo_res.get('conveniences', [])) if apollo_res else ""
    keywords_str = " ".join(apollo_res.get('keywords', [])) if apollo_res else ""
    parking_str = (apollo_res.get('parking_info') or "") if apollo_res else ""
    signal_corpus = f"{name} {flags['description'] or ''} {conveniences_str} {keywords_str} {parking_str}".lower()

    flags['is_hanbang'] = determine_hanbang_type(name, f"{signal_corpus} {combined_text.lower()}")

    biz_hours_str = flags['business_hours'] or ""
    night_found = any(int(h) >= 20 for h, _ in re.findall(r'~\s*(\d{1,2}):(\d{2})', biz_hours_str))
    flags['has_night'] = 1 if (night_found or "야간진료" in name) else 0

    has_sat = "토요일:" in biz_hours_str and "휴무" not in biz_hours_str.split("토요일:")[1].split("\n")[0]
    has_sun = "일요일:" in biz_hours_str and "휴무" not in biz_hours_str.split("일요일:")[1].split("\n")[0]
    flags['has_365'] = 1 if (has_sat and has_sun) or "365" in name else 0

    flags['has_parking'] = 1 if ('주차' in conveniences_str or '주차' in parking_str or '주차가능' in signal_corpus) else 0
    flags['has_ward'] = 1 if (('병원' in name and '의원' not in name) or re.search(r'(입원실|병상|입원집중)', signal_corpus)) else 0
    flags['has_chuna'] = 1 if re.search(r'(추나|척추교정|골반교정)', signal_corpus) else 0
    flags['has_yakchim'] = 1 if re.search(r'(약침|봉침|봉약침)', signal_corpus) else 0
    flags['is_cheopyak'] = 1 if re.search(r'(첩약|한약|보약|공진단|경옥고)', signal_corpus) else 0
    flags['is_traffic_acc'] = 1 if re.search(r'(교통사고|자동차보험|자보|후유증)', signal_corpus) else 0
    flags['is_silbi'] = 1 if re.search(r'(도수치료|체외충격파|실비|실손)', signal_corpus) else 0

    return flags

# ---------------------------------------------------------------------------
# 4-1. Gemini 구조화 정제 (지수 백오프 재시도 + 규칙 기반 폴백)
# ---------------------------------------------------------------------------
GEMINI_RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "is_hanbang": {"type": "STRING", "enum": ["한방", "한양방", "양방"]},
        "business_hours": {"type": "STRING", "nullable": True},
        "lunch_time": {"type": "STRING", "nullable": True},
        "description": {"type": "STRING", "nullable": True},
        "is_silbi": {"type": "INTEGER"},
        "has_chuna": {"type": "INTEGER"},
        "has_night": {"type": "INTEGER"},
        "has_365": {"type": "INTEGER"},
        "has_yakchim": {"type": "INTEGER"},
        "is_cheopyak": {"type": "INTEGER"},
        "has_parking": {"type": "INTEGER"},
        "has_ward": {"type": "INTEGER"},
        "is_traffic_acc": {"type": "INTEGER"},
    },
    "required": [
        "is_hanbang", "business_hours", "lunch_time", "description",
        "is_silbi", "has_chuna", "has_night", "has_365",
        "has_yakchim", "is_cheopyak", "has_parking", "has_ward", "is_traffic_acc"
    ],
}

def _normalize_escaped_newlines(text):
    if text is None:
        return None
    s = str(text).replace("\r\n", "\n").replace("\r", "\n")
    # JSON 문자열에서 이중 이스케이프된 \n / \t 복원 (실제 줄바꿈은 보존)
    s = s.replace("\\n", "\n").replace("\\t", " ")
    return s

def normalize_gemini_time_range(text):
    if not text:
        return None
    s = _normalize_escaped_newlines(text)
    # 시각 범위(HH:MM - HH:MM, 9:00–18:00 등)만 ' ~ '로 통일 (전화번호/층수/날짜 보호)
    s = re.sub(
        r'(\d{1,2}:\d{2})\s*[~\-–—~]+\s*(\d{1,2}:\d{2})',
        r'\1 ~ \2',
        s,
    )
    lines = [re.sub(r'[ \t]+', ' ', line).strip() for line in s.split("\n")]
    lines = [line for line in lines if line]
    return "\n".join(lines) if lines else None

def normalize_gemini_description(text):
    if not text:
        return None
    s = _normalize_escaped_newlines(text)
    s = re.sub(
        r'(\d{1,2}:\d{2})\s*[~\-–—~]+\s*(\d{1,2}:\d{2})',
        r'\1 ~ \2',
        s,
    )
    lines = [re.sub(r'[ \t]+', ' ', line).strip() for line in s.split("\n")]
    lines = [line for line in lines if line]
    return "\n".join(lines) if lines else None

def refine_hospital_data_with_gemini(name, address, home_text, info_text, fallback_flags):
    if not GEMINI_API_KEY:
        return fallback_flags

    clipped_home = (home_text or "")[:3500]
    clipped_info = (info_text or "")[:3500]
    if not clipped_home and not clipped_info:
        return fallback_flags


    prompt = (
        "너는 대한민국 의료기관 디렉토리(find.haniw.com) 데이터 편집자다.\n"
        "아래 크롤링 원문만 근거로 병원 정보를 깔끔하게 정리해 JSON으로만 답하라. 원문에 없는 사실 추측·창작 금지.\n"
        "- business_hours: '**월요일:** 09:00 ~ 18:00' 형태의 줄바꿈 문자열(없으면 null)\n"
        "- lunch_time: '13:00 ~ 14:00' 형태(없으면 null)\n"
        "- description: 소개 1~2문장 + 필요 시 [주요 진료], [편의시설], [주차안내], [오시는길]을 간결히 나열. "
        "핵심 소제목([주요 진료] 등)과 진료시간·휴진일·전화번호 같은 중요 정보는 마크다운 볼드(**텍스트**)로 가볍게 강조하고 줄바꿈(\\n)으로 구분할 것\n"
        "- 플래그(is_silbi, has_chuna, has_night, has_365, has_yakchim, is_cheopyak, has_parking, has_ward, is_traffic_acc)는 0 또는 1\n"
        f"병원명: {name}\n주소: {address or '미상'}\n"
        f"[초안참고] is_hanbang={fallback_flags.get('is_hanbang')}, lunch={fallback_flags.get('lunch_time')}\n"
        f"[홈텍스트]\n{clipped_home}\n[정보텍스트]\n{clipped_info}"
    )

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    headers = {
        "x-goog-api-key": GEMINI_API_KEY,
        "Content-Type": "application/json",
    }
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
            "responseSchema": GEMINI_RESPONSE_SCHEMA,
        },
    }

    for attempt in range(1, GEMINI_MAX_RETRIES + 1):
        try:
            res = requests.post(url, headers=headers, json=payload, timeout=25)
            if res.status_code == 200:
                data = res.json()
                raw_text = (
                    data.get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [{}])[0]
                    .get("text", "")
                )
                parsed = json.loads(raw_text)

                merged = dict(fallback_flags)
                if parsed.get("is_hanbang") in ("한방", "한양방", "양방"):
                    merged["is_hanbang"] = parsed["is_hanbang"]

                norm_hours = normalize_gemini_time_range(parsed.get("business_hours"))
                if norm_hours:
                    merged["business_hours"] = norm_hours

                norm_lunch = normalize_gemini_time_range(parsed.get("lunch_time"))
                if norm_lunch:
                    merged["lunch_time"] = norm_lunch

                norm_desc = normalize_gemini_description(parsed.get("description"))
                if norm_desc:
                    merged["description"] = norm_desc

                for k in (
                    "is_silbi", "has_chuna", "has_night", "has_365",
                    "has_yakchim", "is_cheopyak", "has_parking", "has_ward", "is_traffic_acc"
                ):
                    if k in parsed:
                        merged[k] = 1 if int(parsed[k]) == 1 else 0

                merged["_parser_source"] = f"{fallback_flags.get('_parser_source')} + Gemini ({GEMINI_MODEL})"
                return merged

            if res.status_code in (429, 500, 502, 503, 504):
                wait = min(20.0, (2 ** attempt) + random.uniform(0.3, 1.2))
                print(f"      ↻ [Gemini 재시도 {attempt}/{GEMINI_MAX_RETRIES}] HTTP {res.status_code} -> {wait:.1f}초 대기")
                time.sleep(wait)
                continue

            print(f"      ⚠️ [Gemini 비재시도 오류] HTTP {res.status_code} -> 폴백 사용")
            return fallback_flags
        except Exception as e:
            if attempt < GEMINI_MAX_RETRIES:
                wait = min(20.0, (2 ** attempt) + random.uniform(0.3, 1.2))
                print(f"      ↻ [Gemini 재시도 {attempt}/{GEMINI_MAX_RETRIES}] {type(e).__name__} -> {wait:.1f}초 대기")
                time.sleep(wait)
            else:
                print(f"      ⚠️ [Gemini 최종 실패] {type(e).__name__} -> 폴백 사용")

    return fallback_flags

# ---------------------------------------------------------------------------
# 5. Playwright 수집 엔진
# ---------------------------------------------------------------------------
def crawl_naver_place(query, target_name, target_address, page, target_phone='', exclude_ids=None):
    search_url = f"https://m.search.naver.com/search.naver?query={query}"
    try:
        page.goto(search_url, timeout=15000, wait_until="domcontentloaded")
        page.wait_for_timeout(random.randint(900, 1400))

        search_html = page.content()
        place_id = pick_best_place_id(search_html, target_name, target_address, exclude_ids)

        if not place_id:
            print("      🔸 [ID 미탐지] 검색 결과 내 일치 Place ID 없음")
            return None

        print(f"      🔹 [ID 매칭 성공] Place ID: {place_id}")
        navermap_url = f"https://m.place.naver.com/hospital/{place_id}/home"

        # 1) Home 탭 수집
        page.goto(navermap_url, timeout=15000, wait_until="domcontentloaded")
        page.wait_for_timeout(random.randint(1000, 1500))

        for selector in ["text=펼쳐보기", "text=영업시간", "[aria-expanded='false']"]:
            try:
                loc = page.locator(selector)
                for i in range(min(loc.count(), 2)):
                    loc.nth(i).click(timeout=600)
                    page.wait_for_timeout(200)
            except Exception:
                pass

        home_text = page.inner_text("body")
        home_html = page.content()

        # 2) Information 탭 수집
        info_text, info_html = "", ""
        try:
            page.goto(f"https://m.place.naver.com/hospital/{place_id}/information", timeout=12000, wait_until="domcontentloaded")
            page.wait_for_timeout(random.randint(800, 1200))
            info_text = page.inner_text("body")
            info_html = page.content()
        except Exception:
            pass

        identity = extract_place_identity_from_pages(home_html, info_html, home_text, info_text)
        match = verify_place_match(target_name, target_address, target_phone, identity)
        if not match.ok:
            print(f"      ⚠️ [오매칭 차단] Place ID {place_id} 신원 불일치({match.reason}) → D1 덮어쓰기 건너뜀")
            print(f"         · DB 대상 : {target_name} | {target_address or '주소 없음'} | {target_phone or '전화 없음'}")
            fetched_preview = re.sub(r'\s+', ' ', identity.get('address') or '-')[:120]
            print(f"         · 수집 신원: {identity.get('name') or '-'} | {fetched_preview} | {identity.get('phone') or '-'}")
            return {'blocked': True, 'reason': match.reason, 'place_id': place_id, 'identity': identity}
        print(f"      🛡️ [신원 검증 통과] 근거={match.matched_by} · 수집명={identity.get('name') or '-'} · 전화={identity.get('phone') or '-'}")

        return {
            'home_text': home_text,
            'info_text': info_text,
            'home_html': home_html,
            'info_html': info_html,
            'map_url': navermap_url,
            'place_id': place_id,
            'identity': identity,
            'match': match,
        }

    except Exception as e:
        short_err = str(e).split('Call log:')[0].strip()
        print(f"      ❌ [접속 오류] {short_err}")
        return None

# ---------------------------------------------------------------------------
# 6. 메인 실행 루프
# ---------------------------------------------------------------------------
UPDATE_HOSPITAL_SQL = """
    UPDATE hospitals SET
        description = COALESCE(?, description),
        navermap_url = ?,
        is_silbi = ?,
        has_chuna = ?,
        has_night = ?,
        has_365 = ?,
        has_yakchim = ?,
        is_cheopyak = ?,
        has_parking = ?,
        has_ward = ?,
        is_traffic_acc = ?,
        business_hours = COALESCE(?, business_hours),
        lunch_time = COALESCE(?, lunch_time),
        is_hanbang = ?,
        visitor_review_count = COALESCE(?, visitor_review_count),
        blog_review_count = COALESCE(?, blog_review_count),
        review_updated_at = CASE
            WHEN ? IS NOT NULL OR ? IS NOT NULL THEN CURRENT_TIMESTAMP
            ELSE review_updated_at
        END,
        updated_at = CURRENT_TIMESTAMP
    WHERE id = ?
"""

def build_update_params(flags, map_url, hospital_id):
    return [
        flags['description'],
        map_url,
        flags['is_silbi'],
        flags['has_chuna'],
        flags['has_night'],
        flags['has_365'],
        flags['has_yakchim'],
        flags['is_cheopyak'],
        flags['has_parking'],
        flags['has_ward'],
        flags['is_traffic_acc'],
        flags['business_hours'],
        flags['lunch_time'],
        flags['is_hanbang'],
        flags['visitor_review_count'],
        flags['blog_review_count'],
        flags['visitor_review_count'],
        flags['blog_review_count'],
        hospital_id
    ]

def main():
    LIMIT = 50
    print("\n" + "=" * 70)
    print(f"🏥 [병원 크롤러 가동] Cloudflare D1 대상 타겟 병원 {LIMIT}개 조회 중...")
    print("=" * 70)

    sql_select = f"""
        SELECT id, name, address, phone 
        FROM hospitals 
        WHERE (description IS NULL OR updated_at < datetime('now', '-30 days')) 
        ORDER BY updated_at ASC LIMIT {LIMIT}
    """
    hospitals = execute_d1_query(sql_select)

    if not hospitals:
        print("🎉 모든 병원 데이터가 최신 상태입니다.")
        return

    print(f"🚀 총 {len(hospitals)}개 타겟 병원 정밀 수집 시작.\n")

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--disable-infobars"]
        )
        context = browser.new_context(
            user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1",
            viewport={"width": 390, "height": 844},
            java_script_enabled=True
        )
        context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
        """)

        page = context.new_page()
        page.route("**/*", lambda route: route.abort()
                   if route.request.resource_type in ["image", "media", "font"]
                   else route.continue_())

        for idx, h in enumerate(hospitals, 1):
            h_id = h["id"]
            h_name = h["name"]
            h_addr = h.get("address") or ""
            h_phone = h.get("phone") or ""

            print(f"\n[{idx:02d}/{len(hospitals):02d}] 🏥 병원: {h_name} | ID: {h_id[:10]}...")
            print(f"    📍 등록 주소: {h_addr if h_addr else '주소 정보 없음'} (☎ {h_phone or '전화 정보 없음'})")

            query_list = build_search_queries(h_name, h_addr)
            crawl_res = None
            blocked_ids = set()
            blocked_reasons = []

            for step, query in enumerate(query_list, 1):
                print(f"    🔍 [시도 {step}/{len(query_list)}] '{query}' 검색 중...")
                outcome = crawl_naver_place(query, h_name, h_addr, page, h_phone, blocked_ids)
                if outcome and outcome.get("blocked"):
                    blocked_reasons.append(outcome.get("reason") or "mismatch")
                    if outcome.get("place_id"):
                        blocked_ids.add(outcome["place_id"])
                elif outcome:
                    crawl_res = outcome
                    print(f"    🎯 매칭 완료 (URL: {crawl_res['map_url']})")
                    break
                if step < len(query_list):
                    time.sleep(random.uniform(1.0, 1.8))

            if crawl_res:
                flags = analyze_hospital_data(
                    crawl_res['home_text'],
                    crawl_res['info_text'],
                    crawl_res['home_html'],
                    crawl_res['info_html'],
                    h_name
                )
                flags = refine_hospital_data_with_gemini(
                    h_name, h_addr, crawl_res['home_text'], crawl_res['info_text'], flags
                )

                badge_map = {
                    'has_parking': '주차', 'has_night': '야간진료', 'has_365': '365일',
                    'has_chuna': '추나', 'has_yakchim': '약침', 'is_cheopyak': '첩약',
                    'has_ward': '입원실', 'is_traffic_acc': '교통사고', 'is_silbi': '실비/도수'
                }
                active_badges = [label for k, label in badge_map.items() if flags.get(k) == 1]

                print("    📊 [추출 분석 리포트]")
                print(f"      ├─ 엔진 구분  : {flags['_parser_source']}")
                print(f"      ├─ 종별 분류  : {flags['is_hanbang']}")
                if flags['business_hours']:
                    print("      ├─ 진료시간   :")
                    for line in flags['business_hours'].split('\n'):
                        print(f"      │   {line}")
                else:
                    print("      ├─ 진료시간   : 미등록")
                print(f"      ├─ 점심시간   : {flags['lunch_time'] or '미등록'}")
                if flags['description']:
                    print(f"      ├─ 상세소개   : ({len(flags['description'])}자)")
                    for line in flags['description'].split('\n'):
                        print(f"      │   {line}")
                else:
                    print("      ├─ 상세소개   : 미등록 (0자)")
                print(f"      ├─ 리뷰 수    : 방문자 {flags['visitor_review_count'] if flags['visitor_review_count'] is not None else '미탐지'} / 블로그 {flags['blog_review_count'] if flags['blog_review_count'] is not None else '미탐지'}")
                print(f"      └─ 활성 태그  : {', '.join(active_badges) if active_badges else '없음'}")

                sql = UPDATE_HOSPITAL_SQL
                params = build_update_params(flags, crawl_res['map_url'], h_id)
                if execute_d1_write(sql, params):
                    print("    💾 [D1 저장 완료] 고밀도 병원 정보 갱신 성공")
            elif blocked_reasons:
                reason_summary = ", ".join(dict.fromkeys(blocked_reasons))
                print(f"    🛡️ [오매칭 차단] 모든 후보가 신원 불일치로 제외되어 D1 행을 수정하지 않고 유지합니다. (사유: {reason_summary})")
            else:
                fallback_type = "한방" if ("한의원" in h_name or "한방병원" in h_name) else "양방"
                if execute_d1_write(
                    "UPDATE hospitals SET description = COALESCE(description, 'N/A'), is_hanbang = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    [fallback_type, h_id]
                ):
                    print(f"    ⚠️ [수집 제외] 검색 결과 부재 -> 'N/A' (구분: {fallback_type}) 처리")

            sleep_sec = random.uniform(2.0, 3.5)
            print(f"    ⏳ (안티봇 대기 {sleep_sec:.1f}초)")
            time.sleep(sleep_sec)
            print("-" * 70)

        browser.close()

    print("\n" + "=" * 70)
    print("✨ [크롤러 완료] 50개 병원의 정밀 데이터 갱신 및 DB 저장이 정상 종료되었습니다.")
    print("=" * 70)

if __name__ == "__main__":
    main()
