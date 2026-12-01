# 마이디피부과 신사점 GEO 자동화 (`rejuvenor-geo`)

AI(ChatGPT)가 피부과 관련 질문에 답할 때 **마이디피부과 신사점(`re2omyd.com`, `mydskin.co.kr/sinsa/`)**을 더 자주 **출처 인용**하고 **추천**하도록 자동으로 점검·수정·배포하는 프로젝트입니다.

![전체 자동화 구조](docs/architecture_flow.jpg)

---

## 1. 그림 순서대로 코드·프롬프트 바로 보기

아래 표의 순서대로 클릭하면 해당 단계의 **실제 파이썬 코드**와 **AI 프롬프트**를 바로 열어볼 수 있습니다. 주간 수정 부분(Step 0~5)은 위 그림의 수정 단계를 4단계 선형 구조로 세분화한 것입니다.

| 단계 | 그림 속 이름 | 하는 일 | 파이썬 코드 | AI 프롬프트 |
|---|---|---|---|---|
| **①** | **온보딩** (최초 1회) | 사이트 구조 읽고 수정 범위·팩트·금지규칙 세팅 | [`agents/onboarding.py`](agents/onboarding.py) | - |
| **②** | **질문 탐색** (월 1회) | 웹 트렌드 + 지난달 GPT 후속 질문으로 기존 질문을 유지·추가·제거 (2달 규칙) | [`agents/query_discovery.py`](agents/query_discovery.py)<br>[`agents/query_tracking.py`](agents/query_tracking.py) | [`query_discovery.md`](agents/prompts/query_discovery.md) |
| **③** | **자동 측정** (매시) | ChatGPT 브라우저로 질문·수집해 `geo.db` 적재 (모델 0회) | [`collector/gpt_runner.py`](collector/gpt_runner.py)<br>[`collector/storage.py`](collector/storage.py) | - |
| **Step 0** | **공략 카테고리·질문 선정 · 1등 경쟁 페이지 1건 읽기** (주 1회 · Python, LLM 0회) | 성적표(`테스트 횟수`·인용률·추천률)·질문별 성적·지난 사이클·온보딩 감사만으로 **이번 주 공략 카테고리 1개**와 **공략 질문 1개(`target_question`)**를 정하고(질문별 성적이 없으면 `queries.json`의 그 카테고리 첫 질문), **원인 유형(`cause_type`)의 잠정값**까지 Python이 정한다 — 인용률 0%면 `geo_index`, 인용되는데 추천으로 이어지지 않으면 `content_gap`, 같은 대상이 **2주 연속** 효과 없음/하락이면 지난번과 반대쪽으로 바꾸고(한 번의 결과로는 뒤집지 않음 · 테스트 5회 미만이면 효과 판정 보류), 정본과 다른 사실 표기는 `content_gap`으로 고정. **최종 원인 유형**은 플래너가 격차를 낸 뒤 그 유형 분포(내용 유형 vs 구조 유형)로 Python이 다시 정한다(`resolve_cause_type`). 이어서 **그 질문에서 1등인 페이지**를 끝까지(소제목·표·FAQ·본문 30,000자) 읽는다 — 그 질문에 쌓인 경쟁 페이지가 없을 때만 카테고리 1등으로 대체하고, 1등 페이지가 차단 화면·빈 본문이면 비교 대상으로 쓰지 않고 3순위까지 내려가 읽을 수 있는 첫 페이지를 쓰며, 고른 페이지가 병원 페이지(`clinic`)인지 논문·기사(`reference`)인지 구분한다 (URL이 없으면 다른 카테고리로 대체하지 않고 그 사실을 기록) | [`agents/planner.py`](agents/planner.py) `select_target_segment`<br>[`agents/planner_analysis.py`](agents/planner_analysis.py) | - |
| **Step 1** | **플래너 (Planner)** — 질문 분석 · 격차 | 5종 입력(공략 대상+`cause_type` · 1등 경쟁 페이지 1건 · 우리 페이지 · 지난 사이클 · 검증 팩트·감사)만 보고 **정확히 2필드**를 낸다. 공략 대상은 첫 질문 + 후속 질문 **묶음**(`followups`)이고, 비교 기준은 Python이 정한 목표(`intent`: 인용/추천)에 따라 달라지며, 격차는 줄마다 유형(`[없음]`·`[묻힘]`·`[두루뭉술]` 등)과 메울 팩트를 함께 적는다 — `question_analysis`(질문 의도 + 그 질문에 답하는 데 필요한 핵심 요소를 **비교 기준(체크리스트)**으로 함께) · `gaps`(그 기준을 그대로 적용해 경쟁 페이지와 우리 페이지를 비교한 결과 — 빠진 항목뿐 아니라 이미 있으나 페이지 아래·구석에 묻혀 있거나 두루뭉술하게 적힌 항목 포함). 원인 유형(`cause_type`)은 Python이 정해 **파이프라인 상태**에 붙인다(LLM 출력 아님). **파일·편집 방식은 고르지 않는다(에디터 몫)**. 성적표 전량은 넘기지 않음 — `target`이 그 카테고리·질문 지표를 한 벌만 담고, 보고서 `## 1. 현재 성적표`는 파이프라인이 그린다 | [`agents/planner.py`](agents/planner.py) | [`planner.md`](agents/prompts/planner.md) |
| **Step 2** | **웹 서처 (Web Searcher)** — 새 사실이 필요한 격차(`팩트 없음`)가 있을 때만 | 플래너의 `question_analysis`·`gaps`·검증 팩트(`brand_facts`)·이미 받아 둔 참고 페이지(`competitor_page`) 본문을 받아 **추가 웹 검색이 필요한지 스스로 판단한다** — 가진 팩트·본문으로 격차를 메울 수 있으면 검색 없이 `search_needed: false`·`evidences: []`(또는 본문 발췌), 부족한 항목이 남을 때만 공식 채널 4곳(블로그·유튜브·Threads·인스타)·논문·의료기사를 `WebSearch`로 찾고 `WebFetch`로 **직접 열어 확인한** 근거(`E001~`)만 모은다 (실행 여부는 원인 유형이 아니라 격차로 정한다 — `팩트 없음`인 `[없음]`·`[두루뭉술]`·`[근거 약함]` 줄이 없으면 통째로 생략. 격차에 유형 표시가 없을 때만 예전 기준대로 `geo_index`면 생략) | [`agents/web_searcher.py`](agents/web_searcher.py) | [`web_searcher.md`](agents/prompts/web_searcher.md) |
| **Step 3** | **에디터 (Editor)** — 파일 선택 + 수정 | 분석(`question_analysis`·`gaps`)과 Python이 정한 `cause_type`을 받아 **후보 파일(`editable_pages`, 관련도순 최대 4개 — 전문은 `files`, 구조는 `own_pages`) 중 고칠 파일 1개를 고르고**(`target_file`), 1등 경쟁 페이지를 참고해 **변경 30% 미만의 부분 diff 패치**를 만든다 — 병원 페이지(`clinic`)면 구조·레이아웃, 논문·기사(`reference`)면 의료 내용·근거. `cause_type`이 프롬프트를 가른다(`geo_index`→`editor_html.md`, `content_gap`→`editor_content.md`). 에디터가 고른 `target_file`은 후보 목록으로 다시 검증(목록 밖이면 패치의 파일로 대체)하고, 문장·수치는 베끼지 않고 팩트만 쓴다. 적용할 GEO 기법은 Python이 원인 유형·질문 유형·지난 사이클 효과로 **최대 3개까지 미리 걸러** 넘기고(그 기법을 쓴 최근 두 사이클이 연속으로 효과 없을 때만 후보에서 제외), 에디터는 그중 **1~2개만** 골라 `applied_techniques`에 적는다 | [`agents/editor.py`](agents/editor.py)<br>[`agents/editor_techniques.py`](agents/editor_techniques.py) | [`editor_html.md`](agents/prompts/editor_html.md)<br>[`editor_content.md`](agents/prompts/editor_content.md) |
| **Step 4** | **검수 (Verifier)** | 플래너·에디터 내용을 모른 채 원본/diff와 검증 팩트·정책만 대조해 과장·허위·비용공개를 검사 — 주장마다 근거 팩트와 맞댄 **근거 대조표(`checks`)**를 먼저 남기고, 대조표에 근거 없는 주장이 하나라도 있으면 Python이 `FAIL`로 고정 (`FAIL` 시 에디터가 고쳐 다시, 최대 2회 반려 · 반려 이력은 **누적**되어 에디터에게만 전달되고 검수자에게는 전달되지 않음) | [`agents/verifier.py`](agents/verifier.py)<br>[`agents/prechecks.py`](agents/prechecks.py) | [`verifier.md`](agents/prompts/verifier.md) |
| **Step 5** | **배포 (Publisher)** (`PASS` 후) | `re2omyd.com`(GitHub 푸시) · `sinsa`(카페24 SFTP `3822` + HTTP 200 확인) — Python 이 처리 | [`deploy/publisher.py`](deploy/publisher.py)<br>[`deploy/git_repo.py`](deploy/git_repo.py) | - |
| **📊** | **대시보드 갱신** (매일 23:30) | 수집 DB 읽어 `reports/dashboard/index.html` 그래프 갱신 | [`collector/daily_sync.py`](collector/daily_sync.py)<br>[`dashboard/`](dashboard/) | - |

> Step 0~5를 한 번에 묶어 돌리는 전체 오케스트레이션 코드는 [`agents/pipeline.py`](agents/pipeline.py), 터미널 실행 입구는 [`run.py`](run.py)입니다. 콘솔 로그도 `[1/6]`~`[6/6]` 순서로 어느 단계인지 그대로 보여 줍니다.
>
> 주간 보고서는 `reports/weekly/<사이트>/<YYYYMMDD_HHMMSS>.md`(대시보드에도 그대로 보임)로 떨어지며 형식이 고정입니다 — **1. 현재 성적표**(키워드·카테고리·테스트 횟수·인용률·추천률) → **2. 이번 주 작업**(2-1 플래너=진단 원인 `cause_type`·질문 분석·격차·비교 대상(1등 경쟁 페이지) / 2-2 웹 서처=추가 검색이 필요했는지 판단과 그 근거 / 2-3 에디터=고른 수정 파일·패치 근거·적용한 GEO 기법 / 2-4 검수(Verifier)=판정과 실제 반려 사유) → **3. 배포 기록**(커밋·성공 여부).
>
> **용어 통일**: `카테고리`(예전 '구간/세그먼트') · `질문`(예전 '쿼리') · `테스트 횟수`(예전 '세션/표본(n)') · `키워드`(그대로). 프롬프트·주간 보고서·콘솔 로그가 같은 말을 씁니다.

---

## 2. 며칠 만에 다시 켤 때 (복붙용 치트시트)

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

## 3. 타깃 사이트 & 절대 금지 규칙

- **브랜드**: 마이디피부과 신사점 (대표원장 안봉균)
- **공식 채널**: [네이버 블로그](https://blog.naver.com/mydskin) · [YouTube 리투오빠](https://www.youtube.com/@Re2OBBA) · [Threads](https://www.threads.com/@wilbedoc) · [Instagram](https://www.instagram.com/wilbedoc/)
- **운영시간 (공통)**: 월·목·금 `10:00–20:00` / 수 `14:00–20:00` / 토 `09:30–15:00` / 화·일 휴진 / 공휴일 전화 확인
- **사용자 수정 제한 ([`edit_rules.json`](config/sites/re2omyd/edit_rules.json))**:
  - **시술 비용·가격 숫자 공개 금지** (모든 비용은 원장과 직접 상담 후 책정으로 안내)
  - 100% 효과 보장, 최고/1위/유일 표현, 전후사진, 환자 후기, 상시 재고 단정 금지

---

## 4. 자동 실행 시간표 (`crontab`)

| 시각 | 명령 | 하는 일 |
|---|---|---|
| 매시 정각 | [`scripts/cron_run.sh`](scripts/cron_run.sh) `collect` | `re2o`와 `스킨보톡스` 두 키워드 ChatGPT 동시 수집 (`slot_hours=1`, 키워드당 하루 24세션) |
| 매일 23:30 | [`scripts/cron_run.sh`](scripts/cron_run.sh) `daily` | 수집 데이터 집계 및 대시보드 업데이트 |
| 매월 1일 07:30 | [`scripts/cron_run.sh`](scripts/cron_run.sh) `discover` | 월간 질문 갱신 — 카테고리는 그대로 두고 질문만 2달 규칙으로 유지·추가·제거. 덮어쓰기 전 목록은 `config/sites/<사이트>/backups/queries_YYYYMMDD.json`에 보관 |
| 매주 월 21:30 | [`scripts/cron_run.sh`](scripts/cron_run.sh) `weekly --target all` | 주간 진단·전략·검수·자동 반영 |

- 서버용 crontab은 `python3 scripts/cron_schedule.py <프로젝트 절대경로>`가 서버 시간대에 맞춰 출력합니다(collect 매시·수 03시 제외 / weekly 수 03:00 / daily 23:30 / discover 매월 1일 07:30 KST).
- `discover`는 `claude` CLI(WebSearch)를 쓰므로 cron을 거는 계정으로 `claude` 로그인이 되어 있어야 합니다(`.env`의 `CLAUDE_CLI_PATH`).
- `queries.json`은 월간 `discover`가 갱신합니다. **카테고리는 고정**이고 질문만 바뀝니다(같은 의도면 문구 그대로 → 대시보드 시계열 비교가 끊기지 않음).
  - 새 질문은 ① 이번 달 급상승 ② 웹 트렌드·GPT 후속 질문에 2개월 연속 등장 ③ GPT 후속 질문 30일 내 5회 이상일 때만 추가
  - 새 질문은 교과서형 정의("○○ 원리가 뭐야?")가 아니라 **환자가 병원을 고르는 판단에 쓰는 질문**(피부 고민·나이별 시술 선택 기준, 통증·다운타임 관리, 정품·용량 확인, 상담 절차, 비용 산정 구조)으로 설계합니다. 후속 질문은 모든 카테고리에서 그 주제를 "그 기준을 병원에서 어떻게 확인하고 고를지"로 잇고, 브랜드명·지역명은 병원 추천 카테고리의 지역 질문에만 넣습니다(기존 유지 질문은 문구를 바꾸지 않음)
  - 기존 질문은 웹 트렌드와 GPT 후속 질문 **양쪽에서 2개월 연속** 사라졌을 때만 제거(`manual_queries.json`은 제거 안 함)
  - 이력은 [`re2omyd/queries.history.json`](config/sites/re2omyd/queries.history.json) · [`sinsa/queries.history.json`](config/sites/sinsa/queries.history.json)에 쌓이고, 결과는 `reports/discover/discover_YYYYMMDD.md`(확인한 출처·변경 이유 포함)와 `queries.meta.json`에 남습니다

---

## 5. 기타 참고

- 설정 파일: [`config/targets.json`](config/targets.json) · `.env.example` (카페24 SFTP 포트 `3822`)
- 수동 질문 추가: [`re2omyd/manual_queries.json`](config/sites/re2omyd/manual_queries.json) · [`sinsa/manual_queries.json`](config/sites/sinsa/manual_queries.json) — 카테고리 아래에 질문 문자열만 적어 두면 다음 질문 탐색(`discover`) 때 병합되고, 이후로는 절대 자동 제거되지 않습니다.
- `sinsa` 온보딩 (최초 1회): `python run.py onboard --target sinsa --no-deploy`
- 오프라인 단위 테스트: `pytest tests/test_smoke.py`
- 주간 실행은 주의 문구 누락 검사(`--strict-omission-check`)가 기본으로 켜져 있습니다 — 부작용·주의·개인차 같은 문구가 줄면 반려됩니다. 끄려면 `python run.py weekly --no-strict-omission-check`.
- 서버 이관 안내: [`DEPLOY_SERVER.md`](DEPLOY_SERVER.md)
