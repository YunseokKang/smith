# 개발 노트: 환경과 트러블슈팅

개발 중 겪은 문제와 재발 방지를 위한 정보를 기록한다. 작업 전에 확인하고,
새 문제를 해결하면 같은 변경에서 이 문서에 추가한다.
운영 장애 보고서는 `AGENTS.md`의 규칙에 따라 `docs/bugs/`에 따로 기록한다.

## 개발 환경

- OS: Windows 10. 기본 셸은 PowerShell 5.1이며 Git Bash도 사용할 수 있다.
- Python: 저장소 루트의 `.venv`(Python 3.12, uv로 생성). 시스템 Python은 3.10이라 사용하지 않는다.
- 가상환경은 활성화하지 않고 `.venv\Scripts\python.exe`를 직접 호출한다.
  Windows 기본 실행 정책에서는 `Activate.ps1`이 차단될 수 있기 때문이다.
- 저장소는 `D:`, uv 캐시는 `C:`에 있어 hardlink가 불가하다. `UV_LINK_MODE=copy`로 경고를 없앤다.
- Git for Windows 기본값 `core.autocrlf=true`로 `git add` 시 `LF will be replaced by CRLF` 경고가 나온다.
  저장소에는 LF로 저장되므로 무시해도 된다. `.gitattributes`는 아직 두지 않았다.

### 환경 구성

```powershell
py -3.10 -m pip install --user uv
py -3.10 -m uv venv --python 3.12 .venv
$env:UV_LINK_MODE = "copy"
py -3.10 -m uv pip install --python .venv -e .
```

uv는 시스템 Python 3.10에 설치돼 있으므로 `py -3.10 -m uv`로 부른다(TS-005).

### 운영 체크아웃과 배포 (2026-12-03, FR-66)

예약 작업은 작업 폴더가 아니라 운영 체크아웃 `..\smith-live`(git worktree, 자체 `.venv`)의 코드를 실행하도록 한다. 작업 폴더에서
저장한 파일이 다음 15분 실행에 그대로 쓰이는 일을 막는다(TS-047). 데이터(`data\`)와 설정은 작업 폴더의 것을 쓴다.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\deploy.ps1                  # main의 최신 커밋을 운영에 반영
powershell -ExecutionPolicy Bypass -File scripts\deploy.ps1 -Commit abc1234  # 특정 커밋으로(되돌리기 포함)
powershell -ExecutionPolicy Bypass -File scripts\install-schedule.ps1 -CodeRoot ..\smith-live   # 처음 한 번: 예약 작업을 운영 체크아웃으로
```

배포는 예약 작업을 잠시 멈추고, 실행 중인 회차가 끝나기를 기다린 뒤 체크아웃을 옮기고, 거기서 전체 테스트를 돌린다. 실패하면 이전
커밋으로 되돌리고 작업을 다시 켠다. 커밋하지 않은 변경은 배포되지 않는다. `smith doctor`의 scheduler 줄이 실행 중인 커밋과 main보다
몇 커밋 뒤인지 보인다. 운영 체크아웃 안에서는 파일을 고치지 않는다. 설치와 테스트를 마친 커밋은 운영 체크아웃의 `.smith-verified`에
적히고, 이 표식이 현재 커밋과 다르면 배포는 다시 검증하며 `install-schedule.ps1 -CodeRoot`는 등록을 거부한다. 새 커밋도 이전
커밋도 검증되지 않은 상태로 끝나면 예약 작업은 꺼진 채로 남고 스크립트가 그 사실과 다시 켜는 명령을 알린다.

### 검증

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\smith.exe check-config --config config/smith.example.toml
```

editable 설치 후에는 `PYTHONPATH` 설정이 필요 없다.

## 반복 방지 규칙

- 텍스트 파일 입출력은 항상 `encoding="utf-8"`을 명시한다. 사용자가 편집하는 입력 파일은
  `utf-8-sig`로 읽는다. 메모장과 PowerShell 5.1 `Out-File`이 UTF-8 BOM을 붙이기 때문이다.
- SQLite 파일을 쓰는 코드와 테스트는 연결을 반드시 닫는다(`contextlib.closing`).
  Windows는 열린 파일을 삭제할 수 없어 임시 디렉터리 정리가 실패한다.
- 문서의 셸 명령은 PowerShell 문법으로 작성한다. `VAR=x cmd`, `&&`는 PowerShell 5.1에서 동작하지 않는다.
- PowerShell 5.1에서 네이티브 명령에 `2>&1`을 붙이지 않는다. stderr 줄이 `NativeCommandError`로
  감싸져 성공한 실행도 오류처럼 보인다. unittest는 결과를 stderr로 출력하므로 특히 주의한다.
- 시간대는 `zoneinfo`와 `tzdata` 의존성으로 처리한다. 호스트 로컬 시간대에 의존하지 않는다.
- 토스 키는 Windows 자격 증명 관리자(`keyring`, 서비스 `smith.toss`)에만 둔다. 사용자가 직접
  `smith toss login`으로 입력한다. 개발 에이전트는 키를 요청·출력하지 않는다.
- 개발 에이전트가 실행하는 `smith toss check`는 값 숨김 모드로만 실행한다. `--show-values`는
  사용자 본인 터미널에서 앱과 대조할 때만 쓴다.
- 문서나 로그에 사용자 홈 경로 등 개인 식별 경로를 남기지 않는다.

## 트러블슈팅 기록

형식: 증상 → 원인 → 해결 → 예방. 최신 항목을 아래에 추가한다.

### TS-001 `ModuleNotFoundError: No module named 'tomllib'` (2026-09-27)

- 증상: 테스트와 `python -m smith`가 import 단계에서 실패.
- 원인: 시스템 Python이 3.10이다. `tomllib`은 3.11부터 표준 라이브러리에 포함된다.
  `python -m venv`는 기반 인터프리터 버전을 그대로 쓰므로 가상환경만으로는 해결되지 않는다.
- 해결: uv로 Python 3.12를 내려받아 `.venv`를 만든다(위 환경 구성 참고).
- 예방: 항상 `.venv\Scripts\python.exe`로 실행한다.

### TS-002 `ValueError: Invalid timezone` / `No time zone found with key Asia/Seoul` (2026-09-27)

- 증상: Python 3.12 가상환경에서 설정 검증과 테스트 2건이 실패.
- 원인: Windows에는 IANA 시간대 DB가 없고, `zoneinfo`의 대체 원천인 `tzdata` 패키지가 없었다.
- 해결: `pyproject.toml`의 `dependencies`에 `tzdata`를 추가하고 재설치.
- 예방: 시간대 관련 코드는 Windows에서 검증한다. `tzdata` 의존성을 제거하지 않는다.

### TS-003 PowerShell에서 `PYTHONPATH=src python ...` 실행 불가 (2026-09-27)

- 증상: README의 bash식 환경변수 문법이 PowerShell에서 동작하지 않는다.
- 원인: PowerShell은 명령 앞에 붙이는 환경변수 지정을 지원하지 않는다.
- 해결: `pip install -e .`로 editable 설치해 `PYTHONPATH` 자체를 불필요하게 한다.
  필요하면 `$env:PYTHONPATH = "src"`를 먼저 실행한다.
- 예방: 문서의 명령은 PowerShell 기준으로 작성한다.

### TS-004 텍스트 파일 기본 인코딩이 cp949 (2026-09-27, 잠재 문제)

- 증상: 아직 발생하지 않음. 한글이 포함된 TOML·JSON을 인코딩 없이 읽고 쓰면 깨지거나 실패할 수 있다.
- 원인: 한국어 Windows에서 `Path.read_text()`·`open()`의 기본 인코딩은 cp949다.
- 해결: `tests/test_config.py`의 읽기·쓰기에 `encoding="utf-8"`을 명시했다.
  `tomllib.load`는 바이너리 모드로 읽어 영향이 없다.
- 예방: 텍스트 입출력은 항상 인코딩을 명시한다.

### TS-005 `.venv` Python에서 `No module named uv` (2026-10-04)

- 증상: `python -m uv pip install ...`이 `No module named uv`로 실패.
- 원인: VS Code 터미널이 `.venv`를 자동 활성화해 `python`이 `.venv\Scripts\python.exe`를 가리켰다.
  uv는 시스템 Python 3.10에만 설치돼 있다. `$env:VIRTUAL_ENV`로 활성화 여부를 확인할 수 있다.
- 해결: `py -3.10 -m uv ...`로 시스템 Python을 명시한다.
- 예방: 환경 구성 명령은 `python` 대신 `py -3.10`(uv) 또는 `.\.venv\Scripts\python.exe`(프로젝트)로 쓴다.

### TS-006 PowerShell 파이프로 넘긴 JSON에 `Unexpected UTF-8 BOM` (2026-10-04)

- 증상: `smith summary --json | python -c "json.load(sys.stdin)"`가 BOM 오류로 실패.
- 원인: PowerShell 5.1은 네이티브 명령 사이 파이프에서 `$OutputEncoding`으로 다시 인코딩하며 BOM을 붙인다.
  비ASCII 문자도 바뀔 수 있다.
- 해결: 파이프 처리는 Git Bash에서 하거나, 받는 쪽에서 `sys.stdin.buffer.read().decode("utf-8-sig")`로 읽는다.
- 예방: 기계 처리용 출력은 파이프보다 파일이나 Python 내부 호출로 다룬다.

### TS-007 FRED `realtime_start`를 발표일로 오해 (2026-10-04, 리뷰 지적)

- 증상: 과거 관측치까지 발표일이 동기화 날짜로 저장됐다.
- 원인: `realtime_start`는 값이 유효한 실시간 기간의 시작일이며, 기간을 지정하지 않으면 조회 당일이다.
- 해결: `published_on`을 비우고, 로컬 원장의 기존 FRED 행도 `published_on = NULL`로 정리했다.
- 예방: 공급자 필드의 의미는 이름이 아니라 공식 문서 정의로 확인한다
  (https://fred.stlouisfed.org/docs/api/fred/realtime_period.html).

### TS-008 파이프 출력에서 `UnicodeEncodeError: 'cp949'` (2026-10-04)

- 증상: `smith evidence show | ...`가 Fed 제목의 en dash(`–`)에서 중단. Git Bash에서는 한글이 깨져 보임.
- 원인: 한국어 Windows에서 Python은 파이프 출력에 cp949를 쓴다. cp949에 없는 문자는 인코딩할 수 없고,
  Git Bash는 그 바이트를 UTF-8로 읽는다.
- 해결: CLI 시작 시 `sys.stdout.reconfigure(errors="replace")`. Git Bash에서 파이프로 볼 때는
  `PYTHONIOENCODING=utf-8`을 지정한다.
- 예방: 외부 텍스트를 출력하는 명령은 파이프 출력으로도 확인한다.

### TS-009 Python 문자열 치환 스크립트로 코드를 고치다 `\n`이 실제 줄바꿈으로 들어감 (2026-10-04)

- 증상: 편집 후 `SyntaxError: unterminated string literal`.
- 원인: 치환 스크립트의 문자열 안에서 `"\n"` 이스케이프가 해석돼 소스에 실제 줄바꿈이 들어갔다.
- 해결·예방: 이스케이프가 들어 있는 코드는 Edit 도구로 고치고, 스크립트 편집 뒤에는 `ast.parse`로 문법을 확인한다.

### TS-010 `claude`가 `.CMD` 래퍼라 인자가 cmd.exe를 거침 (2026-10-04)

- 증상: `shutil.which("claude")`가 npm의 `claude.CMD`를 반환한다.
- 위험: `.cmd`/`.bat`에 넘긴 인자는 cmd.exe가 다시 해석해 `%`, `&`, `|` 등으로 명령이 주입될 수 있다.
- 해결: 래퍼가 실행하는 `node_modules\@anthropic-ai\claude-code\bin\claude.exe`를 직접 실행하고,
  네이티브 실행 파일을 찾지 못하면 실행을 거부한다(`adviser.find_claude`).

### TS-011 headless 구조화 출력 `error_max_structured_output_retries` (2026-10-04)

- 증상: 실제 payload로 `--json-schema`를 쓰면 종료 코드 1, 결과 subtype이 `error_max_structured_output_retries`.
- 원인: 스키마의 `maxLength`·`maxItems`·`additionalProperties: false`를 모델 출력이 반복해서 어겼다.
- 해결: CLI에는 타입·필수 필드만 넘기고, 받은 뒤 알 수 없는 필드는 버리고(`prune`) 길이·개수를 검증한다
  (`validate`). 제한값과 인용 가능한 참조는 시스템 지침에 명시한다.
- 예방: 실패 시 CLI 결과의 `subtype`을 오류 세부로 남겨 원인을 바로 본다.

### TS-012 보고서 HTML을 눈으로 확인하는 방법 (2026-10-04)

- 상황: 시각화는 검증기(색)만으로 부족하고 실제 렌더링을 봐야 한다. Claude in Chrome 확장은 연결되지 않을 수 있다.
- 방법: Windows 기본 Edge의 헤드리스 스크린샷을 쓴다. 긴 페이지는 개발 전용 Pillow(프로젝트 의존성 아님)로 잘라 본다.
  ```powershell
  Start-Process "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" -Wait -ArgumentList @(
    "--headless=new","--disable-gpu","--hide-scrollbars","--window-size=700,5400",
    "--screenshot=D:\SmithAgent\smith\reports\monday.png","file:///D:/SmithAgent/smith/reports/preview-monday.html")
  ```
- 주의: 스크린샷 경로는 짧은 이름(`MICHAE~1`)이 들어간 임시 폴더보다 `reports\`(Git 제외)가 안정적이었다.

### TS-013 `Set-Content -Encoding UTF8`로 고친 TOML을 읽지 못함 (2026-10-05)

- 증상: `TOMLDecodeError: Invalid statement (at line 1, column 1)`.
- 원인: PowerShell 5.1의 `Set-Content`/`Out-File -Encoding UTF8`은 UTF-8 BOM을 붙인다. 설정 로더가 바이너리로 읽어
  tomllib에 넘겨 BOM을 거부했다(TS-004의 `utf-8-sig` 규칙 미적용).
- 해결: `load_config`가 `utf-8-sig`로 디코딩한다. 설정 파일 편집은 Python이나 Edit 도구를 쓰는 편이 안전하다.

### TS-014 UTC `now.date()`가 현지 날짜와 다름 (2026-10-05, 리뷰)

- 증상: 월요일 06:00 KST 정기 보고에서 10월 5일 시작 월급이 0원으로 계산됐다. 같은 시각을 KST로 넘기면 정상.
- 원인: 월요일 06:00 KST는 UTC 일요일 21:00이다. `datetime.now(timezone.utc)`를 `as_of`로 넘기면 요약·타임라인의
  `as_of.date()`가 하루 전 날짜가 된다.
- 해결: 계산 진입점(`build_report`, `advise`, `summary`)에 넘기는 `as_of`는 `config.local_time()`으로 현지 시각으로
  바꾼다. 저장은 `_db_time`이 UTC로 정규화한다. 날짜 경계 테스트는 KST 이른 아침 시각을 UTC로 바꿔 넣어 확인한다.

### TS-015 `pythonw` 실행에는 콘솔이 없음 (2026-10-05, 리뷰)

- 증상: 작업 스케줄러의 `pythonw -m smith report run-due`가 설정·자격 증명 오류로 끝나도 아무 흔적이 없다.
- 원인: `pythonw`의 `sys.stdout`은 `None`이고 `print`는 조용히 버려진다.
- 해결: 무인 실행 결과는 `data/report-runs.log`에 덧붙이고, 회차가 정해진 뒤의 실패는 원장에 남긴다.
  `report status`가 로그 위치를 알려 준다. 작업은 배터리 전환 시 중단하지 않도록 설정했다
  (`StopIfGoingOnBatteries=False`).

### TS-016 헤드리스 Edge로는 500px보다 좁은 화면을 볼 수 없음 (2026-10-05)

- 증상: `--window-size=390,...` 스크린샷이 잘려 보였지만, 실제 레이아웃 폭은 504px이었다.
- 원인: headless 창의 최소 폭이 약 500px이다. 이미지만 390px로 잘린다.
- 해결: 보고서를 `<iframe style="width:375px">`로 감싼 페이지를 찍는다. 넘침을 찾을 때는 `getBoundingClientRect().right`가
  화면 폭을 넘는 요소를 페이지 위에 출력하는 스크립트를 넣고 스크린샷으로 읽는다(`--dump-dom` 출력은 PowerShell에서 비어 있었다).

### TS-017 Git Bash heredoc이 "unexpected EOF while looking for matching quote"로 실패 (2026-10-05)

- 증상: `python - <<'PYEOF' ... PYEOF`처럼 따옴표 친 heredoc 안에 Python 편집 스크립트를 넣었는데, 내용에 따라
  Bash가 따옴표 짝을 찾다가 실패했다(같은 형식이 다른 내용에서는 성공해 원인을 특정하지 못함).
- 해결: 길거나 따옴표가 많은 편집 스크립트는 Write 도구로 scratchpad에 `.py` 파일을 만든 뒤 실행한다.
  Python 문자열에 `\x7f` 같은 이스케이프를 쓰면 실제 제어문자로 저장될 수 있으니, 저장 후 `repr`로 확인한다.

### TS-018 Windows에서 `write_text`로 되쓴 설정 파일이 TOML 오류 (2026-10-05)

- 증상: `config/smith.local.toml`에 구역을 덧붙인 뒤 `TOMLDecodeError: Found invalid character '\r'`.
- 원인: 파일이 CRLF였는데 `read_bytes().decode()`로 읽은 문자열을 `Path.write_text`로 쓰자, Windows가 `\n`을 다시
  `\r\n`으로 바꿔 줄 끝이 `\r\r\n`이 됐다. 정기 작업이 15분마다 이 파일을 읽으므로 즉시 운영 장애가 된다.
- 해결: 줄 끝을 정규화한 뒤 `write_bytes`로 쓴다(또는 `open(..., newline="")`). 설정을 고친 뒤에는 반드시
  `load_config`로 다시 읽어 확인한다.

### TS-019 첫 메일 답변이 검증 과잉으로 대체 문장만 나감 (2026-10-05)

- 증상: "포트폴리오 어떻게 평가해?" 질문에 내용 좋은 답(1,500자)이 두 번 다 탈락해 "다음 보고서에서" 문장만 발송.
- 원인: ① 세금·규제 단어가 나오면 공식 출처를 요구했는데 Smith 자체 세금 계산을 인용할 방법이 없었다.
  ② "1억 350만 원"을 숫자 `1`과 `350만`으로 쪼개 원장 금액 103,500,000과 대조하지 못했다. ③ 답변 분량 기준이 없었다.
- 해결: 금액 표기를 원 단위로 환산해 정밀도 범위로 대조, 참조 `tax` 허용, 질의응답 분량 지침과 1,500자 상한,
  통과한 문장만 살리는 문장 단위 구제. 검증 규칙을 바꿀 때는 `advice_runs`에 남은 원시 출력으로 재검증해 본다.
- 후속(2026-10-05): 사용자 판단에 따라 탈락 대신 "자동 점검 메모"를 붙여 보내는 방식으로 바꿨다(보고서·답변 모두
  고객 한 사람용). 문장 단위 구제는 없앴다. 검증 규칙은 그대로 돌고, 결과가 삭제에서 표시로 바뀐 것이다.

### TS-020 실거래가 동일 거래가 한 행으로 합쳐져 건수가 줄고, 취소가 반영되지 않음 (2026-10-05)

- 증상: 13개월 304건을 받았는데 290행만 저장. 이미 저장한 거래가 나중에 해제·삭제돼도 원장에 남는다.
- 원인: 동·호수를 저장하지 않으므로 같은 날·층·금액·면적의 서로 다른 계약이 같은 키가 됐다. 저장은 추가만 했다.
- 해결: 키별로 `active_count`·`cancelled_count`를 세고(원장 v13), 받아 온 (주택, 종류, 월)은 통째로 지우고 다시
  넣는다. 분석은 건수만큼 펼쳐 중간값을 낸다. 설정에서 빠진 주택의 거래도 지운다.

### TS-021 PowerShell 5.1 `Get-Content`/`Set-Content`로 고친 파일의 한글이 깨짐 (2026-10-05)

- 증상: `(Get-Content f -Raw).Replace(...) | Set-Content f`로 테스트 파일 한 줄을 바꾸자 `SyntaxError: unterminated string`.
- 원인: Windows PowerShell 5.1은 BOM 없는 UTF-8 파일을 시스템 코드 페이지(cp949)로 읽어, 한글이 깨진 채 다시 쓴다.
- 해결: `git checkout`으로 복구. 파일 편집은 편집 도구나 `[IO.File]::ReadAllText(path, [Text.Encoding]::UTF8)` +
  `WriteAllText(path, text, (New-Object Text.UTF8Encoding $false))`, 또는 Python 스크립트(`read_bytes().decode`)로 한다.

### TS-022 `schtasks /Query` 출력이 실행 방식에 따라 언어·인코딩이 다름 (2026-10-05)

- 증상: `smith doctor`의 스케줄러 상태가 모두 `?`. 콘솔에서는 영어 필드명(UTF-8)인데, 콘솔 없이
  (`CREATE_NO_WINDOW`) 실행하면 한국어 필드명(cp949)으로 나온다. `text=True`는 cp949 디코딩 오류로 실패했다.
- 해결: PowerShell `Get-ScheduledTask`·`Get-ScheduledTaskInfo` 결과를 `ConvertTo-Json`으로 받아 고정된 필드명으로 읽는다.

### TS-023 스크립트 문자열 치환이 일부 파일에서만 "찾을 수 없음"으로 실패 (2026-10-07)

- 증상: Python으로 `read_bytes().decode()` 후 여러 줄 문자열을 `replace`하는 편집이 어떤 파일에서는 되고 어떤 파일에서는
  일치 0건으로 실패했다(`payload.py`, `docs/architecture.md` 등).
- 원인: 작업 트리의 줄바꿈이 파일마다 다르다(`core.autocrlf = true`라 체크아웃 파일은 CRLF, 도구가 새로 쓴 파일은 LF).
  `\n`으로 쓴 검색 문자열은 CRLF 파일과 맞지 않는다. Git Bash의 `grep -c $'\r$'`·`sed -n p | od`는 CR을 제대로
  보여 주지 않아 판별에도 쓸 수 없었다.
- 해결: 여러 줄 편집은 편집 도구로 한다(줄바꿈을 보존). 판별은 PowerShell
  `[regex]::Matches([IO.File]::ReadAllText(path), "`r`n").Count`로 한다. `sed -i`로 한 줄을 바꿀 때 `\r?$`를 쓰면 그 줄의
  CR이 사라져 줄바꿈이 섞이니 피한다. 커밋 시에는 `autocrlf`가 LF로 맞추므로 저장소 내용은 영향이 없다.

### TS-024 PowerShell에서 `python -c "..."` 안의 큰따옴표가 사라져 SyntaxError (2026-10-17)

- 증상: PowerShell 도구에서 `.\.venv\Scripts\python.exe -c "...execute(\"select ...\")..."`를 실행하자
  `SyntaxError: unterminated string literal`. SQL 문자열의 따옴표가 빠진 채 전달됐다.
- 원인: Windows PowerShell 5.1은 네이티브 실행 파일에 인자를 넘길 때 인자 안의 큰따옴표를 제대로 이스케이프하지 않는다.
- 해결: 한 줄 Python은 Bash 도구의 `python - <<'EOF' ... EOF` heredoc으로 실행하고, 길거나 따옴표가 많으면 TS-017처럼
  scratchpad의 `.py` 파일로 실행한다.

### TS-025 HTML 보고서 테스트의 실패 출력이 너무 커서 도구 결과가 잘림 (2026-10-18)

- 증상: `assertIn(text, html)`이 실패하면 unittest가 HTML 전체(수만 자)를 메시지에 넣어, 여러 테스트가 함께 실패할 때 도구 출력
  한도(30KB)를 넘겨 실패 목록조차 읽을 수 없다.
- 해결: 실패한 테스트 id와 마지막 줄(220자)만 찍는 작은 러너 스크립트로 전체 스위트를 돌린다
  (`unittest.TextTestRunner(stream=io.StringIO())`로 실행한 뒤 `result.failures`·`errors`를 요약). 시작 디렉터리는
  `loader.discover("D:/SmithAgent/smith/tests")`처럼 슬래시 경로로 준다(역슬래시 `\t`가 탭으로 바뀐다).
- 예방: 페이지 전체를 비교하는 단언은 `self.assertIn(text, page, text)`처럼 짧은 메시지를 붙이거나, 조각을 잘라 비교한다.

### TS-026 Chrome 확장은 `file://` 미리보기를 열지 못함 (2026-10-18)

- 증상: Claude in Chrome의 navigate가 `file:///D:/.../reports/preview.html`을 "browser-internal or unparseable URL"로 거부한다.
- 해결: `reports` 폴더에서 `python -m http.server 8765 --bind 127.0.0.1`을 백그라운드로 띄우고
  `http://127.0.0.1:8765/<파일>.html`로 연다. 확인이 끝나면 서버를 내린다(로컬 전용 바인딩이라 바깥에서 보이지 않는다).

### TS-027 파일 원장을 쓰는 테스트가 느림: Windows의 SQLite fsync (2026-10-18)

- 증상: 전체 테스트가 12초로 예산(10초)을 넘음. 배송·서술·메일 답변 테스트가 하나에 0.2~0.4초.
- 원인: 원장은 SQLite 기본 내구성(`synchronous = FULL`)으로 열리고, Windows에서는 커밋마다 디스크 동기화에 10~15ms가 든다. 보고서
  발행 한 번이 claim·sending·lineage·finish로 여러 번 커밋한다. 계산 시간은 거의 없었다(cProfile: `sqlite3.Connection.execute`가 대부분).
- 해결: 파일 원장을 쓰는 테스트 모듈이 `setUpModule`에서 `tests/fast_ledger.install()`을 호출해 `synchronous = OFF` 연결을 쓴다.
  운영 코드는 바꾸지 않는다(결과는 같고 테스트가 쓰지 않는 충돌 안전성만 빠짐). 12초 → 6.4초.
- 예방: 새 테스트 모듈이 임시 파일 원장을 쓰면 같은 훅을 넣는다. 느린 테스트는 `--durations 10`으로 먼저 보고, 시간이 SQL 실행에
  몰려 있으면 이 원인을 의심한다.

### TS-028 Git Bash의 `TZ=Asia/Seoul date`가 한국 시간이 아니라 UTC를 냄 (2026-10-19)

- 증상: 수동 가져오기 파일의 `as_of`·`effective_at`을 `TZ=Asia/Seoul date ... +%H:%M:00+09:00`으로 만들었더니 실제 16:30 KST의 이체가
  07:32 KST로 기록됨. 이보다 앞서 손으로 적은 18:00 KST는 "미래 시각"으로 거부됨.
- 원인: Windows의 Git Bash(MSYS) `date`는 IANA 이름 `Asia/Seoul`을 알지 못해 조용히 UTC를 쓴다. 그 값에 `+09:00`을 붙여 9시간 이른
  시각이 되었다. 원장은 정정(`correction`)으로 `effective_at`을 바꾸는 것을 허용하지 않아(revision 1의 시각 유지) 그대로 두었다
  (`transfer-irp-shinhan-2026-topup`, 금액·공제 계산에는 영향 없음).
- 해결: 현재 한국 시간은 Python으로 만든다. `.\.venv\Scripts\python.exe -c "from datetime import datetime, timezone, timedelta;
  print(datetime.now(timezone(timedelta(hours=9))).isoformat(timespec='minutes'))"`.
- 예방: 원장 가져오기 시각은 셸 `date`로 만들지 않는다. 가져오기 전에 시각이 지금보다 앞서고 실제 사건 시각과 맞는지 확인한다.

### TS-029 건강검진 PDF에서 수치를 뽑을 때의 인코딩·레이아웃 (2026-10-25)

- 증상: `pdftotext`(xpdf 4.00) 기본 출력은 한글이 Latin1로 깨지고, `-layout`은 결과지의 막대그래프와 표가 뒤섞인다. 2023·2025
  종합검진 결과지는 쪽의 절반이 그림만 있는 쪽(판독지·공단 양식 스캔)이고, 근골격 리포트는 전부 스캔본이다. Macrogen 장내미생물
  보고서의 텍스트 층은 숫자·영문이 전각으로 한 칸씩 밀려 있다('ＲＰＲＵ' → '2025').
- 해결: `pdftotext -enc UTF-8 -table`(항목명과 올해 값이 같은 줄) 또는 `-raw`(행 순서가 깨끗함; 3열 결과지는 비교 열 두 값 → 항목명 →
  올해 값 순)로 뽑고, 그림만 있는 쪽은 Read 도구로 쪽 범위를 보거나 PyMuPDF로 렌더링해 그림으로 읽는다(PyMuPDF는 저장소 `.venv`가
  아닌 임시 폴더에만 설치). 전각 밀림은 각 문자에서 0xFEE0을 빼고 다시 0x20을 뺀다. 콘솔(cp949)에 '—' 같은 문자를 출력하면
  `UnicodeEncodeError`가 나므로 점검 스크립트는 `PYTHONUTF8=1`로 돌린다(CLI 자체는 `sys.stdout.reconfigure(errors="replace")`).
- 예방: 추출 결과는 `smith health import`의 검증(허용 코드·날짜·숫자/결과어)을 거치고, 불확실한 값은 `uncertain: true`로 표시한다.
  결과지 원본의 쪽마다 이름·등록번호·생년월일이 반복되므로 추출 파일을 정규식으로 한 번 검사한 뒤 들인다.

### TS-030 Bash 도구의 heredoc 안에서 역슬래시 이스케이프가 실제 줄바꿈으로 바뀜 (2026-10-25)

- 증상: Bash 도구의 `python - <<'EOF'` 안에 패치 스크립트를 넣고 문자열에 `\n`을 두 번 이스케이프해 썼는데, 쓰여진 파일에는 실제 줄바꿈이
  들어가 `SyntaxError: unterminated string literal`이 났다(건강 레터 작성기 `_clean`, HTML 단락 분리, 테스트 세 곳).
- 원인: 도구 경로에서 heredoc 본문의 역슬래시 시퀀스가 한 번 더 해석된다(따옴표로 감싼 `'EOF'`도 막지 못함). `\s` 같은 정규식도
  `SyntaxWarning: invalid escape sequence`로 나타난다.
- 해결: 역슬래시가 든 스크립트는 Write 도구로 임시 폴더에 파일로 쓴 뒤 `python 파일`로 실행한다. 짧은 수정은 Edit 도구를 쓴다.
- 예방: heredoc에는 역슬래시가 없는 내용만 넣는다. 패치 뒤에는 `python -W error -c "import 모듈"`로 바로 확인한다.

### TS-031 Google Health API: 다른 범위와 섞인 토큰 거부, 요청 모양은 discovery 문서로 (2026-10-25)

- 증상: `smith health fitbit sync`가 403 `PERMISSION_DENIED Request contains disallowed OAuth scope(s)`(DISALLOWED_OAUTH_SCOPES)로 멈추고,
  하루 합계 요청은 400 `Unknown name "year" at 'range.start'`로 거부됐다.
- 원인: ① Google Health API는 access token에 Gmail·Drive·캘린더 등 다른 API 범위가 함께 들어 있으면 거부한다(한 동의로 모든 범위를
  받는 `smith mail login` 방식과 충돌). ② 참조 문서에 CivilDateTime의 필드가 없어 추측한 모양이 틀렸다.
- 해결: ① Google Health 권한은 `smith health fitbit login`으로 세 읽기 범위만 따로 동의하고 refresh token을 별도 보관(`credentials.
  load_health`). ② `https://health.googleapis.com/$discovery/rest?version=v4`(공개, 인증 불필요)를 받아 스키마를 읽었다: CivilDateTime은
  `{date: {year, month, day}, time: {hours, minutes, seconds}}`. 오류 메시지는 코드가 `notes`에 남겨 다음부터는 바로 보인다.
- 예방: Google API를 새로 붙일 때 참조 페이지가 모호하면 discovery 문서부터 읽는다. API마다 토큰을 따로 둘지 먼저 확인한다.

### TS-032 CI 실패 메일 "Run failed: tests": 새 의존성을 pyproject에 선언하지 않음 (2026-10-25)

- 증상: 건강 레터 커밋 직후 GitHub Actions `tests`가 실패하고 실패 알림 메일이 왔다. 로그: `ModuleNotFoundError: No module named 'PIL'`.
- 원인: 그래프 모듈(`health_chart.py`)이 Pillow를 쓰는데 `pyproject.toml`의 `dependencies`에 없었다. 로컬 `.venv`에는 이미 설치돼 있어
  테스트가 통과했고, CI는 `pip install -e .`만 하므로 빠졌다.
- 해결: `dependencies`에 `Pillow` 추가. 실패 알림은 GitHub가 실패할 때만 보내므로 CI가 통과하면 멈춘다.
- 예방: 새 import를 넣으면 `pyproject.toml`에 선언하고, 커밋 전에 깨끗한 환경 기준으로 확인한다
  (`.\.venv\Scripts\python.exe -m pip freeze | findstr /i 이름`으로 설치 여부만 믿지 않는다).

### TS-033 Codex CLI headless: 구버전 사본, 시작 안내 오류 항목, 리뷰 모드와 출력 스키마 (2026-10-26)

- 증상 1: `~/.codex/.sandbox-bin/codex.exe`(0.119 알파, Codex 앱이 쓰는 사본)로 `codex exec`를 돌리자
  "The 'gpt-5.6-sol' model requires a newer version of Codex"로 실패했다.
  원인: PATH에 `codex`가 없었고 앱 내부 사본은 서버 모델 목록보다 오래됐다. 해결: `npm i -g @openai/codex@0.164.0`.
  `codex.find_codex()`는 npm 런처(`codex.cmd`) 대신 `node_modules\@openai\codex\...\codex-win32-x64\...\codex.exe`를
  실행하고, 확인한 버전(`codex.VERSION`)이 아니면 거부한다. 최신 모델 목록은 `codex debug models`(캐시 파일
  `models_cache.json`은 다른 클라이언트가 쓴 옛 목록일 수 있다).
- 증상 2: 도구를 끈 호출이 `tool-attempt: error`로 실패했다. 원인: `--json` 이벤트의 `error` 항목은 턴 시작 전 Codex의 안내
  ("인식하지 못한 설정 무시", "code-mode host is disabled")였고 모델 동작이 아니었다. 해결: `turn.started` 뒤의 항목만
  검사하고, 0.164가 모르는 설정(`include_apply_patch_tool`, `tools.view_image`)은 뺐다.
- 증상 3: 리뷰 스크립트에서 `--ignore-user-config`를 쓰면 모든 읽기 명령이 "blocked by policy"로 거부됐다. 원인: 사용자
  설정의 `[windows] sandbox = "elevated"`가 빠졌다. 해결: 개발용 리뷰는 사용자 설정을 유지한다(런타임 독자는 셸이 없으므로
  무시해도 된다). 또 `codex exec review`는 `--output-schema`를 무시하고 문장으로 답하며, 대상(`--uncommitted` 등)과 맞춤
  지시를 함께 받지 않는다. 그래서 `scripts/codex_review.py`는 일반 `codex exec`에 리뷰 지시와 대상을 넣는다.
- 증상 4: `--json` 이벤트 속 한국어 문장이 깨졌다(콘솔 코드 페이지). 해결: 답은 `-o` 파일로 받아 UTF-8로 읽는다.
- 예방: Codex를 올릴 때는 `codex features list`로 새로 기본 켜진 도구를 확인해 `codex._TOOL_FEATURES`에 넣고, 파일 읽기·웹
  검색을 시키는 적대적 프롬프트로 이벤트에 도구 항목이 없는지 본 뒤 `VERSION`을 바꾼다.
- 증상 5(같은 날): 리뷰 세 번(`gpt-6-astra` xhigh, 각 6~7분) 뒤 Codex 호출이 모두 실패했다. 이벤트:
  `{"type":"error","message":"You’ve hit your usage limit. ... try again at 1:50 PM."}`와 같은 문장의 `turn.failed`, 종료 코드 1.
  원인: ChatGPT 플랜(Pro 아님)의 Codex 사용량 한도. 기계용 코드가 없어 `codex.check_events`가 문장으로 `usage-limit`을 판별한다.
  리포트 첫 독자는 Claude로 폴백하고, 리뷰 스크립트는 종료 코드 3으로 Claude Code `/code-review` 대체를 안내한다.
  예방: Codex 전부(독자·리뷰)를 `gpt-6.1-sol` high로 바꿨고(사용자 결정, 5시간당 약 3배), 개발 리뷰는 의미 있는 변경에만 돌리고, 정기 리포트(월·목 06:00) 직전에는 몰아서 돌리지 않는다.

### TS-034 Claude Code headless 실행이 `launch-failed`: Windows 명령줄 32,767자 한도 (2026-10-28)

- 증상: 보고 해석 단계가 1초 만에 `Narrative (...) failure: launch-failed`로 끝났다. 직접 재현하면
  `FileNotFoundError [WinError 206] 파일 이름이나 확장명이 너무 깁니다`가 난다.
- 원인: `--system-prompt`로 넘긴 30,071자 지시문과 스키마를 합친 명령줄이 32,996자였다. `CreateProcess` 한도는 32,767자다.
- 해결: 지시문은 작업 폴더의 파일로 쓰고 `--system-prompt-file`로 넘긴다. 명령줄이 32,000자를 넘으면
  `command-too-long`으로 미리 거부한다(BUG-2026-005).
- 예방: 긴 텍스트(지시문, 데이터, 스키마)는 인자가 아니라 stdin이나 파일로 넘긴다. `launch-failed`가 보이면 먼저
  `subprocess.list2cmdline(args)` 길이를 잰다.

### TS-035 PowerShell에서 `aside repl`에 넘긴 스크립트의 한글이 깨져 `DOMException` (2026-11-01)

- 증상: Evernote 웹 탭에서 `[aria-label="노트 목록"]` 같은 한글 선택자를 쓴 `aside repl "..."`이 `Error: DOMException`으로 끝났다.
  `includes('불러오는 중')` 같은 한글 비교도 오류 없이 틀린 값(false)을 냈다. 한글이 없는 스크립트는 정상이었다.
- 원인: Windows PowerShell 5.1이 네이티브 실행 파일에 넘기는 인자의 한글을 시스템 코드 페이지로 바꿔 깨뜨린다(TS-024와 같은 경로).
- 해결: `aside repl` 스크립트는 Bash 도구에서 `read -r -d '' S <<'EOF' ... EOF` 후 `aside.exe repl "$S"`로 넘긴다. 한글이 그대로 전달된다.
- 참고: Evernote 웹의 노트 목록 항목은 `button[id$="_qa-NOTES_SIDEBAR_NOTE"]`(id 앞부분이 노트 GUID), 본문은 이름이
  `qa-COMMON_EDITOR_IFRAME`인 iframe의 `document.body.innerText`로 읽힌다. 목록은 가상 스크롤이라 스크롤해야 뒤 항목이 생긴다.
- 덧붙임: 정규식·역슬래시가 든 repl 스크립트는 Bash heredoc 대신 scratchpad의 `.js` 파일로 쓰고 `aside.exe repl "$(cat 파일)"`로
  넘긴다(TS-030과 같은 이스케이프 손상). Smith 코드는 `subprocess`에 인자 목록으로 넘기므로 셸을 거치지 않아 문제가 없다.

### TS-036 Evernote 웹 목록을 빠짐없이 모으기: 가상 스크롤과 `aside repl` 120초 한도 (2026-11-01)

- 증상: 기본 노트북(화면 표시 255개)의 목록이 실행마다 206·209·229·239개로 달랐다. 작은 스크롤로 고치자 255개가 모였지만 115~118초가
  걸려 한 번은 `aside-timeout`으로 실패했다.
- 원인: ① 가상 스크롤은 화면 근처 행만 그리는데 화면 높이의 80%씩 내리면 그리기가 따라오기 전에 다음 위치로 넘어가 중간 행이 한 번도
  DOM에 나타나지 않았다. ② `aside repl` 한 번은 120초가 한도다(탭 열기와 앱 로딩에 15~30초).
- 해결: 40%씩 내리고 첫 행이 바뀔 때까지(최대 약 1초) 기다린다. 화면 수에 못 미치면 끝에서 조금 올렸다 내리며 최대 30초 더 기다린다.
  호출은 스크립트 시작부터 90초 예산에서 스스로 멈추고 스크롤 위치를 알려, 다음 호출이 그 위치부터 이어 받는다(`evernote._list_source`).
- 예방: 목록은 화면이 밝힌 개수와 모은 개수를 늘 함께 기록한다(`found/expected`). 덜 모인 소스는 예전 노트를 지우지 않는다.

### TS-037 하루 일과 메일이 `build-PayloadRejected`로 세 번 실패: 역사 항목이 주소로 오인됨 (2026-11-03)

- 증상: 11/03 하루 일과 메일이 06:27·06:31·06:46 세 번 `daily 2026-11-03: failed (build-PayloadRejected)`로 실패해 하루 재시도
  한도(`MAX_ATTEMPTS = 3`)에 걸렸고 발송되지 않았다. 로그에는 어떤 규칙에 걸렸는지 남지 않는다.
- 원인: '역사의 오늘' 후보(한국어 위키백과) "서울 강남구 테헤란로 8중 추돌 사고"의 "테헤란로 8"이 `korean-address` 규칙에 맞아,
  작성기 payload의 `check_outbound`가 메일 전체를 거부했다. 뉴스·토크 등 다른 웹 텍스트와 달리 `history.for_model`만
  `mask_identifiers`를 거치지 않았다.
- 해결: `history.for_model`이 사건 문장을 `mask_identifiers`로 가린 뒤 넘긴다. 당일 메일은 `smith daily send --model --force`로 보냈다
  (한도에 걸린 날은 `--force` 없이는 `skipped`).
- 예방: 웹에서 온 텍스트를 모델 payload에 넣을 때는 언제나 `mask_identifiers`를 먼저 거친다. 어느 규칙에 걸렸는지는
  `daily_writer.check_outbound`를 감싸 payload를 경로별로 훑는 진단 스크립트로 찾는다(모델 호출·발송 없이).

### TS-038 화요 투자·시장 보고 서술이 비용 상한(`error_max_budget_usd`)에 걸려 종목 의견 없이 발송 (2026-11-03)

- 증상: 11/03 06:27 화요판이 `Narrative (markets) failure: exit-1`로 서술 없이 나갔다. 모든 종목이 "의견 없음"이었다.
  `advice_runs.advice`에 `{"detail": "error_max_budget_usd"}`가 남아 있었다.
- 원인: 서술 호출의 `--max-budget-usd`가 5.00이었다. 화요판 비용은 10/27에 4.39달러였고, 11/03 입력은 145k자로 지난주(120k자)보다
  5분의 1 커져 상한을 넘었다. 화요판은 종목 수만큼 입력이 커서 다른 요일(2.5~3.5달러)보다 먼저 닿는다.
- 해결: `narrative.BUDGET_USD`를 10.00으로 올렸다. 정액 구독이라 상한은 폭주 방지용일 뿐 비용 절감 장치가 아니다.
- 예방: `advice_runs`의 `cost_usd`가 상한의 80%를 넘으면 다음 회차 전에 상한을 다시 본다. 실패 사유는 `report-runs.log`에는
  `exit-1`만 남으니 `advice_runs.advice.detail`에서 확인한다.

### TS-039 공시 안내가 "공시 해석을 만들지 못해" 문구로 발송, 원인 기록 없음 (2026-11-06)

- 증상: 11/06 07:15 공시 안내(SEC 8-K 1건)가 해석 없이 나갔다. 같은 시각대(11/05 20:46~11/06 낮)에 조사 `exit-1`, 서술 `PermissionError`,
  배당 조사 `exit-1`, 질문 답변, 저녁 메일 `PermissionError`가 함께 실패했다. 같은 공시를 11/07에 다시 해석하면 51초에 성공했다(일시 실패).
- 원인(추정): 호출 실패 사유가 `logger.warning`으로만 남는데 예약 실행(pythonw)에는 로그 핸들러가 없어 사유가 사라졌다.
  `PermissionError`는 `headless.run`에서 임시 작업 폴더 정리(`TemporaryDirectory`)만이 감싸지 않은 채 던질 수 있는 예외이고,
  Windows에서 CLI 자식 프로세스가 폴더를 쥐고 있으면 정답을 받고도 정리 단계에서 버려진다. `codex.py`는 이미 같은 옵션을 쓴다.
  `exit-1` 쪽(한도·로그인 등 Claude 쪽 일시 오류)은 사유를 알 수 없었다.
- 해결: `headless.run`이 `ignore_cleanup_errors=True`로 정리 오류를 무시한다. `headless.describe_failure`가 메시지 없이 예외 종류·OS 오류
  번호·마지막 프레임(파일:줄)만 만들어, 사건 안내의 `error_code`·`details.research_error`·`report-runs.log`에 남긴다. 공시 해석이 실패하면
  첫 시도에서는 보내지 않고(`pending`, `reading-…`) 다음 점검에서 한 번 더 시도하며, 두 번째 실패에만 사실만 보낸다.
- 예방: 새 외부 호출은 실패 사유를 원장이나 `report-runs.log`에 남긴다. `logger`만으로는 예약 실행에서 보이지 않는다.

### TS-040 세금 메모 첫 문장이 "아래 통로"를 가리켰지만 레터에는 첫 문장만 나감, 그 질문의 답변도 실패 (2026-11-06 ~ 11-10)

- 증상: 11/06 금요 세금판 "금융소득종합과세 선제 방어" 메모가 "처음부터 아래 통로에 나눠 두십시오"로 끝났는데 통로 목록이 보이지 않았다.
  고객 답장("아래 통로가 뭐야")은 TS-039와 같은 시각대의 `exit-1`로 세 번 모두 실패해 4일 동안 답이 없었다.
- 원인: 세금 메모는 레터에 `_first_sentence`만 싣는다(`report_html._tax`, `_household_tax`). 통로 목록은 같은 메모의 뒤쪽 문장에 있었다.
  답변 실패는 시도 3회를 다 쓰면 다시 잡지 않는 설계(`ledger.MAX_ANSWER_ATTEMPTS`)라 일시 오류가 지나간 뒤에도 남았다.
- 해결: `tax._person_guard` 첫 문장에 통로 이름(ISA·연금저축·IRP·해외주식)을 직접 넣었다. 실패한 질문은 DB를 백업한 뒤
  `attempts`를 2로 내려 `smith mail answer`로 한 번 더 답했다(첫 재시도는 Gmail `http-403` 일시 거부, 두 번째에 성공).
- 예방: 레터에 첫 문장만 나가는 글(세금 메모, 제안 이유 등)은 첫 문장 안에서 뜻이 끝나야 한다. "아래", "다음" 같은 지시어로 잘리는
  뒷부분을 가리키지 않는다. 주간 점검 때 `mail_questions`의 `failed`(시도 소진) 행을 확인한다.

### TS-041 `evidence_points`의 값을 모두 숫자로 읽어 보기 생성이 멈춤 (2026-11-11, 배포 전 발견)

- 증상: 스톡옵션용 대만 종가를 보기(`view.quotes`)에 넣는 첫 구현이 실제 원장 점검에서 `decimal.InvalidOperation`으로 멈췄다. 합성 테스트는 통과했다.
- 원인: `evidence_points`에는 금리·지수 숫자뿐 아니라 배당·재무·내부자 기록이 JSON 문자열로 함께 들어 있다(`dividends`, `fundamentals`,
  `insiders`). 모든 시리즈에 `evidence.latest`(숫자 변환)를 돌렸다.
- 해결: provider가 `twse`인 점만 시세로 읽는다. 다른 provider의 JSON 점을 넣은 회귀 테스트를 더했다.
- 예방: `evidence_points`를 읽는 새 코드는 provider·series를 먼저 고른 뒤 값을 해석한다. 원장 구조를 바꾸는 기능은 커밋 전에 실제 DB
  복사본이나 읽기 전용 연결로 한 번 돌려 본다(합성 데이터에는 다른 기능이 남긴 행이 없다).

### TS-042 Aside로 연 `map.naver.com` 탭이 `closeTab`으로 닫히지 않고 고객 탭으로 남음 (2026-11-15)

- 증상: 맛집 추천 시험에서 `openTab('https://map.naver.com/p/search/…')` 뒤 `closeTab`이 "tab is no longer in the Agent Tabs
  group, so it was left open for the user"를 내고 탭이 Aside 브라우저에 남았다. 다시 붙여 닫아도 떼어 내기만 한다.
- 원인: 네이버 지도 쪽이 탭 상태를 바꿔(주소 갱신·iframe) Aside가 에이전트 탭 묶음에서 빠진 것으로 본다(추정).
- 해결: 검색 목록을 iframe 원본인 `https://pcmap.place.naver.com/restaurant/list?query=…`로 직접 연다. 이 탭은 정상적으로 닫힌다.
  남은 탭은 고객에게 직접 닫아 달라고 했다.
- 예방: Aside 스크립트는 감싸는 페이지보다 내용 iframe의 원본 주소를 연다. 새 사이트는 먼저 `listBrowserTabs()`로 탭이 남지 않는지 본다.

### TS-043 관광공사 TourAPI 응답이 오류로 잡히고, 서울 문화행사의 날짜 거르기가 듣지 않음 (2026-11-18)

- 증상: 나들이 추천(FR-57) 첫 실호출에서 `KorService2`·`TatsCnctrRateService`가 모두 `result-0000`으로 실패했다. 서울 열린데이터광장
  `culturalEventInfo`는 경로의 DATE 값을 줘도 지난 행사(6월)가 섞여 왔고, `https://openapi.seoul.go.kr:8088`은 SSL 오류였다.
- 원인: 관광공사 서비스는 정상 코드를 `"0000"`으로 보낸다(기상청·천문연은 `"00"`). 서울 API의 DATE 인자는 목록을 줄이지 않으며
  (전시/미술 337건이 DATE 유무와 같음), 그 포트는 HTTP만 연다.
- 해결: `datagokr.call`이 `"00"`과 `"0000"`을 모두 정상으로 본다. 서울 행사는 분류(CODENAME)마다 1,000건씩 받아 날짜를 코드가
  거른다(`outing_sources`). 서울 키는 HTTP 경로에 실리므로 URL을 예외·로그에 넣지 않는다.
- 예방: 새 공공 API는 성공 코드와 필터가 실제로 줄이는지(건수 비교)부터 실측한다.

### TS-044 PowerShell 일괄 치환에서 한 쌍짜리 배열이 풀려 파일 전체의 글자가 바뀜 (2026-11-18, 개발 중)

- 증상: `@{ 'file' = @(@('찾을 말','바꿀 말')) }`로 여러 파일을 고치자, 쌍이 하나뿐인 파일에서 `(`가 모두 `성`으로, `#`이 모두
  공백으로 바뀌었다(`docs/daily-design.md`, `src/smith/outing.py`).
- 원인: PowerShell은 원소 하나짜리 바깥 배열 `@(@(a, b))`을 `@(a, b)`로 펼친다. 그래서 반복 변수가 문자열이 되고 `$p[0]`·`$p[1]`이
  첫 두 글자가 되어 `Replace`가 그 글자를 전부 바꿨다.
- 해결: Claude Code의 편집 전 백업(`~/.claude/file-history/<세션>`)과 세션 기록(JSONL)의 Edit·Write 입력을 다시 적용해 재구성했다.
  재구성본에 같은 손상을 가한 결과가 손상된 파일과 바이트 단위로 같은 것을 확인한 뒤 썼다(그 사이 다른 세션의 편집이 없었음을 증명).
- 예방: 여러 파일 치환은 Edit 도구나 Python으로 한다. PowerShell에서 쌍 목록이 필요하면 `,@('a','b')`처럼 앞에 쉼표를 붙이고,
  찾을 말이 없으면 아무것도 쓰지 않고 멈추게 한다.

### TS-045 헤드리스 Edge 스크린샷이 임시 프로필을 남겨 C: 드라이브가 가득 참 (2026-11-19, 개발 중)

- 증상: 미리보기를 폰 폭으로 찍던 중 `cat: write error: No space left on device`. C: 여유 공간이 0MB였다.
- 원인: `msedge --headless=new --screenshot=...`을 실행할 때마다 `%TEMP%\HeadlessEdge<숫자>` 프로필 폴더(약 5MB)가 남는다.
  하루에 68개, 362MB가 쌓였다. C:는 원래 여유가 거의 없었다.
- 해결: `Get-ChildItem $env:TEMP -Directory -Filter "HeadlessEdge*" | Remove-Item -Recurse -Force`(Edge 헤드리스 프로세스가 없을 때).
- 예방: 스크린샷 명령에 `--user-data-dir="<scratchpad>\edge-profile"`을 주어 한 폴더만 쓰고, 끝나면 그 폴더를 지운다.
  `Start-Process -Wait`는 Edge의 crashpad-handler가 남으면 끝나지 않는다(5분 제한에 걸렸다). `-Wait` 없이 띄우고 스크린샷 파일이 생길 때까지 기다린 뒤, 명령줄에 그 프로필 폴더가 있는 `msedge` 프로세스만 종료한다.

### TS-046 Bash 도구의 긴 인라인 Python(heredoc)이 실행 전에 파싱 오류로 멈춤 (2026-11-21, 개발 중)

- 증상: Git Bash에서 python - <<'EOF' 로 여러 줄 패치 스크립트를 넘기면 unexpected EOF while looking for matching 오류가 나고
  스크립트는 한 줄도 실행되지 않는다. 짧은 heredoc은 된다.
- 원인: 정확한 원인은 확인하지 못했다. 삼중 따옴표와 역따옴표, 작은따옴표가 섞인 수십 줄짜리 본문에서 두 번 재현됐다.
- 해결: 스크립트를 스크래치패드에 파일로 쓰고(Write) 그 파일을 실행한다.
- 예방: 여러 군데를 고치는 치환은 처음부터 파일 스크립트로 하고, 찾을 문자열이 정확히 한 번 나오는지 assert한 뒤 마지막에 한 번만 쓴다
  (중간에 실패하면 아무것도 바뀌지 않는다). 치환 순서 때문에 앞선 치환이 뒤 치환의 기준 문자열을 바꾸는 경우도 같은 assert가 잡는다.

### TS-047 작업 중인 스키마 단계가 예약 작업으로 실제 원장에 이미 적용됨 (2026-11-21, 개발 중)

- 증상: 원장 v23 단계를 쓰고 한 시간쯤 뒤 같은 단계에 열 하나를 더했는데, 실제 `data/smith.db`는 이미 v23이라 그 열이 없었다
  (`no such column: since`). 복사본으로만 시험했고 실제 원장에는 손댄 적이 없었다.
- 원인: 작업 스케줄러가 15분마다 `smith report run-due`를 이 작업 폴더의 코드로 실행한다. `ledger.connect`가 열 때마다 이전 단계를
  적용하므로, 저장한 순간의 스키마 단계가 다음 실행에서 실제 원장에 들어간다.
- 해결: v23을 처음 적용된 모양으로 되돌리고, 추가 열은 v24 단계(`ALTER TABLE … ADD COLUMN` + 채우기)로 옮겼다.
- 예방: 스키마 단계는 파일에 저장하는 순간 배포된 것으로 본다. 한 번 저장한 `_V<n>`은 고치지 않고 다음 번호로 잇는다. 단계를 쓰기
  전에 표의 모양을 확정하고, 확인은 `sqlite3.connect("file:data/smith.db?mode=ro", uri=True)`의 `PRAGMA user_version`으로 한다.
  같은 이유로 작업 중 반쯤 고친 코드가 예약 실행에 쓰일 수 있으니, 발송 시각(06:00, 21:00 무렵)에는 큰 수정을 걸쳐 두지 않는다.

### TS-048 헤드리스 Chrome으로 폰 폭을 잴 때 결과가 비어 나옴 (2026-11-30, 개발 중)

- 증상: `chrome --headless=new --dump-dom`과 Edge 모두 출력이 비었다. 스크린샷은 생기지 않았고, 생겨도 375px을 주었는데 화면 폭은
  512px이었다.
- 원인: ① `%TEMP%`가 8.3 짧은 이름(`C:\Users\MICHAE~1\...`)이라 그 경로로 만든 `file:///` 주소는 아무것도 열지 못한다. ② 이 환경에서는
  `--dump-dom`의 표준 출력이 잡히지 않는다. ③ Windows의 헤드리스 창은 약 500px보다 좁아지지 않는다.
- 해결: `Path(...).resolve()`로 긴 경로를 만든다. 결과는 페이지 스크립트의 `console.log`로 내보내고 `--enable-logging --log-level=0`이
  프로필 폴더에 쓰는 `chrome_debug.log`에서 읽는다. 로그는 브라우저가 끝난 뒤에 늦게 써지기도 하므로 잠시 기다리며 다시 읽는다.
  폭은 창 대신 `body`의 폭을 폰 폭으로 고정해 잰다. `scripts\phone_fit.py`가 이 방식이다.
- 예방: 측정마다 새 프로필 폴더를 쓴다(직전 실행의 도우미 프로세스가 로그를 잡고 있을 수 있다). 끝나면 지운다(TS-045, 프로필 하나에
  수 MB씩, 이번에 316MB가 쌓였다).

### TS-049 Evernote 동기화가 `app-not-ready`로 한 건도 읽지 못함: 열려 있던 다른 Evernote 탭 (2026-12-03)

- 증상: 12/1 새벽부터 Evernote 동기화가 모든 출처에서 `app-not-ready`, 읽은 노트 0건. 로그인은 되어 있었다.
- 원인: Evernote 웹앱이 새 버전을 내면, 같은 브라우저에 예전 버전의 Evernote 탭이 열려 있는 동안 새 탭은 "New Evernote update
  available. Please close all the other Evernote tabs, then reload"만 보이고 앱을 띄우지 않는다. Aside에 고객이 로그인할 때 쓴 탭이
  남아 있었다(`listBrowserTabs()`로 확인). 스크립트의 새로고침으로는 풀리지 않고, 고객 탭은 스크립트가 닫을 수 없다(TS-042).
- 해결: 이 화면을 `other-tab-open`으로 구분해 기록한다. 고객이 Aside의 Evernote 탭을 닫으면 다음 동기화부터 읽는다.
- 예방: 로그인 뒤 Evernote 탭을 닫아 달라고 안내한다. 이런 고장은 3일 넘으면 운영 안내 메일이 간다(FR-66). 화면 진단은
  `aside repl`로 `document.body.innerText` 앞부분과 버튼 이름만 읽으면 된다(노트 내용은 읽지 않는다).

### TS-050 Bash heredoc 안의 `\\`가 `\` 하나로 줄어듦 (2026-12-03, 개발 중)

- 증상: 치환 스크립트를 `cat > 파일 <<'EOF'`로 쓰면서 Python 문자열에 역슬래시 두 개를 적었는데, 파일에는 하나만 들어갔다. 고친 소스에
  `invalid escape sequence` 경고가 났고, PowerShell 스크립트의 경로 비교 문자열도 달라졌다.
- 원인: 확인하지 못했다(TS-046과 같은 계열로 보인다).
- 해결·예방: 역슬래시가 든 내용은 heredoc으로 쓰지 않는다. Write·Edit 도구로 쓰거나 스크립트에서 `chr(92)`로 만든다. 쓴 뒤 경고와
  `git diff`로 확인한다.
