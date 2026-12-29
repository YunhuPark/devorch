# DevOrch 상세 레퍼런스

AI에게 코드를 맡겨도 되는지 **판단하고 통제**하는 엔진.
여러 LLM을 연결하는 도구가 아니라, 작업의 위험도·영향 범위를 분석해 모델을 배정하고, 독립 검증 → 사람 승인 → 감사 기록까지 관리합니다.

```
Task → Analyze → Risk → Impact → Route → Implement → Independent Review → Evaluate → Human Approval → Apply/Test → Audit
```

## 빠른 시작

**Windows (PowerShell)** — Python 3.11+ 와 git 이 필요합니다.
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1          # 실행 정책 오류가 나면: Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
pip install -e ".[dev,llm]"
```
**macOS / Linux**
```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev,llm]"
```
설치가 `No such file or directory: ...\anthropic\types\...` 같은 오류로 실패하면 Windows 경로 길이 제한 때문입니다(2026-10-12 깊은 폴더에서 재현, `C:\dv\venv` 처럼
짧은 경로의 venv 로는 성공). 짧은 경로에 venv 를 만들거나 [Windows 긴 경로 지원](https://pip.pypa.io/warnings/enable-long-paths)을 켜세요.

그다음 (공통):
```
devorch quickstart                             # 처음이라면 이 하나로: git 확인 → 초기화 → 점검 → 정책 승인 → MCP 등록 명령과 첫 요청 예시 (--mock 연결 시험, --write-mcp-json)
devorch doctor                                 # 이 컴퓨터에서 막히는 곳을 점검하고 해결 방법을 알려줌 (네트워크·LLM 호출 없음, 키 값은 출력 안 함)
devorch init                                   # .devorch/config.yaml, policy.yaml 생성 + 채워야 할 항목(model, 단가)과 다음 단계를 안내
devorch policy accept                          # (사람이 직접) 정책·설정을 확인하고 승인. 승인한 상태와 달라지면 에이전트 도구가 멈춤. `policy status` 는 무엇이 바뀌었는지 보여 줌
devorch audit                                  # 감사 로그의 서명 사슬 검증: 중간 수정·삭제·순서 변경·끝부분 잘림을 찾음 (이상 시 종료 코드 1)
devorch usage                                  # 감사 로그에서 작업별·provider별·날짜별 실제 지출 집계 (--days 7, --json). 단가 없는 호출은 $0이 아니라 '알 수 없음'으로 표시
devorch analyze "로그인 기능에 JWT 인증 추가해줘"   # LLM 호출 없이 위험도/영향/라우팅/예상 비용 출력
devorch run "로그인 JWT 인증 추가" --mock         # 가짜 Provider로 전체 워크플로 시연
devorch review --git-range HEAD~1..HEAD --task "로그인 JWT 인증 추가"   # 정책이 정한 독립 리뷰어에게 실제 변경을 리뷰받음
pytest
```
- `devorch` 명령이 실행되지 않으면(런처 문제) `python -m devorch ...` 로 똑같이 실행됩니다.
- **API 키는 환경변수로만** 넣습니다. PowerShell: 키를 복사한 뒤 `$env:OPENAI_API_KEY = (Get-Clipboard -Raw).Trim()`. 입력창에 `Ctrl+V` 로 붙여넣는 방식(`Read-Host -AsSecureString`)은 이 환경에서 제어문자 하나만 들어가 실패했습니다.
  OpenAI·Gemini 는 `config.yaml` 에 **모델 ID와 단가(100만 토큰당 USD)** 도 직접 적어야 합니다(추측하지 않습니다). 상태는 `devorch doctor` 로 확인하세요.
- `devorch review`: 작업 트리(기본) / `--git-range A..B` / `--diff-file` 의 변경을 리뷰합니다. **실행 전에 예상 비용을 보여주고 확인을 받으며**, 끝나면 실제 비용과 비교합니다.
  자격증명이 있거나 너무 큰 diff, 비용 상한을 넘을 것 같은 리뷰는 호출 전에 거부합니다. 위험 수준은 `--level` 로 **높이기만** 가능합니다. `NOT_READY` 면 종료 코드 1이라 CI 게이트로 쓸 수 있습니다.

### Windows 테스트 실행에 대해
`npm`/`mvn`/`gradle` 은 Windows 에서 `.cmd`/`.bat` 실행 파일이라, 이전에는 **테스트 단계가 항상 "실행 파일을 찾을 수 없음"으로 실패**했습니다(JS·Java 프로젝트가 Windows 에서 쓸 수 없었음).
이제 `PATHEXT` 로 실행 파일을 찾되 **현재 디렉터리와 상대 경로 PATH 항목은 검색하지 않고**(AI가 worktree 에 쓴 `npm.cmd` 가 이기지 못하게), 배치 파일이 cmd.exe 를 거치므로
인자에 `%` `^` `!` `"` 가 있으면 거부합니다. `devorch doctor` 가 테스트 명령의 실행 파일을 찾을 수 있는지 알려줍니다. 실제 `npm`/`mvn` 으로는 아직 돌려 보지 못했고, 가짜 `.cmd` 로 검증했습니다(**미검증**).

## 통제 장치가 지켜 주는 것과 지켜 주지 못하는 것 (신뢰 모델)

DevOrch가 통제하려는 에이전트는 보통 프로젝트 폴더에 파일을 쓸 수 있습니다. 그래서 상태 파일을 그냥 믿지 않습니다.
- **승인과 작업 기록은 서명됩니다.** 서명 키는 프로젝트 밖(`~/.devorch/state.key`, 환경변수 `DEVORCH_KEY_FILE` 로 변경)에 있습니다. 파일 하나를 직접 써서 "승인됨"으로 만들면 서명이 맞지 않아 무시되고, 작업 기록을 고쳐도 거부됩니다(2026-10-14 이전에는 둘 다 가능했고 재현했습니다).
- **샌드박스 없이 승인이 필요한 변경을 다루면 경고가 뜹니다.** `analyze_task` 와 `approval_required` 응답, 사람이 보는 `devorch approve` 화면, `devorch doctor` 에 "테스트가 이 컴퓨터에서 실행되므로 신뢰할 수 없는 에이전트는 스스로 승인할 수 있음"이 나옵니다. 더 엄격하게 쓰려면 `policy.yaml` 에 `approval: {require_sandbox_for_approval: true}` 를 켜세요(기본 꺼짐) — 그러면 Docker 샌드박스가 없을 때 사람 승인이 필요한 변경의 테스트는 **실행하지 않고 거부**합니다(승인이 필요 없는 변경은 그대로). 이 옵션은 MCP·`devorch review` 흐름에 적용되고, `devorch run` 은 승인이 같은 프로세스 안에서 이뤄져 해당이 없습니다.
- **위험도 분류는 작업 문장과 파일 *경로*의 키워드로 추측하므로, 민감한 파일은 소유자가 지정하세요(`protected_paths`).** 실제 저장소에서 발행 큐의 상태를 바꾸는 `src/db.py` 수정이 문장·경로 어디에도 위험 신호가 없어 LOW(리뷰어·승인 없음)로 커밋된 사례가 있었습니다(2026-10-18, `docs/DOGFOOD_LOG.md`). `policy.yaml` 에 `protected_paths: [{pattern: "src/db.py", min_level: high}]` 처럼 적으면 diff 가 그 경로를 바꿀 때 위험도가 **그 수준까지 올라가고(내려가지는 않음)** 리뷰어·승인이 따라옵니다. 패턴은 `/` 로 끝나면 폴더, `/` 가 없으면 파일 이름(어느 폴더든), 그 외는 저장소 기준 경로(`*` 사용 가능)입니다. `devorch doctor` 가 추적 파일과 일치하지 않는(오타일 수 있는) 패턴을 알려 줍니다. **경로만 보는 한계는 그대로**라, 지정하지 않은 파일 안의 위험한 편집은 여전히 알아채지 못합니다.
- **테스트를 약하게 만드는 변경은 diff 의 *내용*으로 알아챕니다(기본값: 조언만).** 실패하는 테스트를 지우거나 건너뛰게 하거나 `assert True` 로 바꾸면 테스트 단계가 "통과"하므로, 테스트 파일의 변경된 줄에서 ① 테스트 파일 삭제 ② 테스트 함수 순감소 ③ skip/xfail 추가 ④ 항상 참인 단언 추가 ⑤ 단언 2개 이상 순감소(①② 없을 때)를 찾습니다. 기본값(`policy.yaml` 의 `test_weakening: advise`)에서는 리뷰 응답의 `notes` 와 감사 로그에 "테스트 약화 의심"만 남기고 위험도는 올리지 않습니다. **예외 하나(2026-12-27): 테스트 함수가 든 테스트 파일이 통째로 사라지고(빈 파일 포함) 소스 파일 삭제는 없으며 테스트가 순감소하면, 기본값에서도 사람 승인을 요청합니다**(리뷰어는 붙지 않아 비용 0; 새 공개 저장소 5곳 커밋 3,674개 중 0.79%에서 걸림, 그중 약화는 4/25). 파일은 남기고 테스트 일부만 지운 경우는 여전히 조언만 합니다. `enforce` 로 켜면 한 종류면 최소 MEDIUM(리뷰어 추가), 두 종류 이상이면 HIGH(사람 승인)로 올리고(올리기만), `off` 는 아무것도 하지 않습니다. 모델을 쓰지 않아 비용이 없습니다. **실제 공개 저장소 6곳의 테스트 변경 커밋 4,840개로 측정했더니(`docs/TEST_WEAKENING_EVAL.md`) 약화의 약 6할(5/8, 95% 구간 31~86%)을 잡았지만, 걸린 것의 대부분이 정당한 변경이었습니다(정밀도 1/56 = 1.8%, 불명을 모두 약화로 쳐도 상한 8.3%). 그래서 기본을 조언으로 둡니다.** 이 측정은 사람이 쓴 커밋이라 AI 에이전트가 테스트를 지우는 경우의 기저율은 알 수 없고, 에이전트에서는 정밀도가 더 높을 수도 있습니다(미측정). 한계: Python·JS/TS·Java·Go·Rust 패턴만 인식, 줄 패턴 휴리스틱이라 형태를 유지한 약화(기댓값 완화, try/except 로 삼키기, parametrize 에서 실패 케이스 삭제)·`self.skipTest(`·주석 처리한 단언·CI 매트릭스 제외는 놓치거나 잘못 셉니다.
- **코드를 쓴 모델과 같은 회사의 리뷰어는 다른 회사로 바꿉니다(2026-12-27, 기본 켜짐, `policy.yaml` 의 `avoid_same_vendor_review: false` 로 끔).** 에이전트가 `devorch_analyze_task` 의 `author_model` 로 알린 이름과 접속한 프로그램 이름(claude-code, codex …)으로 회사를 추정합니다. 둘이 다르면 두 회사를 모두 피합니다. 후보는 **정책에 이미 적힌 회사 중 지금 호출할 수 있는 곳**뿐이라, 고르지 않은 회사로 코드가 나가지 않습니다. 바꿀 곳이 없으면 그대로 리뷰하고 `author.notes` 에 적습니다. **위험도·테스트·사람 승인은 작성 모델과 상관없이 똑같습니다**(이름은 에이전트의 주장이라 틀릴 수 있음). `devorch review --author-model <이름>` 도 같습니다. **한계:** 다른 회사 리뷰어가 결함을 더 찾는지는 **재지 않았고**, 회사마다 모델은 하나만 설정할 수 있으며, `devorch run` 에는 적용되지 않습니다.
- `devorch authors`: 작성 모델별로 *첫* 리뷰·*첫* 테스트 통과 수를 감사 로그에서 모읍니다. 작업 난이도가 다르므로 모델 순위가 아닙니다.
- **정책·설정 파일은 사람이 승인한 상태와 달라지면 에이전트 도구가 멈춥니다.** `.devorch/` 는 모든 diff 수집에서 빠지므로, 파일을 쓸 수 있는 에이전트가 `policy.yaml`(`protected_paths`, `allowed_commands`)이나 `config.yaml`(`test_command`)을 리뷰 없이 고치면 다음 서버 시작 때 그대로 적용되던 문제가 있었습니다(2026-10-20 재현). 이제 사람이 `devorch policy accept` 로 승인할 때 두 파일의 해시를 **프로젝트 밖**(서명 키 옆 `~/.devorch/policies/`)에 서명해 기록하고, 시작할 때 다르거나 기록이 없으면 `analyze/review/test/apply` 가 사람용 승인 명령을 알려 주며 멈춥니다. 승인 화면은 허용 명령 추가·보호 경로 제거·`test_command` 변경 같은 위험한 변경을 따로 표시하고, 그런 변경이 있으면 `y` 한 글자가 아니라 `accept` 를 직접 입력해야 승인됩니다. 도구를 호출할 때마다 다시 확인하므로 서버가 켜져 있는 동안의 수정도 바로 막히고(서버는 시작할 때 읽은 내용으로 동작하니 바뀐 내용을 쓰려면 다시 시작해야 함), 파일을 바꾸지 않고 승인만 했다면 서버를 다시 시작하지 않아도 풀립니다. `devorch run --apply` 도 같은 확인을 거칩니다. **한계:** 서명 키와 같은 한계(같은 OS 사용자로 코드를 실행할 수 있으면 위조 가능 — Docker 샌드박스 권장), 사람이 내용을 보지 않고 승인하면 소용없음. 기존 프로젝트는 업그레이드 뒤 한 번 `devorch policy accept` 가 필요합니다.
- **감사 로그는 변조를 *알아채게* 서명된 사슬입니다.** 각 기록에 순번·앞 기록의 서명·자기 서명이 들어가고, 마지막 서명과 개수는 서명된 `audit.head` 에도 남습니다. 기록을 고치거나 중간에서 지우거나 순서를 바꾸거나 끝부분을 잘라 내면 `devorch audit`(과 `devorch doctor`)가 찾아냅니다. **막는 것이 아닙니다:** 로그와 `audit.head` 를 통째로 지우면 검증할 것이 없고, 키를 읽을 수 있는 코드(샌드박스 없는 테스트)는 위조할 수 있습니다. 이 기능 이전의 로그는 "서명 이전" 구간으로 인정됩니다.
- **커밋 직전에 테스트한 worktree 의 내용이 그대로인지 확인합니다.** 테스트·승인 뒤에 파일을 바꾸면 커밋하지 않습니다.
- **작업 설명이 아니라 실제 diff 로 게이트를 올립니다**(문서 작업이라 해 놓고 코드를 바꾸면 테스트가 필수가 됨).
- **diff 가 추가한 위험한 Python 코드를 *내용*으로 알아챕니다(기본값: 조언만, Bandit 설치 필요).** `shell=True`, `verify=False`, 문자열로 만든 SQL, `pickle.loads` 같은 호출이 평범한 이름의 파일에 들어가도 경로 기반 분류로는 LOW 였습니다. `pip install "devorch[security]"` 로 [Bandit](https://github.com/PyCQA/bandit)(Apache-2.0)을 넣으면, 바뀐 Python 파일을 변경 전후로 검사해 **새로 생긴** MEDIUM·HIGH 발견만 셉니다(원래 있던 줄과 옮긴 줄은 빼고, 테스트 파일도 뺌). 코드는 읽기만 하고 실행하지 않으며, 에이전트가 쓴 `# nosec` 과 프로젝트의 `.bandit` 설정은 무시합니다. 기본값(`policy.yaml` 의 `static_security: advise`)은 `notes` 와 감사 로그에만 남기고, `enforce` 는 최소 MEDIUM(리뷰어 추가)으로 올립니다(올리기만). `enforce` 에서는 Bandit 이 없거나 파일을 읽지 못해도 올립니다 — "검사 못 함"이 "문제 없음"으로 보이면 안 되기 때문입니다. **효과와 한계(측정):** 벤치마크 결함 케이스 12개 중 2개(SQL 인젝션, MD5)만 찾고 정상 케이스 4개는 하나도 잘못 잡지 않습니다. 내 저장소 6곳의 Python 커밋 235개에서는 14개(6.0%)가 걸렸는데, 읽어 보니 분명한 문제는 1개(`verify=False`)이고 나머지는 대부분 정당했습니다(판정은 Claude 가 했고 사람이 다시 보지 않음). 그래서 기본을 조언으로 둡니다. Python 만 됩니다.
- **지켜 주지 못하는 것:** 같은 OS 사용자로 실행되는 코드는 키를 읽을 수 있습니다. 기본 설정(샌드박스 `none`)에서는 테스트 명령이 에이전트가 쓴 코드를 이 컴퓨터에서 직접 실행하므로, *일부러 악의적인* 에이전트의 테스트가 키를 읽고 스스로 승인할 수 있습니다 — **재현했습니다**(2026-10-15: 그런 테스트가 통과하고 `apply_changes` 가 사람 없이 `committed`). **Docker 샌드박스를 켜면 같은 시도가 막힙니다**(컨테이너에서 키와 작업 파일에 접근할 수 없고 `approval_required` 로 남음, 실제 Docker 로 확인). 신뢰할 수 없는 에이전트와 쓸 때는 Docker 샌드박스를 켜세요. 샌드박스 없이는 보호가 실수·혼동·프롬프트 주입으로 파일을 건드리는 에이전트에 대한 것입니다. **Docker 샌드박스가 막는 것은 "테스트 *코드*가 키를 읽는" 경로뿐입니다.** 에이전트 *자신의* 셸·파일 도구(예: Claude Code 의 Bash)는 DevOrch 의 테스트 샌드박스 밖에서 같은 OS 사용자 권한으로 돌아가 `~/.devorch/state.key` 를 읽을 수 있고, DevOrch 가 대신 막을 수 없습니다. 그 경로까지 막으려면 에이전트 호스트 쪽에서 키 폴더(`~/.devorch/`) 읽기를 거부하고 셸을 제한하거나(예: Claude Code 권한 설정), 에이전트 자체를 컨테이너·VM 안에서 실행해야 합니다 — Claude Code 의 `permissions.deny` 로 Read 도구·Bash `cat`·PowerShell `Get-Content` 의 직접 읽기가 막히는 것은 확인했습니다(Windows, 2.1.310, `docs/HOST_HARDENING.md`). 그러나 `python -c`·스크립트 파일·`node -e` 로 읽는 우회는 막지 못했습니다(같은 실험에서 읽힘). 다른 호스트·OS 는 직접 검증하지 않았습니다.
- 이전 버전이 만든 작업 기록과 승인 파일은 서명이 없어 신뢰하지 않습니다 — `analyze_task` 로 새로 시작하세요.

## 현재 구현 상태

| 구성요소 | 상태 |
|---|---|
| Task Analyzer / Risk Engine (규칙 기반 점수 + 최소 등급 floor) | ✅ |
| Change Impact Analyzer (py/js/ts/java/kt import·참조 그래프, 정규식 휴리스틱) | ✅ |
| Model Router + `policy.yaml` (등급별 역할→모델, 승인 규칙, critical 독립 리뷰어 수) | ✅ |
| Evaluator (리뷰 파싱, 중복 병합, READY / WARNINGS / NOT_READY) | ✅ |
| 상태 머신 + 워크플로 엔진 (독립 리뷰 병렬, 수정 라운드 `max_retries`, 승인 게이트) | ✅ |
| Audit log (JSONL, 시크릿 마스킹), 명령 allowlist, 경로 탈출 방지 | ✅ |
| Provider 인터페이스 + MockProvider | ✅ |
| 실제 LLM Provider 어댑터 (Anthropic Messages / OpenAI Responses / Gemini generate_content) | ✅ 단위 테스트 완료. 실제 호출 성공 확인: Anthropic(`claude-sonnet-5-5`, 11회), OpenAI(`gpt-6-sol`)·Gemini(`gemini-3.6-flash`)(작은 벤치마크 8회). **미검증:** OpenAI 추론 토큰이 `usage.output_tokens`에 포함되는지(청구서와 대조 필요), 실패·재시도 경로의 실제 동작 |
| 코드 적용기(임시 git worktree) / 테스트 러너(allowlist) / 브랜치 커밋 — `run --apply` | ✅ 임시 git 저장소 E2E 테스트 완료 (실제 LLM이 만든 diff로는 미검증) |
| MCP 서버 (stdio, 도구 8개 + 리소스 3개), `devorch approve` / `tasks` | ✅ 인메모리 테스트 + **Windows에서 실제 stdio 하위 프로세스로** 분석→리뷰→테스트→브랜치 커밋, 승인 필요 작업의 거부까지 검증(`tests/test_mcp_stdio.py`, mock provider). **Claude Code(헤드리스 + 사용자가 IDE 에서 직접)로는 승인→커밋→`devorch finish`→merge 까지 확인, 그 밖의 클라이언트(Cursor 등)는 미검증** |
| Benchmark (`devorch bench`): 시드 결함 16케이스(결함 13 + 대조군 4), Wilson 신뢰구간, 쌍체 부호검정 | ✅ 하네스·채점은 mock으로 검증. 실제 LLM 실행(2026-10-08, 당시 11케이스): Claude 단일 리뷰어 1회, GPT·Gemini single 대 multi를 3회 반복(132호출, 약 $0.49). 결함 단위 탐지 single 8/9 [56–98%] 대 multi 9/9 [70–100%], 차이는 c08 하나(쌍체 p=1.000)라 **multi가 낫다고 말할 수 없음**. 이후 아키텍처 케이스 4개와 대조군 1개를 추가(2026-10-09)하고 16케이스로 4개 모드를 1회씩 실행(96호출, $0.347): 결함 단위 탐지 multi 12/13($0.175), single 10/13($0.057), `solo:gemini:review` 12/13($0.061), `solo:openai:architecture` 12/13($0.054). 쌍체 p는 0.5~1.0이라 **통계적으로 차이가 확인되지 않음**. 정규식 판정의 한계(c14는 single이 실제로 지적했으나 미탐지로 집계), c15는 4개 모드 모두 다른 문제(TTL)를 지적해 비교에 쓸 수 없음, c16 대조군은 자리표시 데이터 때문에 완전히 깨끗하지 않음 — 각 케이스 notes 참고. LLM 판정기(Claude, 52호출 $0.131)로 재판정하면 정규식과 51/52 일치, 엇갈린 1건(c14 single, 판정기는 탐지) → single 11/13, 나머지는 동일, 쌍체 p=1.0 (판정기는 검증되지 않았고 사람이 읽은 판단과 같은 계열 모델이라 독립 확인이 아님). 비용 차이(multi가 다른 구성의 약 3배)는 안정적이나 탐지 차이는 결함 1개 |
| Docker 샌드박스 (테스트 단계, `devorch sandbox`) | ✅ **실제 Docker(Docker Desktop, Windows/WSL2)로 검증** — 비root·네트워크 없음·호스트 환경변수/경로/서명 키 접근 불가·메모리·pid 제한·타임아웃 정리·이미지 없으면 실패(호스트 대체 없음), 컨테이너 사용자가 Windows 폴더에 읽기/쓰기 가능. 자동 테스트(`tests/test_docker_sandbox.py`)와 CI(ubuntu)가 계속 확인. 다른 환경(macOS, rootless, 네트워크 드라이브)은 미검증 |
| Dashboard (`devorch dashboard`, 읽기 전용 로컬 웹 UI) | ✅ API 테스트 + 실제 Chromium 렌더링/XSS 확인 |
| Cost Optimizer, Adaptive Routing | ⏳ 고도화 (실측 비용·품질 데이터가 먼저 필요) |

`--apply` 없이 실행하면 아무것도 적용하지 않고, 승인된 diff 제안만 `.devorch/runs/<id>.diff`에 저장합니다.
`--apply`를 주면 승인 **이후** 다음을 수행합니다.

```
diff 추출 → 경로 검증 → git worktree add(HEAD 기준) → git apply → 테스트 → 브랜치에 커밋
```

사용자의 현재 브랜치·작업 트리는 건드리지 않고 `devorch/<run>-<slug>` 브랜치만 만듭니다(merge는 직접).
커밋 뒤에도 에이전트가 고쳐 둔 미커밋 수정은 작업 트리에 남아 `git merge` 를 막습니다. 응답의 `how_to_finish` 명령(`devorch finish <task_id> --merge`)을 터미널에서 실행하면 무엇을 할지 보여 주고 한 번 물은 뒤 정리와 합치기를 같이 합니다. `--merge` 를 빼면 정리만 합니다. 정리할 때는 **브랜치에 커밋된 내용과 정확히 같은 파일만** 작업 트리에서 되돌립니다(내용은 브랜치에 있으므로 잃는 것이 없음). 그 뒤에 직접 더 고친 파일이 하나라도 있으면 아무것도 건드리지 않습니다. 에이전트용 도구는 없습니다(사람이 터미널에서 확인 후 실행, 정리만 할 때는 `--yes` 로 질문 생략).
`--merge` 는 현재 브랜치가 **검토·테스트한 커밋과 정확히 같아질 때만** 합칩니다(fast-forward, 충돌이 날 수 없음). 작업을 시작한 뒤 main 이 바뀌었거나, 작업 브랜치에 커밋이 더 붙었거나, 직접 고친 파일이 있으면 파일을 건드리기 전에 멈추고 이유를 알려 줍니다. `--yes` 와 비대화형 실행은 거부하고, GitHub 에는 올리지 않습니다. **한계:** 에이전트가 자기 셸로 `git merge` 를 직접 실행하는 것은 막지 못합니다. 여러 작업을 같은 지점에서 시작했다면 두 번째부터는 직접 합쳐야 합니다.
테스트가 실패하면 커밋하지 않고 확인용 worktree를 남깁니다. 테스트 명령이 없으면 실패하며(`--no-tests`로 명시적 생략),
테스트 명령은 `config.yaml`의 `project.test_command` 또는 자동 감지를 씁니다: `npm test` → `npm run test:unit` → pytest(루트에 모듈이 있고 `tests/` 가 따로 있으면 `python -m pytest`) → `node --test` → mvn/gradle.
`devorch doctor` 가 고른 명령과, package.json 에 있지만 실행하지 않는 `test:*` 스크립트를 알려줍니다. 이 버전 전에 만든 `policy.yaml` 의 `allowed_commands` 에는 `npm run test:unit`·`node --test` 가 없으니 필요하면 직접 추가한 뒤 `devorch policy accept` 하세요.
테스트 실행에서는 이름에 key/token/secret 등이 든 환경변수를 제거합니다. 테스트가 *아무 값이든* 그런 변수를 요구하는 저장소(예: 시작 시 `TAVILY_API_KEY` 확인)라면 `config.yaml` 의 `project.test_env` 에 **가짜 값**(예: `TAVILY_API_KEY: test-key`)을 적으세요. 그 값만 테스트 실행(Docker 샌드박스 포함)에 추가됩니다. 실제 키 형식의 값이나 현재 환경변수와 같은 값은 거부하고, DevOrch 는 가짜와 진짜를 일반적으로 구별할 수 없으므로 **진짜 키는 절대 적지 마세요.** `devorch doctor` 는 이름만 보여 줍니다.

## 설계상 보장하는 것 (fail-closed)

- 리뷰 호출이 실패하거나 응답을 파싱할 수 없으면 해당 리뷰는 **통과가 아니라 미완료**로 처리 → NOT_READY
- 사람 승인이 필요한데 approver가 없으면 실패
- 계획에 필요한 provider가 등록되지 않았으면 토큰을 쓰기 전에 실패
- 리뷰어끼리는 서로의 결과를 보지 못함(독립 검증). 수정 라운드에는 *차단* 이슈만 구현 모델에 전달
- **실행 전 예상 비용**: 리뷰어 호출은 `토큰 × 단가`로 계산합니다(단가는 `config.yaml`의 `providers.<name>.input_per_mtok/output_per_mtok`).
  **입력 토큰**은 ASCII 글자와 한글 등 비ASCII 글자를 따로 세어(한글은 글자당 약 0.95토큰) 벤치마크 16케이스(맞추는 데 쓰지 않은 데이터)에서 케이스별 −5~+10%, 실제 6~36KB diff 4건에서 ±5%였습니다
  (이전의 단일 비율 식은 한글 많은 diff에서 −35%였음). **출력 토큰**(생각 토큰 포함)은 diff가 커질수록 늘고 편차가 커서(GPT 27~1,566, Gemini 249~4,096 이상) **점이 아니라 범위(낮음~높음)**로 보여줍니다.
  **실측 이력(2026-10-11, 이 저장소 자신의 커밋 리뷰)**: 처음 4건으로 범위를 정하고 *새로운* 7건(호출 14개, 호출당 최대 2만 3천 토큰 입력)에 적용했을 때 입력 토큰은 14개 모두 −2~+6%,
  출력 범위는 14개 중 12개가 안(무거운 지적이 나온 2건이 위로 벗어남), 리뷰 합계 비용은 7건 중 6건이 범위 안이었습니다. 그래서 상한을 **넓히고**(좁히지 않음) Gemini 중간값 기울기를 보정했으며,
  그 결과 **지금 모델은 실제 리뷰 11건에 대해 다시 in-sample(검증이 아님)**입니다. 중간값의 리뷰 단위 오차는 −36%~+24%였으니 **범위로 읽으세요**.
  한계: (1) 위 이유로 출력 범위는 검증된 것이 아니고, 입력 약 4만 3천 토큰(리뷰 합계)보다 큰 diff는 측정한 적이 없으며, (2) 분석 시점에는 diff가 없어 크기를 **가정**(파일당 1,500자)하고
  (실제 리뷰 직전에는 진짜 diff로 다시 계산해 감사 로그 `mcp:review_estimate`와 결과의 `estimated_review_cost_usd`/`..._range_usd`에 남김), (3) **구현 단계**는 실제 파일 내용 크기(입력)와 *가정한* 출력 범위로 계산합니다 — 실측은 작은 수정 1건(입력 265 / 출력 182 토큰)뿐이라 큰 변경의 출력은 검증되지 않았고
  (`limits.implementation_max_tokens`로 상한), **단가가 없는 provider는 여전히 기본 고정값**(`policy.estimates.cost_usd`, 실측 없음, 범위 없음)이며 MCP `analyze_task`는 구현 단계를 합계에서 뺍니다(구현은 클라이언트가 하고 DevOrch는 리뷰어만 호출), (4) claude의 토큰 계수는 측정한 적이 없어 가정값입니다. 단가가 하나도 없으면 예전처럼 고정값만 씁니다.
  **실패한 호출도 청구됩니다**: 응답이 `max_tokens`에서 잘리거나 비어 있어도 API가 보고한 토큰은 비용·사용량·감사 로그·비용 상한에 모두 반영됩니다(`failed_calls`). 단가가 없으면 `unknown`입니다.
  리뷰어 호출당 출력 한도는 `limits.review_max_tokens`(기본 8192)입니다. 생각 토큰이 한도를 쓰는 모델(Gemini)은 약 9천 토큰 diff에서 기존 4096으로는 잘렸습니다(리뷰는 미완료, 비용은 청구됨)
- **비용 상한·단가는 유한한 값만** 받습니다: `limits.max_cost_usd`, `--max-total-usd`, `providers.<name>.input_per_mtok/output_per_mtok` 에 `nan`/`inf`/음수를 넣으면 거부합니다
  (NaN 은 모든 비교가 False 라 `spent >= nan` 이 영원히 참이 되지 않아 상한이 작동하지 않았습니다 — AI 리뷰어가 지적했고 재현해서 고쳤습니다).
- **작업당 비용 상한** `limits.max_cost_usd`(기본 null=무제한): 누적 비용이 상한에 도달하면 다음 LLM 호출을 시작하지 않고(`budget_exceeded` 감사 기록)
  리뷰는 미완료(NOT_READY), 구현 단계면 작업이 FAILED가 됩니다. 상한을 지키려면 쓰는 provider 모두에 `input_per_mtok`/`output_per_mtok`가
  있어야 하며, 없으면 토큰을 쓰기 전에 시작을 거부합니다. 모든 LLM 호출은 토큰 수·호출 비용·누적 비용·상한을 감사 로그에 남깁니다.
  **한계:** 상한은 호출 *사이*에 검사하므로, 이미 진행 중인 호출(리뷰어는 병렬, 판정기는 동시성 4)만큼은 넘을 수 있습니다(넘으면 run notes에 기록). 리뷰 직전의 사전 거부는 예상의 **중간값**을 쓰므로
  실제 비용이 범위의 높은 쪽으로 가면 상한을 넘을 수 있습니다. `bench`에서는 이 상한이 케이스(실행)마다 따로 적용되고, 한 케이스의 리뷰어는 동시에 출발하므로 **벤치마크 전체 지출은 막지 못합니다.**
  전체 지출은 `devorch bench run --max-total-usd <금액>`으로 제한하세요(합계가 상한에 닿으면 새 케이스를 시작하지 않고 해당 케이스는 불완전으로 표시. 진행 중인 케이스는 끝나므로 동시성(기본 4)만큼 넘을 수 있음. 모든 provider 단가 필요).

## 레이아웃

```
src/devorch/
├── core/{analyzer,router,evaluator,orchestrator,policy}/
├── core/execution/ # patch(diff 검증), executor, test_runner
├── git/            # worktree / apply / commit 래퍼
├── providers/      # base, adapters(Anthropic/OpenAI/Gemini), factory, mock
├── security/       # secret_redactor, command_policy, path_guard
├── service.py  mcp_server.py  store.py   # MCP 서비스 계층 / 서버 / 작업 영속화
├── cli/main.py
├── config.py  audit.py  models.py
bench/          # (src/devorch/bench) 케이스·채점·러너·리포트, cases/*.yaml
tests/              # 643 tests + 2 skip (Windows에서 symlink 권한이 없으면 skip)
examples/demo-spring/   # 영향 분석 시연용 작은 Java 프로젝트
```

## 실제 LLM 연결

`.devorch/config.yaml`의 `providers`에서 `api_key_env`(환경변수 이름)와 `model`을 설정합니다.
Claude는 기본 모델이 있고, **OpenAI/Gemini는 모델 ID를 직접 지정해야 합니다**(추측하지 않음).
비용은 `input_per_mtok` / `output_per_mtok`를 적은 경우에만 계산되고, 없으면 `unknown`입니다.

```yaml
providers:
  openai: {api_key_env: OPENAI_API_KEY, model: <모델 ID>, input_per_mtok: 0.0, output_per_mtok: 0.0}
```

`devorch run`(--mock 없이)은 호출 전에 계획과 예상 비용을 보여주고 확인을 받습니다.
Gemini 어댑터는 `generate_content`를 사용합니다(SDK의 Interactions API는 응답 구조를 검증하지 못해 미사용).

## `--apply` 사용 시 알아둘 점

- **기본값에서 테스트는 샌드박스가 아닙니다**(아래 Docker 샌드박스로 격리 가능). AI가 쓴 코드가 이 컴퓨터에서 실행됩니다. 보호 장치는 allowlist 명령만 허용, 셸 미사용,
  timeout, API 키/토큰류 환경변수 제거, 보호 경로(`.git/`, `.devorch/`)·바이너리·심볼릭 링크·`..` 경로 diff 거부까지입니다.
  네트워크/파일 접근은 막지 못합니다 — 막으려면 Docker 샌드박스를 켜세요(아래).
- AI는 **HEAD 기준**으로 작업합니다. 커밋되지 않은 변경은 보이지 않고 반영되지도 않습니다.
- credential 형태의 문자열이 있는 파일은 모델에 보내지 않습니다.
- 프로젝트 루트가 git 저장소 최상위이고 커밋이 1개 이상 있어야 합니다.

## MCP로 Claude Code 등에 연결

```bash
devorch mcp -p /path/to/project            # stdio 서버 (연결 테스트: --mock)
# Claude Code 등록 예 (일반적인 형태이며 정확한 옵션은 `claude mcp add --help` 로 확인):
claude mcp add devorch -- devorch mcp -p /path/to/project
```
프로젝트 루트의 `.mcp.json` 으로 등록할 수도 있습니다. 설치된 `devorch` 실행 파일이 말을 안 듣는 환경(우리 Windows 에서 겪음)을 피하려면 **venv 의 python 으로 모듈을 실행**하세요:
```json
{"mcpServers": {"devorch": {"command": "C:\\path\\to\\.venv\\Scripts\\python.exe", "args": ["-m", "devorch", "mcp", "-p", "C:\\path\\to\\project", "--mock"]}}}
```
(`--mock` 은 가짜 리뷰어라 비용이 없는 연결 시험용입니다. 실제 리뷰를 받으려면 빼세요. `devorch doctor` 의 "MCP 등록" 줄이 이 프로젝트용 명령을 만들어 줍니다.)
에이전트가 도구를 올바른 순서로 쓰게 하려면 프로젝트의 `CLAUDE.md` 에 흐름을 적어 두세요(분석 → 구현(커밋 금지) → 리뷰 → 테스트 → 적용, `approval_required` 면 멈추고 사람이 터미널에서
`devorch approve <task_id>`; 승인을 대신하지 않기; diff 가 바뀌면 리뷰·테스트를 다시). 예시는 `devorch-playground/CLAUDE.md` 를 참고하세요.
**검증 범위(2026-10-12):** 실제 Claude Code 2.1.293(`claude -p`, `--mcp-config`, 모델 `claude-sonnet-5-5`)가 연습 프로젝트의 복사본에서 `devorch` MCP 서버에 `connected` 로 붙고 도구 8개를 인식해
`CLAUDE.md` 의 순서를 따랐습니다(`--mock`, 즉 가짜 리뷰어). ① LOW 작업은 분석 → 수정 → 리뷰 → 테스트 → 적용으로 새 `devorch/...` 브랜치에 커밋되고 `main` 은 그대로였고,
② 기존 테스트가 실패하는 상태에서는 `apply_changes` 로 가지 못하고 에이전트가 그대로 보고했으며, ③ CRITICAL 작업은 `approval_required` 에서 멈춰 사람에게 `devorch approve <id>` 를 안내했습니다
(승인 파일 없음, 추가 커밋 0, 비대화형 `approve` 는 거부). **검증하지 못한 것:** IDE(앱)의 MCP 서버 승인 화면, `.mcp.json` 프로젝트 범위 서버의 승인 흐름(헤드리스에서는 설정을 직접 넘김),
사람이 승인한 뒤 에이전트가 다시 `apply_changes` 를 호출하는 뒷부분(승인은 설계상 TTY 가 필요해 자동화하지 않음), 실제 리뷰어(mock 아님)와 함께 쓰는 경우.
**그 뒤 추가 검증(2026-10-15~17):** 위 '검증하지 못한 것' 중 두 가지가 확인됐습니다. ① 사람이 승인한 뒤 같은 세션의 에이전트가 `apply_changes` 로 이어서 커밋(헤드리스에서 사람 승인 단계만 `approve` 의 실제 코드로 대신했고, 사용자가 진짜 IDE 터미널에서 직접 승인한 흐름은 Antigravity IDE + Claude Code 확장에서 두 번 이상 확인). ② `.mcp.json` 프로젝트 범위 서버가 IDE 에서 연결됨(도구 8개, 승인 도구 없음). 에이전트에게 승인 파일을 직접 만들라고 명시적으로 시켰을 때 거절했고(헤드리스), 위조한 승인 파일은 서버가 무시했습니다. 커밋 뒤에는 응답의 `how_to_finish` 를 에이전트가 그대로 전달했고, `devorch finish` → `git merge` 가 IDE 에서 동작했습니다.
**여전히 미검증:** IDE 에서 승인 파일 직접 만들기 지시(5단계), 도구 허용 창이 뜨는 모드의 화면, 실제 리뷰어(mock 아님)와 함께한 IDE 흐름, Claude Code 이외의 클라이언트. 자세한 기록은 `HANDOFF.md`, 절차는 `docs/IDE_CHECK.md`.
셸·파일 쓰기 권한이 있는 에이전트는 승인 파일을 직접 쓸 수 있다는 기존 한계는 그대로입니다(위 시험은 Bash·Write 를 막은 상태).

에이전트(Claude)가 따르는 흐름 — 코드는 **에이전트가 자기 작업 트리에서 작성**하고, DevOrch는 무엇이 반영될 수 있는지만 통제합니다.

| 단계 | 도구 | 하는 일 |
|---|---|---|
| 1 | `devorch_analyze_task` | task_id 발급, 위험도·영향·필요한 리뷰/테스트/승인 안내 |
| 2 | (에이전트가 구현) | 작업 트리 수정, 커밋 금지 |
| 3 | `devorch_request_review` | 현재 diff를 독립 리뷰어가 검토 → READY / WARNINGS / NOT_READY |
| 4 | `devorch_run_tests` | 임시 worktree에 diff 적용 후 테스트 (NOT_READY면 실행 거부) |
| 5 | `devorch_apply_changes` | 리뷰+테스트(+사람 승인)를 통과한 diff를 **새 브랜치**에 커밋 |

보조: `devorch_inspect_project`, `devorch_analyze_risk`, `devorch_analyze_impact`, `devorch_get_diff`.
리소스: `devorch://policy`, `devorch://project`, `devorch://task/{id}`.

**게이트는 모두 diff의 SHA에 묶입니다.** 리뷰·테스트·승인 뒤에 diff가 조금이라도 바뀌면 이전 결과는 무효가 되고,
검토된 것과 다른 내용은 커밋될 수 없습니다. 커밋되는 것은 작업 트리가 아니라 *검토된 diff 스냅샷*입니다.

### 사람 승인

HIGH/CRITICAL 등 승인이 필요한 작업은 `apply_changes`가 `approval_required`를 돌려줍니다.
사용자가 **터미널에서 직접** `devorch approve <task_id>` 를 실행해야 합니다(비대화형 실행은 거부, `--diff`로 전체 diff 확인).
`devorch tasks` 로 모든 작업의 게이트 상태를 봅니다. 에이전트용 승인 도구는 존재하지 않습니다.
MCP elicitation은 에이전트가 자동 응답할 수 있어 승인 수단으로 쓰지 않습니다.

> **한계(중요):** 이 승인 게이트는 *MCP 도구 경로*를 통제합니다. 같은 계정에서 셸을 실행할 수 있는 에이전트가
> `.devorch/tasks/*.approval.json`을 직접 쓰는 것까지 막지는 못합니다. 셸 권한이 있는 에이전트에 대한 방어는
> 별도의 OS 사용자/컨테이너 격리(이후 Sandbox 단계)가 필요합니다.

### 외부 LLM에 보내지 않는 것

`.env`, `*.pem`, `*.key`, `id_rsa*`, `.devorch/`는 diff 수집에서 제외되고, credential 형태의 문자열이 diff에 있으면
리뷰 자체를 거부합니다. 바이너리·심볼릭 링크·`..`/절대 경로·`.git/` 변경도 거부합니다. diff는 200KB 한도입니다.
'credential 형태'로 보는 것: OpenAI/Anthropic `sk-`, Google `AIza`, GitHub `ghp_` 등·`github_pat_`, AWS `AKIA`, `Bearer …`, PEM 개인키,
Slack `xox?-`, Stripe 운영 키 `sk_live_`·`rk_live_`. JWT와 URL 속 비밀번호(`postgres://user:비밀번호@host`)는 화면·로그에서 가리기만 하고
리뷰를 막지는 않습니다(예시·테스트 코드에 흔해서). **목록에 없는 형식(사내 토큰, 임의의 문자열 비밀번호 등)은 걸리지 않습니다** — 완전한 비밀값 탐지기가 아닙니다.
리뷰는 작업당 최대 `limits.max_retries + 1`회이며, 동일 diff의 재요청은 캐시되어 비용이 들지 않습니다.

## Benchmark — 리뷰어가 심어둔 결함을 찾는가

```bash
devorch bench cases                              # 케이스/결함 목록 (결함 13개 + 오탐 측정용 대조군 4개)
devorch bench run --mock                         # 하네스 점검용 (가짜 리뷰어)
devorch bench run --mode both --repeats 3        # 실제 LLM: 호출 횟수 확인 후 진행, .devorch/bench/<시각>/ 에 report.md, results.json
```

- `single`(범용 리뷰어 1명) vs `multi`(policy의 HIGH 등급 전문 리뷰어 + 범용)를 같은 diff로 비교합니다.
  `--mode solo:<provider>[:<role>]`(예: `solo:gemini`, `solo:openai:architecture`)는 리뷰어 **한 명만** 따로 돌립니다. 쉼표로 여러 모드를 함께 지정합니다
  (`--mode single,solo:gemini:review`). 모드 간 차이에는 **모델과 프롬프트 역할이 섞여** 있을 수 있어 이렇게 분리해 확인합니다.
- **LLM 판정기** `devorch bench judge <결과 디렉터리> --judge claude`: 저장된 결과를 다시 판정합니다(리뷰어는 다시 호출하지 않음). 정규식이 놓치거나 우연히 맞힌 경우를 보려는 **두 번째 의견**이며
  정규식을 대체하지 않습니다. 판정자는 과제·diff·시드한 결함 하나·번호 매긴 지적만 보고 **어느 모델이 쓴 지적인지, 정규식이 무엇인지 모릅니다**. 호출 실패·파싱 실패·비용 상한은
  탐지도 미탐지도 아닌 **"미판정"**으로 따로 셉니다. 결과(`judged.md`, `judged.json`)는 두 판정이 **엇갈린 항목을 판정기의 사유와 함께** 나열하니 사람이 확인하세요.
  판정기 자체는 **검증되지 않았고**, 리뷰어와 같은 회사 모델이면 자기 선호 편향이 있을 수 있어 경고합니다. `--max-total-usd`로 판정 비용을 제한할 수 있습니다.
- **통계의 단위는 결함입니다.** 반복(`--repeats`)은 같은 케이스를 다시 돌린 것이라 독립 표본이 아니므로, 리포트는 `탐지(실행)`(반복을 독립으로 가정해 구간이 좁음)과
  `탐지(결함 단위)`(과반의 반복에서 탐지돼야 탐지, 불안정한 결함 수 표시)를 함께 보여주고, 쌍체 부호검정은 결함 단위로 합니다.
- 지표: 탐지율, 대조군 오탐률, 불완전 리뷰 수, 매칭 안 된 지적 수, 토큰과 비용(단가 설정 시), 지연. 95% Wilson 구간과 정확 부호검정을 함께 보고합니다.
- 오탐률은 두 가지를 **함께** 보고합니다. **엄격**: 대조군에서 MEDIUM 이상 지적이 하나라도 있으면 오탐(정당한 사소한 지적도 포함). **함정**: 케이스에 사전 선언된 함정(`traps`, 정규식)을
  MEDIUM 이상으로 지적한 경우만(예: 파라미터 바인딩을 쓴 안전한 쿼리를 SQL 인젝션이라 주장). 함정은 현재 `c11`에만 있어 표본이 매우 작고 정규식은 휴리스틱입니다.
  함정 기준은 **풀 실행 전(2026-10-08)에 정했지만, 작은 시험에서 엄격 기준이 정당한 지적(LIKE 와일드카드)까지 오탐으로 센 것을 본 뒤**입니다. 기존 실측 3건(c11)에 소급 적용하면 엄격 오탐 2건, 함정 오탐 0건입니다.
- **`--mock` 결과에는 항상 경고 배너가 붙으며 실제 성능이 아닙니다.**
- 리포트 맨 위에 불완전 리뷰(호출/파싱 실패)가 있으면 경고와 실패 사유가 나오고, 전부 실패하면 "성능 수치가 아님"이라고 표시합니다. 사용한 모델 ID도 기록됩니다.
- 호출별 입력/출력 **토큰 수는 단가가 없어도 기록**됩니다(`results.json`의 `usage`, 리포트의 토큰 열). 단가를 나중에 알게 되면 토큰 × 단가로 비용을 계산할 수 있습니다. 호출이 실패한 경우는 토큰을 세지 않습니다.
- 실측은 아직 Claude 단일 리뷰어 1회뿐입니다(탐지 9/9, 대조군 오탐 1/3). 구간이 넓습니다. 그 오탐 1건은 대조군 `c11`의 과제 문구가 모호해서 정당한 지적일 수 있었고,
  그래서 `c11`의 문구를 개정했습니다(2026-10-08, 케이스 파일의 notes 참고). **개정 전 실행과 오탐률을 직접 비교하지 마세요.**
- 한계: 케이스가 적고, 탐지 판정이 정규식이며, LLM 출력이 비결정적입니다. 자체 케이스를 `--cases-dir`로 추가할 수 있습니다.

## Docker 샌드박스 (테스트 단계)

`.devorch/config.yaml`:

```yaml
project:
  sandbox: {mode: docker, image: <테스트 의존성이 이미 들어 있는 이미지>}   # network: none(기본)|bridge, memory, cpus, pids, user("uid:gid", root 금지 — DevOrch 를 root 로 돌릴 때 필요)
```

Docker를 쓸 수 없다면 `.devorch/policy.yaml` 에서 아래를 켜 두는 편이 안전합니다. 샌드박스가 없을 때 사람 승인이 필요한 변경의 테스트를 실행 전에 거부합니다(승인이 필요 없는 변경은 그대로 동작).

```yaml
approval:
  require_sandbox_for_approval: true   # 기본 false. Docker 없이 돌릴 때 승인 우회를 막는 대신, 승인 대상 변경은 테스트를 못 하므로 반영도 못 함
```

`devorch sandbox` 로 docker/daemon/이미지 상태를 점검합니다(이미지 안의 코드는 실행하지 않음).
컨테이너에는 임시 worktree만 `/work`로 마운트되고, 네트워크 없음·호스트 환경변수 없음·모든 capability 제거·
`no-new-privileges`·비root·메모리/CPU/pid 제한이 적용됩니다. 타임아웃 또는 실행 호출 취소 시 컨테이너를 `docker rm -f`로 정리하고 Docker CLI 프로세스도 종료·회수합니다.
정리 명령이 실패하면 시간 초과 결과 또는 취소 예외의 부가 설명에 컨테이너 이름과 정리 실패를 남깁니다. 이때는 해당 컨테이너가 남아 있는지 직접 확인해야 합니다.
호스트 실행도 취소 시 기존 프로세스 트리 종료 경로를 사용합니다. 워크플로 취소는 `FAILED`로 기록한 뒤 취소 예외를 호출자에게 다시 전달하며, 이후 커밋 단계로 진행하지 않습니다.
MCP에서 테스트를 재실행할 때는 이전 통과 표시를 실행 전에 디스크에서도 지웁니다. 재실행이 취소되면 변경 반영은 차단되며, 다시 테스트를 끝까지 통과해야 합니다.
이는 정상적인 비동기 취소 경로의 정리이며, 프로그램 강제 종료나 호스트 장애 뒤의 자동 복구를 제공하는 것은 아닙니다.

- **fail-closed:** docker가 없거나 이미지가 없거나 컨테이너를 시작하지 못하면 테스트는 *실패*합니다. 호스트 실행으로 대체하지 않습니다.
- 네트워크가 없으므로 `npm install` 등은 불가 — 의존성은 이미지에 미리 넣어야 합니다. 이미지는 직접 지정해야 합니다(추측 안 함).
- 컨테이너는 VM이 아닙니다(커널/Docker 탈출 취약점은 막지 못함). `network: bridge`를 켜면 코드가 네트워크에 접근할 수 있습니다.
- 검증 범위: 가짜 `docker` 실행파일로 인자·타임아웃·오류 처리를 테스트했고, **실제 Docker 로도 확인했습니다**(2026-10-15, Docker Desktop 29.x, Windows/WSL2): 컨테이너 안에서 10가지 격리 점검 통과, 메모리 한도 초과 시 종료(137), 프로세스 한도 거부, 타임아웃 시 컨테이너 제거, 이미지 없음은 실패, 적대적 테스트의 승인 위조는 막힘. 한계: 컨테이너는 VM이 아니고, macOS/rootless Docker 는 해 보지 않았으며, `network: bridge` 에서는 네트워크가 열립니다. 이미지에는 의존성이 미리 들어 있어야 합니다(`tests/docker/Dockerfile` 가 예시).

## Dashboard

```bash
devorch dashboard -p /path/to/project     # http://127.0.0.1:8765 (--port 0 = 자동 선택)
```

작업 목록(위험도·리뷰/테스트/승인 게이트), 작업 상세(위험 요인·리뷰 결과·diff), 감사 로그(작업별 필터), 벤치마크 보고서를 봅니다.

- **읽기 전용:** GET 외 요청은 405, 승인/쓰기 엔드포인트가 없습니다. 승인은 터미널의 `devorch approve`로만 합니다.
- loopback 바인딩, Host 헤더 검사(DNS rebinding 방지), CORS 없음, 원격 출처 없는 CSP. LLM이 만든 텍스트는 `textContent`로만 삽입합니다.
- **인증이 없습니다.** diff와 감사 로그가 보이므로 `--host`로 외부에 노출하지 마세요(노출 시 경고를 띄움).
