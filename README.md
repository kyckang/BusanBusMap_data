# 부산 버스맵 — 지하철 시간표 데이터

부산 버스맵 앱이 받아 가는 부산 도시철도 **열차 시간표**(실시간 도착정보 아님)와 공휴일 파일입니다.
GitHub Actions 가 한 달에 한 번 공공데이터 API 에서 새로 받아 정리해 올리고,
앱은 와이파이에 연결돼 있을 때 주 1회 `subway/v1/manifest.json` 을 확인해 새 시간표가 있으면 받아 갑니다.

| 파일 | 내용 |
|---|---|
| `subway/v1/manifest.json` | 받은 날(`fetched`)·열차 수·파일별 sha256 |
| `subway/v1/subway_timetable.txt.gz` | 역·요일(평일/토/휴일)·방향별 열차 시각 (gzip) |
| `subway/v1/subway_holidays.txt` | 공휴일 (휴일 시간표를 쓰는 날) |
| `subway/v1/subway_stations.tsv` | 역 목록 (시간표를 받을 역 — 앱에 든 것과 같음) |

## 출처 (공공데이터포털 data.go.kr)

- 부산교통공사_부산도시철도 열차시각표 조회 서비스 (1~4호선)
- 국토교통부_(TAGO)_지하철정보 (동해선·부산김해경전철)
- 한국천문연구원_특일 정보 (공휴일)
- 역 이름·위치: 부산교통공사, 국가철도공단, 전국도시철도역사정보표준데이터

시간표 기준이라 지연·운행 조정이 있으면 실제 운행과 다를 수 있습니다.

## 갱신 방식

- `.github/workflows/update-subway.yml`: 매달 3일 04:23(한국 시간) `tools/update_subway_data.py --stations-from … --publish subway/v1`
  — 실패하면(API 장애 등) 6·10·17일에 다시 시도합니다 (그달에 이미 성공했으면 그날은 바로 끝남).
- 모든 역에 시간표가 있고, 지난번보다 열차 수가 15% 넘게 바뀌지 않았을 때만 올립니다 (아니면 실행 실패로 알림).
  시간표 개정이 맞으면 Actions 탭 → 이 워크플로 → Run workflow → `force` 를 켜고 실행.
- 내용이 지난번과 같으면 시간표는 그대로 두고 확인한 날(`last_check.txt`)만 남깁니다 (폰도 다시 받지 않음).
  공개 저장소는 60일 동안 커밋이 없으면 GitHub 이 예약 실행을 멈추기 때문입니다.
- API 인증키는 저장소 Secrets 의 `SUBWAY_SERVICE_KEY` 에만 있습니다.
- 원본 코드는 앱 저장소의 `tools/update_subway_data.py`·`tools/data_repo/` 입니다. 고치면 이 저장소로 복사합니다.
