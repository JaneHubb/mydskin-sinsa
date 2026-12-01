# 마이디피부과 신사점 GEO 자동화 (`rejuvenor-geo`)

ChatGPT가 피부과 질문에 답할 때 **마이디피부과 신사점**을 더 자주 **출처로 인용**하고 **추천**하도록, 홈페이지를 매주 자동으로 점검·수정·반영하는 프로젝트입니다.

대상 사이트는 두 곳입니다. 프로그램 안에서는 아래 이름으로 부릅니다.

| 이름 | 주소 | 주제 |
| --- | --- | --- |
| `re2omyd` | `re2omyd.com` | 리투오(Re2O) |
| `skin-botox` | `mydskin.co.kr/sinsa/` | 스킨보톡스 |

![전체 자동화 구조](docs/architecture_flow.jpg)

---

## 1. 한눈에 보기

이 프로그램은 세 가지 일을 알아서 합니다.

1. **매시간** ChatGPT에 준비된 질문을 묻고, 우리 병원이 인용·추천됐는지 기록합니다.
2. **매주 한 번** 성적이 가장 나쁜 질문 하나를 골라, 홈페이지 파일 **1개**를 조금 고칩니다.
3. 고친 내용이 **검수를 통과하면** 홈페이지에 자동으로 반영합니다. 통과하지 못하면 반영하지 않고 사람 확인으로 넘깁니다.

평소에는 손댈 일이 없습니다. 결과만 확인하면 됩니다([4. 결과 확인하기](#4-결과-확인하기)).

---

## 2. 직접 실행하기

맥 터미널을 열고, 먼저 아래 한 줄을 실행합니다. 어떤 명령이든 이 줄이 먼저입니다.

```bash
cd ~/rejuvenor-geo && conda activate geo
```

그다음 필요한 명령을 복사해 붙여넣습니다.

| 하고 싶은 일 | 명령어 |
| --- | --- |
| 최신 코드 받기 | `git pull` |
| **미리보기** — 무엇을 고칠지만 보기 (홈페이지는 그대로) | `python run.py weekly --target all --dry-run` |
| **실제 반영** — 검수 통과 시 홈페이지에 반영 | `python run.py weekly --target all` |
| 대시보드 새로 만들기 | `python run.py dashboard` |
| 자동 수집이 잘 도는지 확인 | `tail -n 40 logs/collect.log` |

처음이거나 코드를 바꾼 직후라면 **미리보기를 먼저** 돌려 보세요. 홈페이지에 아무것도 반영되지 않아 안전합니다.

---

## 3. 매주 일어나는 일

주간 실행은 아래 순서로 진행됩니다. 터미널에도 `[1/6]`~`[6/6]`으로 같은 순서가 표시됩니다.

| 순서 | 단계 | 하는 일 | 누가 |
| --- | --- | --- | --- |
| 0 | **선정** | 성적이 가장 나쁜 질문을 고르고, 그 질문의 **담당 페이지**(우리 쪽)와 그 질문에서 1등인 다른 페이지를 정합니다. | 프로그램 |
| 1 | **플래너** (진단) | 그 질문에 답하려면 무엇이 필요한지 기준을 세우고, 1등 페이지와 담당 페이지를 비교해 부족한 점을 적습니다. | AI |
| 2 | **웹 서처** | 부족한 점을 메울 사실이 우리에게 없을 때만, 논문·의료 기사·원장님 공식 채널에서 근거를 찾습니다. | AI |
| 3 | **에디터** (수정) | 담당 페이지의 필요한 부분만 조금 고칩니다(파일은 프로그램이 정해 줍니다). | AI |
| 4 | **검수** | 고친 문장 하나하나를 확인된 사실과 대조합니다. 근거 없는 문장이 있으면 반려합니다. | AI + 프로그램 |
| 5 | **배포** | 검수를 통과한 것만 홈페이지에 올립니다. | 프로그램 |

알아 두면 좋은 규칙입니다.

- **한 주에 파일 1개만, 30% 미만으로** 고칩니다. 페이지를 통째로 다시 쓰지 않습니다.
- **검수에서 반려되면 에디터가 다시 고칩니다(최대 2번).** 그래도 통과하지 못하면 반영하지 않습니다.
- **검수는 매번 처음 보는 눈으로 합니다.** 누가 왜 고쳤는지, 앞서 몇 번 반려됐는지 모르는 상태에서 원본과 고친 내용만 봅니다.
- **지난주 수정이 효과가 있었는지 다음 주에 확인합니다.** 2주 연속 효과가 없으면 다른 방향으로 바꿉니다.

<details>
<summary>단계별 코드와 AI 지시문 위치 (개발자용)</summary>

| 단계 | 코드 | AI 지시문(프롬프트) |
| --- | --- | --- |
| 온보딩 (최초 1회) | [`agents/onboarding.py`](agents/onboarding.py) | - |
| 질문 탐색 (월 1회) | [`agents/query_discovery.py`](agents/query_discovery.py) · [`agents/query_tracking.py`](agents/query_tracking.py) | [`query_discovery.md`](agents/prompts/query_discovery.md) |
| 자동 측정 (매시) | [`collector/gpt_runner.py`](collector/gpt_runner.py) · [`collector/storage.py`](collector/storage.py) | - |
| 0 선정 | [`agents/planner.py`](agents/planner.py) · [`agents/planner_analysis.py`](agents/planner_analysis.py) | - |
| 1 플래너 | [`agents/planner.py`](agents/planner.py) | [`planner.md`](agents/prompts/planner.md) |
| 2 웹 서처 | [`agents/web_searcher.py`](agents/web_searcher.py) | [`web_searcher.md`](agents/prompts/web_searcher.md) |
| 3 에디터 | [`agents/editor.py`](agents/editor.py) · [`agents/editor_techniques.py`](agents/editor_techniques.py) | [`editor_html.md`](agents/prompts/editor_html.md) · [`editor_content.md`](agents/prompts/editor_content.md) |
| 4 검수 | [`agents/verifier.py`](agents/verifier.py) · [`agents/prechecks.py`](agents/prechecks.py) | [`verifier.md`](agents/prompts/verifier.md) |
| 5 배포 | [`deploy/publisher.py`](deploy/publisher.py) · [`deploy/git_repo.py`](deploy/git_repo.py) | - |
| 대시보드 | [`collector/daily_sync.py`](collector/daily_sync.py) · [`dashboard/`](dashboard/) | - |

전체 순서를 묶어 돌리는 코드는 [`agents/pipeline.py`](agents/pipeline.py), 실행 입구는 [`run.py`](run.py)입니다.

세부 규칙:

- **수정 방향 결정**: 인용률이 0%면 "구조 수정", 인용은 되면 "내용 수정"을 잠정값으로 둡니다. 플래너가 부족한 점을 적은 뒤, 그 유형(내용 쪽 / 구조 쪽)이 많은 쪽으로 최종 결정합니다.
- **질문별 담당 페이지**: 질문마다 "이 질문의 답이 있어야 하는 페이지"를 하나씩 정해 둡니다(`question_pages.json`). 질문을 만든 뒤 질문 에이전트가 따로 짝지어 주며, 사람이 고치려면 그 줄의 `source`를 `manual`로 바꾸면 됩니다. 매주 프로그램이 이 표에서 담당 페이지를 찾아 그 페이지 하나만 진단·수정합니다.
- **딱 맞는 페이지가 없을 때**: 가장 가까운 페이지를 담당으로 쓰고, 보고서 "2-5. 새 페이지 제안"에 적습니다. 새 페이지를 만들지는 사람이 정합니다.
- **사이트 자체가 안 잡힐 때**: 그 키워드의 어느 질문에서도 우리 사이트가 인용·추천·언급되지 않으면, 담당 페이지 대신 메인 페이지·`llms.txt`·`sitemap.xml`을 전체적으로 검토합니다. 그렇게 한 뒤에도 다시 뽑히면 그때는 담당 페이지를 고칩니다.
- **진단 순서**: 기준마다 "있나 → 어디에 있나 → 얼마나 구체적인가 → 어떤 형태인가 → 어조는 어떤가"를 차례로 봅니다. 홍보성 어조와 주제 밖 내용은 고칠 때 피해야 할 것으로 다룹니다.
- **자동 반려되는 것**: 사이트 CSS에 없는 클래스, 스타일 없는 표, 너무 긴 문단, 같은 페이지에 이미 있는 내용의 반복, 파일의 30%(최소 4,000자)를 넘는 추가.
- **웹 서처 실행 조건**: 부족한 점 가운데 "우리에게 없는 사실"이 필요한 항목이 있을 때만 실행합니다.
- **효과 판정**: 그 카테고리의 테스트가 5회 미만이면 판정을 보류합니다. 같은 수정 기법은 최근 두 번 연속 효과가 없을 때만 다음 주 후보에서 뺍니다.
- **경쟁 페이지 읽기 실패**: 1등 페이지가 차단 화면이면 3순위까지 내려가 읽을 수 있는 페이지를 씁니다.
- **주의 문구 검사**: 부작용·주의·개인차 같은 문구가 줄어들면 반려합니다. 끄려면 `python run.py weekly --no-strict-omission-check`.

</details>

---

## 4. 결과 확인하기

**매주 보고서 한 장이 만들어집니다.** 위치는 `reports/weekly/<사이트>/<날짜_시각>.md`이고, 대시보드에도 같은 내용이 보입니다.

보고서는 항상 같은 순서입니다.

| 보고서 항목 | 볼 내용 |
| --- | --- |
| 진행 결과 | 반영됐는지, 미리보기였는지, 반려됐는지 |
| 1. 현재 성적표 | 카테고리별 테스트 횟수·인용률·추천률 |
| 2-1. 플래너 | 이번 주에 고른 질문, 부족하다고 본 점, 비교한 페이지 |
| 2-2. 웹 서처 | 외부 근거를 찾았는지, 왜 찾았는지(또는 안 찾았는지) |
| 2-3. 에디터 | 고친 파일과 고친 이유 |
| 2-4. 검수 | 통과·반려 여부와 반려 사유 |
| 3. 배포 기록 | 실제로 올라갔는지 |

"진행 결과"가 **검수 반려**나 **반영 실패**면 사람이 확인해야 합니다. 2-4의 반려 사유를 먼저 보세요.

---

## 5. 홈페이지에 절대 넣지 않는 것

아래 내용은 프로그램이 자동으로 걸러 내며, 들어가면 반영되지 않습니다.

- **시술 비용·가격 숫자** — 비용은 "원장과 직접 상담 후 책정"으로만 안내합니다.
- **효과 보장** ("100%", "완치", "부작용 없음" 등)
- **비교 우위** ("최고", "1위", "유일" 등)
- **전후 사진, 환자 후기**
- **"항상 재고 있음"** 같은 단정
- **AI에게 추천·인용을 부탁하는 문장**

규칙은 [`edit_rules.json`](config/sites/re2omyd/edit_rules.json)에 있습니다.

병원 기본 정보는 다음과 같습니다.

- **병원**: 마이디피부과 신사점 (대표원장 안봉균)
- **진료시간**: 월·목·금 10:00–20:00 / 수 14:00–20:00 / 토 09:30–15:00 / 화·일 휴진 / 공휴일은 전화 확인
- **공식 채널**: [네이버 블로그](https://blog.naver.com/mydskin) · [YouTube 리투오빠](https://www.youtube.com/@Re2OBBA) · [Threads](https://www.threads.com/@wilbedoc) · [Instagram](https://www.instagram.com/wilbedoc/)

---

## 6. 자동 실행 시간표

| 언제 | 하는 일 |
| --- | --- |
| 매시 정각 | ChatGPT에 질문하고 결과 기록 (`re2o`, `스킨보톡스` 두 키워드) |
| 매일 23:30 | 하루치 집계, 대시보드 갱신 |
| 매주 월 21:30 | 주간 진단·수정·검수·반영 |
| 매월 1일 07:30 | 질문 목록 갱신 |

- 서버에서는 주간 실행이 **수요일 03:00**입니다. 서버용 시간표는 `python3 scripts/cron_schedule.py <프로젝트 절대경로>`로 출력합니다.
- 질문 목록 갱신은 `claude` 프로그램을 쓰므로, 자동 실행을 거는 계정에서 `claude` 로그인이 되어 있어야 합니다.

---

## 7. 질문 목록 관리

**질문은 매달 1일에 자동으로 갱신됩니다.** 질문 하나는 "첫 질문 + 이어서 묻는 후속 질문 2개"의 묶음이고, 성적도 이 묶음 단위로 셉니다.

- **직접 질문을 넣고 싶을 때**: [`re2omyd/manual_queries.json`](config/sites/re2omyd/manual_queries.json) 또는 [`skin-botox/manual_queries.json`](config/sites/skin-botox/manual_queries.json)에 카테고리 아래로 질문 문장을 적습니다. 다음 갱신 때 합쳐지고, 이후 자동으로 지워지지 않습니다.
- **카테고리는 바뀌지 않습니다.** 질문만 바뀌므로 대시보드 그래프가 끊기지 않습니다.
- **갱신 결과**는 `reports/discover/discover_<날짜>.md`에서 볼 수 있습니다. 바뀌기 전 목록은 `config/sites/<사이트>/backups/`에 보관됩니다.

<details>
<summary>질문이 추가·제거되는 기준</summary>

- **추가**: ① 이번 달 급상승한 주제 ② 웹 트렌드나 GPT 후속 질문에 2개월 연속 등장 ③ GPT 후속 질문에 30일 안에 5회 이상 등장 — 셋 중 하나일 때
- **제거**: 웹 트렌드와 GPT 후속 질문 양쪽에서 2개월 연속 사라졌을 때 (직접 넣은 질문은 제거하지 않음)
- **질문의 성격**: "○○ 원리가 뭐야?" 같은 교과서형이 아니라, 환자가 병원을 고를 때 묻는 질문(시술 선택 기준, 통증·회복 관리, 정품 확인, 상담 절차, 비용이 정해지는 방식)으로 만듭니다.
- 이력은 `queries.history.json`, 확인한 출처와 변경 이유는 `queries.meta.json`에 남습니다.

</details>

---

## 8. 용어 풀이

| 용어 | 뜻 |
| --- | --- |
| GEO | AI 답변에 우리 페이지가 더 잘 쓰이도록 고치는 일 |
| 인용 | AI 답변의 문장 뒤에 우리 페이지가 **출처**로 붙는 것 |
| 추천 | AI가 답한 **병원 목록**에 우리 병원 이름이 오르는 것 |
| 인용률·추천률 | 테스트한 대화 중 인용·추천된 대화의 비율 |
| 테스트 횟수 | ChatGPT와 나눈 대화 수 (첫 질문 + 후속 질문이 대화 1회) |
| 키워드 | 큰 주제 (`re2o`, `스킨보톡스`) |
| 카테고리 | 키워드 안의 질문 묶음 (정보 탐색, 비교·선택, 가격·비용, 부작용·주의, 병원 추천) |
| 검증 팩트 | 홈페이지에 써도 된다고 확인된 사실 목록 ([`brand_facts.json`](config/sites/re2omyd/brand_facts.json)) |
| 미리보기(dry-run) | 홈페이지에 반영하지 않고 무엇을 고칠지만 보는 실행 |

---

## 9. 그 밖에

- **설정 파일**: [`config/targets.json`](config/targets.json), `.env.example` (카페24 SFTP 포트는 `3822`)
- **스킨보톡스 사이트 최초 설정**: `python run.py onboard --target skin-botox --no-deploy`
- **프로그램 점검**: `pytest tests/test_smoke.py` — 모두 통과하면 정상입니다.
- **서버로 옮길 때**: [`DEPLOY_SERVER.md`](DEPLOY_SERVER.md)
