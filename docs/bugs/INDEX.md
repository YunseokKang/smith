# 운영 결함 기록

| ID | 제목 | 발생 | 수정 |
|----|------|------|------|
| [BUG-2026-001](BUG-2026-001-mail-follow-up-without-context.md) | 메일 질의응답의 이어지는 질문이 앞선 대화를 모른 채 답함 | 2026-10-05 | 원장 v16 대화 이력 |
| [BUG-2026-002](BUG-2026-002-repaired-opinion-took-another-holdings-slot.md) | 수정 병합이 거부된 종목 의견 자리를 다른 종목으로 채워 1위 종목이 "의견 없음"으로 발송됨 | 2026-10-17 | `narrative.merge` 정체 기반 병합, `must_opine` 강제 |
| [BUG-2026-003](BUG-2026-003-source-check-hash-tripped-the-phone-rule.md) | 조사 항목의 출처 확인 해시(SHA-256) 숫자열이 전화번호 규칙에 걸려 금리판이 서술 없이 발송 | 2026-10-18 | 모델 입력 항목을 본문 필드로 한정, 서술 실패를 발송 로그에 기록 |
| [BUG-2026-004](BUG-2026-004-fitbit-days-booked-on-utc-date.md) | Fitbit 수면·운동 기록이 현지 날짜가 아니라 UTC 날짜로 저장돼 아침에 끝난 잠이 전날로 들어감 | 2026-10-27 | `fitbit._local`(UTC 시각 + 시차), 14일 재동기화 |
| [BUG-2026-005](BUG-2026-005-system-prompt-past-windows-command-line-limit.md) | 해석 지시문이 Windows 명령줄 한도(32,767자)를 넘어 부동산 레터가 AI 해석 없이 발송됨 | 2026-10-28 | `--system-prompt-file`, 명령줄 길이 검사 |
| [BUG-2026-006](BUG-2026-006-sold-stock-cost-asked-of-the-client.md) | 판 종목의 매입가를 고객에게 되묻고, 연말 공제 제안이 올해 실현 이익을 모름 | 2026-11-03 | `realized.sales`, 남은 공제 기준 제안, `mail-answer-v17` |
| [BUG-2026-007](BUG-2026-007-restaurant-question-searched-central-seoul.md) | 역 이름으로 물은 맛집 상담에 서울 도심(종각·광화문) 가게를 답함(손으로 적은 동네 목록 밖, 지명 없는 검색) | 2026-11-16 | `places.py` 전국 지명 사전, 지명 없으면 검색하지 않고 추측을 알림 |
| [BUG-2026-008](BUG-2026-008-daily-news-dropped-for-unlisted-outlets.md) | 하루 일과 메일의 뉴스가 매체 허용 목록에 걸려 0건으로 발송됨(모델은 목록을 몰랐음) | 2026-11-18 | 목록을 모델 입력에 포함(`daily-news-v2`), 목록 확대, 버린 매체 호스트 기록 |
| [BUG-2026-009](BUG-2026-009-counsel-answered-suggestions-it-could-not-see.md) | "추천 질문 모두 답해줘"에 그 질문을 모른 채 답하고, 공개 가격 문장이 말없이 지워져 권고의 근거가 빠짐 | 2026-11-20 | 추천 질문을 대화 이력에 싣고 받아들이면 다시 계획, 인용한 조사 결과의 가격 허용, 지운 문장 수 알림 |
| [BUG-2026-010](BUG-2026-010-counsel-promised-to-keep-taste-it-did-not-keep.md) | 상담이 취향 피드백을 반영하겠다고 답하고 절반만 저장했고(미완성 문장 누락, 정정 안 됨), 주말 나들이 추천은 그 기억을 읽지 못함 | 2026-11-21 | 공유 기억 주제 `taste`(고객 문장 그대로), 상담의 바로잡기, 나들이 취향 읽기 연결, `counsel-answer-v5` |
| [BUG-2026-011](BUG-2026-011-insight-card-leaned-on-a-hidden-field.md) | '눈여겨볼 변화' 카드가 메일에 없는 본문에 기대어 맥락 없이 발송됨(첫 독자는 본문까지 읽었고, 재작성이 더한 둘째 문장은 카드에서 잘림) | 2026-11-25 | 첫 독자가 메일에 보이는 글만 읽음, `missing_context`(`reader-v5`), "카드 하나만 읽어도"(`narrative-v49`) |
| [BUG-2026-012](BUG-2026-012-letter-wider-than-phone-at-large-font.md) | 큰 글자 설정의 폰에서 레터가 화면보다 넓어져 오른쪽이 잘림(두 사람 몫이 붙은 범례 항목이 한 줄로 묶임, 표 칸·타일 금액도) | 2026-11-30 | 범례 항목별 줄, inline-block의 `nowrap` 제거, 표 칸 기준, 타일 금액 두 조각, `scripts/phone_fit.py` |
| [BUG-2026-013](BUG-2026-013-counsel-muscle-answer-cut-and-without-inbody.md) | 근육량 상담 답이 결론 문장 삭제로 "다만"부터 시작했고, 그 주 레터 주제만 받아 입력한 인바디 근육량을 "기록에 없다"고 함 | 2026-12-05 | 질문 답의 진단·약 문장은 남기고 유의사항, 버린 문장 뒤 접속어 정리, 질문으로 건강 주제·항목 고르기 |
