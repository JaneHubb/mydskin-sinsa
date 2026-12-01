# 학교 리눅스 서버 이관 가이드

24시간 서버에서 `collect`(매시), `daily`(하루 1회), `weekly`(주 1회)를 돌리는 절차입니다.
`collect`는 KST **짝수 시각에 `re2o`**, **홀수 시각에 `스킨보톡스`**를 질의합니다(키워드별 2시간 간격). 키워드↔사이트 매핑은 `config/targets.json`.
**주간 사이클은 승인 전까지 `--dry-run`으로 등록합니다**(커밋·푸시·배포 없음, `reports/dry_run/`에 패치만 생성).

## 0. 비공개 레포로 옮기기 (로컬 PC)

이 폴더는 이미 로컬 git 커밋이 되어 있습니다. GitHub에서 **Private** 레포를 만든 뒤:

```bash
git remote add origin git@github.com:<내계정>/rejuvenor-geo.git
```

```bash
git push -u origin main
```

`.env`, `data/`(로그인 프로필·쿠키·수집 DB), `reports/`, `logs/`는 `.gitignore`로 제외됩니다. 사이트 설정(`config/sites/`)은 포함됩니다.

## 1. 서버 설치

```bash
git clone git@github.com:<내계정>/rejuvenor-geo.git ~/rejuvenor-geo
```

```bash
cd ~/rejuvenor-geo && bash scripts/setup_server.sh
```

스크립트가 하는 일: Python 3.10+ 확인 → `.venv` 생성·패키지 설치 → Playwright Chromium 설치·실행 확인 → `data/`·`logs/` 700, `.env` 600 권한 → `claude` CLI 확인 → mock 스모크 테스트 → crontab 항목 출력.
Chromium 실행이 실패하면 시스템 라이브러리가 없는 것이니 관리자에게 `sudo .venv/bin/python -m playwright install-deps chromium`을 요청하세요.

## 2. ChatGPT 로그인 옮기기

로그인은 **화면이 있고 Google Chrome이 설치된 로컬 PC에서 1회** 합니다. 스크립트는 설치된 Chrome(`BROWSER_CHANNEL`, 기본 `chrome`)으로 창을 열고 자동화 표시(`navigator.webdriver`, 자동화 배너)를 끕니다. Playwright 기본 Chromium(Chrome for Testing)으로 Google 계정 로그인을 하면 "안전하지 않은 브라우저"로 차단될 수 있습니다.

```bash
python scripts/chatgpt_login.py
```

창이 열리면 로그인 → 터미널에서 Enter. 결과물 두 가지가 생깁니다.

| 결과물 | 옮기는 방법 | 조건 |
|---|---|---|
| `data/chatgpt_state.json` (로그인 쿠키) | **권장.** 파일 1개 복사 | PC OS와 무관 |
| `data/chrome_profile/` (브라우저 프로필 전체) | 폴더 복사 | **로컬 PC도 Linux일 때만.** Windows·macOS 프로필은 쿠키가 OS 키체인으로 암호화돼 서버에서 풀리지 않습니다 |

```bash
scp data/chatgpt_state.json 서버계정@서버주소:~/rejuvenor-geo/data/
```

(Linux PC에서 프로필 폴더째 옮길 때)

```bash
rsync -a --delete data/chrome_profile/ 서버계정@서버주소:~/rejuvenor-geo/data/chrome_profile/
```

서버에서 권한을 다시 잠급니다.

```bash
chmod 700 ~/rejuvenor-geo/data ~/rejuvenor-geo/data/chrome_profile; chmod 600 ~/rejuvenor-geo/data/chatgpt_state.json
```

수집기는 실행할 때마다 쿠키를 주입하고, 끝나면 갱신된 쿠키를 같은 파일에 다시 저장해 로그인 수명을 연장합니다. 로그인이 풀리면(`LoginRequired`) 이 2단계만 반복하면 됩니다.

## 3. `.env` 채우기 (서버)

| 구분 | 항목 | 비고 |
|---|---|---|
| **필수(collect)** | `CHATGPT_STORAGE_STATE`, `CHATGPT_HEADLESS=1` | 기본값 그대로 쓰면 됨 |
| **필수(weekly)** | `LLM_BACKEND=claude_cli`, `CLAUDE_CLI_PATH` | 서버에서 cron과 같은 계정으로 `claude` 1회 로그인. API 키 불필요 |
| 실배포 때만 | `GITHUB_TOKEN` | `re2omyd-admin/webroot` Contents 쓰기 권한 fine-grained 토큰. `--dry-run` 동안은 비워 둠 |
| 선택(대시보드 공개) | `DASHBOARD_REPO` | 비우면 `reports/dashboard/index.html`만 로컬 생성 |
| 선택(Drive 백업) | `DRIVE_FOLDER_ID`, `GOOGLE_SERVICE_ACCOUNT_JSON` | 둘 중 하나라도 비면 업로드 건너뜀 |

`.env`·쿠키 파일은 계정 비밀번호와 같은 수준입니다. `chmod 600 .env`(파일), `chmod 700 data logs`(폴더)를 유지하고, 서버 공용 계정이라면 홈 디렉터리 권한(`chmod 700 ~`)도 확인하세요.

## 4. crontab 등록

`setup_server.sh`가 절대 경로가 채워진 항목을 출력합니다. `INSTALL_CRON=1 bash scripts/setup_server.sh`로 바로 등록하거나 `crontab -e`에 붙여 넣습니다.

```cron
# 서버가 KST일 때의 예 (setup_server.sh 가 서버 시간대에 맞춰 자동 변환해 출력합니다)
0 * * * 0-2,4-6  /home/<계정>/rejuvenor-geo/scripts/cron_run.sh collect
0 0-2,4-23 * * 3  /home/<계정>/rejuvenor-geo/scripts/cron_run.sh collect
0 3 * * 3  /home/<계정>/rejuvenor-geo/scripts/cron_run.sh weekly --target re2omyd --dry-run
30 23 * * *  /home/<계정>/rejuvenor-geo/scripts/cron_run.sh daily
30 7 1 * *  /home/<계정>/rejuvenor-geo/scripts/cron_run.sh discover
```

- **weekly는 매주 수요일 03:00(KST)**에 돌고, 그 1시간은 collect를 비워 둡니다(수집 167회/주). UTC 서버라면 `0 18 * * 2`처럼 자동 변환된 줄이 출력됩니다. 변환은 `scripts/cron_schedule.py`가 하며, collect의 짝/홀수 키워드 판정은 코드가 KST로 계산하므로 서버 시간대와 무관합니다.
- **discover는 매월 1일 07:30(KST)**에 질문 목록(`queries.json`)을 갱신합니다. 카테고리는 그대로 두고 질문만 유지·추가·제거하며, 같은 의도의 기존 질문은 문구를 그대로 유지합니다(대시보드 시계열 비교 보존). 새 질문은 급상승·2개월 연속 등장·GPT 후속 질문 30일 5회 이상일 때만 추가되고, 기존 질문은 웹 트렌드와 후속 질문 양쪽에서 2개월 연속 사라졌을 때만 제거됩니다(`manual_queries.json`은 제거 안 함). 새 질문은 교과서형 정의가 아니라 **환자가 병원을 고르는 판단에 쓰는 질문**(시술 선택 기준·통증·다운타임 관리·정품·용량 확인·상담 절차·비용 산정 구조)으로 설계하고, 후속 질문은 그 주제를 "병원에서 어떻게 확인하고 고를지"로 잇습니다(브랜드명·지역명은 병원 추천의 지역 질문에만). 이력은 `config/sites/<사이트>/queries.history.json`, 결과 리포트는 `reports/discover/discover_YYYYMMDD.md`(확인한 출처·변경 이유 포함, 사이트별 파일 `reports/discover/<사이트>_discover_YYYYMMDD.md` 도 함께), 덮어쓰기 전 목록은 `config/sites/<사이트>/backups/queries_YYYYMMDD.json`(git 제외)에 자동 보관합니다. 같은 날 두 사이트가 돌아도 공용 문서 안에서 사이트·키워드 섹션으로 나뉘어 서로 덮어쓰지 않고, 대시보드의 **월간 질문 탐색 리포트 (discover)** 카드가 사이트별 최신 생성일·웹 검색 횟수·확인한 출처(링크)·질문 변경·관찰 주제를 보여 줍니다. UTC 서버에서는 KST 07:30이 지난달 말일이라 cron 일(day)로 표현할 수 없어, 1일에 돌도록 `30 0 1 * *`(현지 00:30 = KST 09:30)로 자동 보정됩니다.
- discover도 `claude` CLI(WebSearch)를 쓰므로 `weekly`와 같은 계정으로 `claude` 로그인이 되어 있어야 합니다. 로그는 `logs/discover.log`.
- weekly는 최근 7일(직전 weekly 실행이 더 오래됐으면 그 이후 전부)의 수집분을 읽습니다. 수집이 빠진 날이 있어도 모인 표본만으로 진행하고, 공백 날짜는 결과의 `data_window.missing_days`에 남습니다.
- 로그: `logs/collect.log`, `logs/daily.log`, `logs/weekly.log` (시작·종료 시각과 종료 코드 포함)
- 앞 회차가 아직 돌고 있으면 이번 회차는 건너뜁니다(`flock`).
- cron에는 PATH가 거의 없으므로 `claude`는 `.env`의 `CLAUDE_CLI_PATH`에 절대 경로로 넣습니다.
- 실배포 승인 후에는 `weekly` 줄의 `--dry-run`을 지우고 `.env`에 `GITHUB_TOKEN`을 채웁니다.

## 5. 서버 스모크 테스트

설치 직후 순서대로 실행합니다.

```bash
cd ~/rejuvenor-geo && .venv/bin/python -m pytest -q
```

질문 없이 로그인·임시채팅·입력창만 점검(스크린샷: `data/re2omyd/debug/*_preflight.png`):

```bash
.venv/bin/python run.py collect --preflight
```

`"ok": true`가 나오면 실제 1회 수집(먼저 `discover`로 `queries.json`이 만들어져 있어야 합니다):

```bash
scripts/cron_run.sh collect --keyword re2o && tail -20 logs/collect.log
```

대시보드 로컬 빌드 확인:

```bash
.venv/bin/python run.py dashboard
```

## 문제 해결

| 증상 | 원인·조치 |
|---|---|
| `QueriesMissing` | 해당 키워드의 `queries.json` 없음(또는 이전 키워드로 생성) → `run.py discover --keyword <키워드>` |
| Google 로그인 "안전하지 않은 브라우저" | Chrome 미설치로 기본 chromium 으로 폴백된 경우 → 실행 로그의 `브라우저:` 줄 확인, PC에 Google Chrome 설치 후 다시 로그인. 서버에는 Chrome이 없어도 됩니다(쿠키 파일만 사용) |
| `LoginRequired` | 쿠키 만료 → 2단계 반복 |
| `SelectorError: 'prompt_input' …` | ChatGPT 화면 구조 변경 → `data/re2omyd/debug/`의 PNG/HTML을 보고 `config/selectors.json` 해당 키에 후보 추가(위에서부터 순서대로 시도) |
| `AnswerTimeout` | 오류 메시지의 `상태`(어시스턴트 블록 수·완료 버튼 턴 수·`stop_button` 감지 여부)와 `사용 셀렉터`, `data/<site>/debug/*_answer_timeout.html` 덤프를 보고 `config/selectors.json` 의 `turn` / `user_turn_marker` / `answer_done_indicator` / `assistant_body` / `stop_button` 후보를 고칩니다. `stop_button: True` 로 계속 남으면 중지 버튼 후보가 다른 버튼에 걸린 것입니다 |
| `TemporaryChatError` | 임시채팅 확인 실패(기록이 계정에 남지 않도록 중단) → `temp_chat_*` 셀렉터 확인 |
| `ChatGPT 접속 실패` / Cloudflare 확인 화면 | 서버 IP·헤드리스 차단 가능성 → `.env`에 `CHATGPT_HEADLESS=0`, crontab 명령 앞에 `xvfb-run -a` (관리자에게 `xvfb` 설치 요청) |
| `claude CLI 종료 코드 …` | 서버에서 cron 계정으로 `claude` 재로그인, `CLAUDE_CLI_PATH` 확인 |
