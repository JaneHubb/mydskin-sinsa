# 마이디피부과 신사점 GEO 자동화 (`rejuvenor-geo`)

AI(ChatGPT)가 피부과 관련 질문에 답할 때 **마이디피부과 신사점(`re2omyd.com`, `mydskin.co.kr/sinsa/`)**을 더 자주 **출처 인용**하고 **추천**하도록 자동으로 점검·수정·배포하는 프로젝트입니다.

---

## 1. 전체 작동 흐름 (한눈에 보기)

```
[매시 수집 (collect)]
  짝수 시각 → 're2o' 질문 (re2omyd.com)
  홀수 시각 → '스킨보톡스' 질문 (mydskin.co.kr/sinsa/)
         │
         ▼
[1/5 진단 (diagnosis)]
  • 인용 0건 → 검색·HTML 구조 문제 (geo_index)
  • 인용됨 · 추천 낮음 → 경쟁사 홈페이지 비교 후 내용 부족 파악 (content_gap)
         │
         ▼
[2/5 총괄 플래닝 (orchestrator_planning)]
  • html 담당 vs content 담당 분기
         │
         ▼
[3/5 외부 근거 수집 (evidence_research)]  ※ content 수정 시에만 실행
  • 논문 · 신뢰 의료기사 · 인용된 정보성 사이트
  • 원장님 공식 4개 채널 (네이버 블로그 / YouTube 리투오빠 / Threads / Instagram)
         │
         ▼
[4/5 수정 패치 작성]
  • strategy_html : GEO 기법(시맨틱 태그·JSON-LD·질문형 헤딩·alt) 최적화
  • strategy_content : 소식창/공식 자료에 근거·출처 링크 추가 (비용 비공개 준수)
  • 공통 : 수정한 페이지에 '최종 업데이트: YYYY-MM-DD HH:MM KST' 표기
         │
         ▼
[5/5 독립 검수 (orchestrator_gatekeeper) → 자동 반영 (publisher)]
  • 자기가 짠 계획 모른 채 원본/diff만 보고 거짓·과장·비용공개 검사
  • 반려(FAIL) 시 최대 2회 재수정, 통과(PASS) 시에만 파이썬이 자동 배포
    - re2omyd.com : GitHub 푸시 (GitHub Pages 자동 반영)
    - sinsa       : 카페24 SFTP(3822) 업로드 + HTTP 200 확인(실패 시 자동 롤백)
```

---

## 2. 폴더가 뭐 하는 곳인지 한눈에 보기

| 폴더/파일 | 역할 (쉽게 설명) |
|---|---|
| `run.py` | 실행 입구 (`collect`, `weekly`, `daily`, `dashboard`, `onboard`) |
| `agents/` | AI 에이전트 코드 (진단·플래닝·근거리서치·HTML수정·콘텐츠수정·검수) |
| `agents/prompts/` | 각 AI 에이전트에게 주는 한국어 지시서(프롬프트) 모음 |
| `collector/` | ChatGPT 브라우저 자동 질의, 답변 파싱, `geo.db` 저장 (LLM 비용 0원) |
| `deploy/` | GitHub 푸시 / 카페24 SFTP(3822) 업로드 / 실패 시 자동 롤백 |
| `dashboard/` | 수집 결과를 `reports/dashboard/index.html` 그래프 1장으로 생성 |
| `config/` | 타깃 설정(`targets.json`) 및 사이트별 팩트·금지규칙(`sites/<id>/`) |
| `scripts/` | `cron_run.sh`(자동 예약 실행기), `update_sinsa_cafe24.py` 등 보조 스크립트 |
| `logs/` | 자동 실행 로그 (`collect.log`, `weekly.log`, `daily.log`) |
| `reports/` | `--dry-run` 미리보기 패치(`dry_run/`) 및 대시보드 HTML(`dashboard/`) |

---

## 3. 며칠 만에 다시 켤 때 (복붙용 치트시트)

맥 터미널을 열고 항상 먼저 폴더와 파이썬 환경을 켭니다:

```bash
cd ~/rejuvenor-geo && conda activate geo
```

### 자주 쓰는 명령어

```bash
# 1) 최신 코드 받기
git pull

# 2) 두 사이트(re2omyd + sinsa) 진단·수정 미리보기 (서버 반영 안 함, 안전)
python run.py weekly --target all --dry-run

# 3) 두 사이트 실제 반영 (검수 통과 시 자동 배포)
python run.py weekly --target all

# 4) 대시보드 HTML 새로 만들기 (로컬 확인)
python run.py dashboard

# 5) 자동 수집이 잘 돌고 있는지 로그 확인
tail -n 40 logs/collect.log
```

---

## 4. 타깃 사이트 & 절대 금지 규칙

- **브랜드**: 마이디피부과 신사점 (대표원장 안봉균)
- **공식 채널**: 네이버 블로그(`mydskin`), YouTube(`@Re2OBBA`), Threads(`@wilbedoc`), Instagram(`@wilbedoc`)
- **운영시간 (공통)**: 월·목·금 `10:00–20:00` / 수 `14:00–20:00` / 토 `09:30–15:00` / 화·일 휴진 / 공휴일 전화 확인
- **사용자 수정 제한 (`edit_rules.json`)**:
  - **시술 비용·가격 숫자 공개 금지** (모든 비용은 원장과 직접 상담 후 책정으로 안내)
  - 100% 효과 보장, 최고/1위/유일 표현, 전후사진, 환자 후기, 상시 재고 단정 금지

---

## 5. 자동 실행 시간표 (`crontab`)

| 시각 | 명령 | 하는 일 |
|---|---|---|
| 매시 정각 | `cron_run.sh collect` | 짝수시 `re2o`, 홀수시 `스킨보톡스` ChatGPT 수집 |
| 매일 23:30 | `cron_run.sh daily` | 수집 데이터 집계 및 대시보드 업데이트 |
| 매주 월 21:30 | `cron_run.sh weekly --target all` | 주간 진단·전략·검수·자동 반영 |

---

## 6. 초기 설정 / 테스트 (참고용)

- 환경 설정: `.env.example`을 복사해 `.env` 작성 (카페24 SFTP 포트 `3822` 등)
- `sinsa` 온보딩 (최초 1회): `python run.py onboard --target sinsa --no-deploy`
- 오프라인 단위 테스트: `pytest tests/test_smoke.py`
- 서버 이관 안내: [DEPLOY_SERVER.md](DEPLOY_SERVER.md)
