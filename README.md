# rejuvenor-geo

마이디피부과 신사점 GEO 자동화(초기 프로젝트명: 리주비놀). 논문 실험에 재사용하는 **멀티 에이전트 코어**(`agents/`)와 **실운영 인프라**(`collector/`, `dashboard/`, `deploy/`)를 폴더 단위로 분리했다. `agents/`는 인프라 폴더를 import하지 않으며, 둘은 `run.py`에서만 조립된다.

```
agents/      LLM 사용. 4개 에이전트 + 온보딩 + 사전 체크 + 주간 파이프라인
  prompts/   에이전트별 system prompt (역할 고정)
  schemas.py 에이전트 간 Pydantic/JSON 스키마 (고정)
collector/   LLM 0원. gpt_runner(Playwright) · parser · storage(SQLite) · daily_sync(Drive)
dashboard/   LLM 0원. build_dashboard → index.html (Chart.js 정적 1페이지)
deploy/      publisher(github_pages / cafe24_sftp) · git_repo · http
config/      targets.json(시드) · selectors.json(ChatGPT DOM 셀렉터) · sites/<id>/ (온보딩 생성물)
tests/       test_smoke.py (전 구간 mock)
run.py       CLI
```

## 설치

```bash
pip install -e ".[all]"
```

```bash
cp .env.example .env
```

`.env`에 GitHub 토큰, 카페24 SFTP/FTP, Drive 서비스 계정을 채운다.

### LLM 백엔드 (`LLM_BACKEND`)

| 값 | 용도 | 필요한 것 |
|---|---|---|
| `claude_cli` (기본) | 실운영. 로그인된 Claude Code 구독 계정으로 실행 | `claude` 설치 + 로그인. API 키 불필요 |
| `anthropic_api` | 논문 대량 실험 | `ANTHROPIC_API_KEY`, `pip install -e ".[llm]"` |
| `mock` | 테스트 | 없음 |

`claude_cli` 준비: cron을 돌릴 서버/PC에서 cron과 **같은 OS 사용자**로 `claude`를 한 번 실행해 로그인해 둔다. 이후 `onboard`/`discover`/`weekly`가 호출마다 `claude -p --output-format json --no-session-persistence --system-prompt ... --tools ""`를 새 프로세스로 띄운다. 도구는 기본적으로 모두 막고, 에이전트가 `tools`로 명시한 경우에만 연다(현재 `QueryDiscoveryAgent`만 `--tools WebSearch --allowedTools WebSearch`). 세션을 저장·재개하지 않으므로 검수(게이트키퍼) 호출은 플래닝 대화를 볼 수 없다. 구독 로그인을 쓰도록 자식 프로세스에는 `ANTHROPIC_API_KEY`를 넘기지 않는다.

- 기본 모델: `CLAUDE_CLI_MODEL`을 비우면 Claude Code의 기본 모델, 값을 넣으면 `--model`로 전달된다(예: `CLAUDE_CLI_MODEL=opus`).
- cron에서 `claude`를 못 찾으면 `CLAUDE_CLI_PATH`에 절대 경로(`which claude`)를 넣는다.
- `anthropic_api`의 모델은 `GEO_LLM_MODEL`(기본 `claude-opus-5-5`)로 정한다.

## 테스트 (외부 연동 전부 mock, 네트워크 불필요)

```bash
pytest tests/test_smoke.py
```

## 타깃 구성 (`config/targets.json`)

브랜드 1개 · 키워드 · 사이트의 3단 구조다.

| 항목 | 값 |
|---|---|
| 브랜드 | `마이디피부과 신사점` · 별칭 7개 + 원장 이름 `안봉균`(단독 매칭) · 공백·대소문자 무시 |
| 키워드 `re2o` | KST 짝수 시각 수집 → 수정 대상 `re2omyd` (re2omyd.com, `re2omyd-admin/webroot`, GitHub Pages) |
| 키워드 `스킨보톡스` | KST 홀수 시각 수집 → 수정 대상 `sinsa` (mydcompany.cafe24.com/sinsa/, `skin-botox.html` 중심). 소스 레포·SFTP 미연결: `discover`·`collect`·`dashboard`만 가능 |

대시보드·주간 진단의 인용률·추천률·언급률은 **대화 세션(메인 질문 + 후속 질문 묶음) 단위**다. 세션 중 한 번이라도 인용/추천/언급되면 1, 순위는 그 세션의 최고 순위. DB에는 턴 단위 원시 행이 그대로 남는다.

인용 판정 도메인은 `re2omyd.com`과 `mydcompany.cafe24.com/sinsa`(경로 한정) 둘 다 브랜드로 센다. 언급은 답변 전체, 추천 순위는 추천 목록 항목 1개 단위로 판정하며, 판정 근거는 `parsed/*.jsonl`의 `brand_match`에 남는다.

## 실행

`--target`은 사이트 id(`re2omyd`/`sinsa`), `--keyword`는 키워드(`re2o`/`스킨보톡스`)다.

| 명령 | 주기 | LLM | 내용 |
|---|---|---|---|
| `python run.py onboard --target re2omyd` | 최초 1회 | O | 레포·홈페이지 분석 → `site_profile.json` / `brand_facts.json` / `edit_rules.json` 생성 → GEO 점검 → 초기 수정안 배포 |
| `python run.py discover [--keyword re2o]` | 키워드 변경 시 | O | WebSearch로 최신 소비자 관심사 조사 후 키워드별 질문 세트 → `config/sites/<site>/queries.json` (생략 시 전체 키워드). 에이전트에는 `discover_context`(업종·주요 상권·시술 키워드)와 기준일만 전달하고 브랜드명은 넘기지 않는다. 상권은 `병원 추천` 카테고리의 지역 추천 질문에만 쓰인다 |
| `python run.py collect [--keyword re2o]` | 매시 | X | 생략 시 KST 짝수 시각=`re2o`, 홀수 시각=`스킨보톡스`. 임시채팅 질의 → Raw JSON → 파싱 → SQLite/JSONL |
| `python run.py daily` | 1일 | X | 대시보드 빌드 + (설정된 경우만) Drive 업로드·대시보드 레포 푸시 |
| `python run.py collect --preflight` | 설치 직후 | X | 질문 없이 로그인·임시채팅·셀렉터 점검 |
| `python run.py weekly --target re2omyd --dry-run` | 수 03:00 | O | 진단 → 플랜 → diff → 독립 검수 → `reports/dry_run/`에 패치만 생성(배포 없음) |
| `python run.py weekly --target re2omyd` | 1주 | O | 위와 같고 검수 통과분을 실제 커밋·푸시·배포 |
| `python run.py experiment --max-queries 2` | 실험 시 | X | 같은 메인 질문을 브라우저(임시채팅)와 `codex exec`(라이브 웹검색, 읽기 전용)로 각각 질의해 언급·추천·인용률과 출처 도메인 겹침을 비교. `--keywords re2o,스킨보톡스 --modes browser,codex --reps N`. 결과는 `data/experiment/<시각>/summary.md`(운영 `geo.db`에는 쓰지 않음). codex는 `curl -fsSL https://chatgpt.com/codex/install.sh \| sh` 후 `codex login` 필요 |
| `python run.py dashboard [--sample]` | 수시 | X | 두 사이트 수집 데이터를 합쳐 `reports/dashboard/index.html` 로컬 빌드(`--sample`: 수집 데이터가 없으면 샘플 표시) |

논문 실험에서 단점 누락까지 반려하려면 `weekly --strict-omission-check`를 쓴다(실운영 기본은 허용).

학교 서버(24시간) 이관은 **[DEPLOY_SERVER.md](DEPLOY_SERVER.md)** 와 `scripts/setup_server.sh`를 따른다.

### 스케줄러 등록

Linux/macOS (`crontab -e`). 수집기는 로그인된 브라우저 창이 필요하므로 데스크톱 세션이 있는 PC에서 돌린다.

```cron
# KST 서버 기준. 다른 시간대면 `python3 scripts/cron_schedule.py $(pwd)` 출력(자동 변환)을 쓴다.
0 * * * 0-2,4-6  /path/to/rejuvenor-geo/scripts/cron_run.sh collect
0 0-2,4-23 * * 3  /path/to/rejuvenor-geo/scripts/cron_run.sh collect
0 3 * * 3  /path/to/rejuvenor-geo/scripts/cron_run.sh weekly --target re2omyd --dry-run
30 23 * * *  /path/to/rejuvenor-geo/scripts/cron_run.sh daily
```

Windows 작업 스케줄러:

```bash
schtasks /Create /TN "geo-collect" /SC HOURLY /MO 1 /TR "cmd /c cd /d C:\rejuvenor-geo && python run.py collect"
```

```bash
schtasks /Create /TN "geo-daily" /SC DAILY /ST 23:30 /TR "cmd /c cd /d C:\rejuvenor-geo && python run.py daily"
```

### 수집기 최초 준비

1. `playwright install chromium`
2. `python scripts/chatgpt_login.py`로 1회 로그인한다(프로필 + OS 무관 쿠키 파일 `data/chatgpt_state.json` 생성).
3. `config/selectors.json`은 키마다 **후보 셀렉터 목록**이며 위에서부터 시도한다. 1순위가 아닌 후보가 쓰이면 경고 로그, 끝내 못 찾으면 `SelectorError`와 함께 `data/<target>/debug/`에 스크린샷·HTML이 남는다. **실브라우저에서 검증되지 않은 추정값**이므로 `--preflight`로 먼저 확인한다.

## 안전장치

- **보호 파일**: `CNAME`, `privacy.html`, Supabase/DB/인증/상담게시판 파일, `new/*`·`*.php`는 플랜 단계·사전 체크·배포 직전(Publisher)에서 3중으로 차단된다.
- **팩트 근거**: 온보딩 팩트는 원문에 인용 구절이 실제로 있어야 채택된다. 도메인 간 값이 다른 팩트(예: 금요일 진료시간)는 `conflict: true`가 되어 사람이 확인하기 전까지 인용할 수 없다. 확인 후 `brand_facts.json`에서 값을 고치고 `conflict`를 `false`로 바꾼다.
- **검수**: Python 사전 체크(보호 파일, 금지어, HTML 깨짐, 근거 인용, 변경 범위) 통과 후에만 감사관 LLM을 호출한다. 감사관은 플래닝 히스토리 없이 `원본 vs diff + brand_facts`만 받는다. 최대 2회 반려 후에도 FAIL이면 배포하지 않는다.
- **카페24**: 변경 파일만 업로드하고 HTTP 200 헬스체크 실패 시 기존 내용으로 되돌린다. SFTP는 `known_hosts`에 없는 호스트 키를 거부한다.
- **패치 형식**: 일반 unified hunk와 `@@ inline @@` 부분 치환 hunk(압축된 긴 줄·JSON-LD용, 원문 조각이 정확히 1번 나와야 적용)를 지원한다. 검수관에게는 바뀐 부분만 잘라 낸 `changed_fragments`가 전달된다.
- **정본(canonical) 팩트**: `config/targets.json`의 `canonical_sources`로 지정한다. 정본과 다른 사이트 표기는 `audit.json`에 파일 단위 `site_fact_mismatch`로 남고, 다음 `weekly`의 최우선 입력이 된다.
- **자동으로 고치지 않는 것**: 호스트 루트 `sitemap.xml` 500, `/new/*.php` 색인 우선, 진료시간 불일치는 `audit.json`에 수동 조치 항목으로 남는다.

## 논문 실험에서 재사용

```python
from agents import MockLLM, OrchestratorAgent, StrategyAgent, run_revision_loop
```

`run_revision_loop()`은 파일 내용·팩트·규칙만 받는 순수 함수형 진입점이고, 시도별 패치와 판정이 `attempts`에 남는다. `LLMClient`(`complete(agent, system, messages, schema)`)만 구현하면 다른 모델로 바꿀 수 있다. 대량 실험은 `LLM_BACKEND=anthropic_api`를 쓴다.
