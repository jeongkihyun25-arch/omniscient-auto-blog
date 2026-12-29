# 블로그 건강검진 + 중복글 탐지기

omniscient.kr 글 전체를 매일 자동 검사해서, 먼저 고칠 글을 점수 낮은 순으로 보여주는 도구입니다.
Python 표준 라이브러리만 사용합니다(설치할 패키지 없음).

## 검사 항목 (글별 100점)

| 항목 | 기준 |
|---|---|
| 깨진 내부링크 | 내부 링크 상태 확인(404 등) |
| 이미지 alt | alt 없는 이미지 개수 |
| meta description | 누락 여부, 길이 120~150자 |
| AdSense | 3곳(목차 뒤·중간·하단) |
| 제휴 버튼 | 트립닷컴·마이리얼트립 링크 개수(2곳 권장) |
| 대표이미지 | base64 SVG 사용 여부 |
| 구연도 표기 | 본문 2024년/2025년 |
| 내부링크 | 3개 이상 |
| 글자수 | 1,500자 미만이면 감점 |

중복글 탐지: 제목 토큰 유사도(Jaccard 60%) + 본문 핵심 키워드 겹침(40%)으로
유사 쌍을 %와 함께 보여줍니다. 합치거나 제목·각도를 나눌 후보입니다.

## 로컬 실행

```bash
python3 blog_health.py                 # 전체 글 검사 → report.json, dashboard.html
python3 blog_health.py --limit 20      # 20개만
python3 blog_health.py --no-link-check # 링크 검사 생략(빠름)
python3 blog_health.py --threshold 0.4 # 중복 기준 높이기
python3 tests/test_blog_health.py      # 샘플 픽스처 테스트
```

결과는 `dashboard.html`을 브라우저로 열면 됩니다(모바일 친화, 점수 낮은 순).

## GitHub 자동 실행

`.github/workflows/blog-health.yml`이 매일 05:00(KST)에 실행되고,
Actions 탭에서 수동 실행도 됩니다. 결과가 바뀌면 `report.json`·`dashboard.html`만
자동 커밋하고, 아티팩트로도 올라갑니다.
GitHub Pages를 켜면 `blog-health/dashboard.html` 주소로 폰에서 바로 볼 수 있습니다.

> 참고: Muse GitHub 앱에 workflows 권한이 없어 워크플로 파일은
> `blog-health-workflow.yml` 템플릿으로 올라가 있습니다.
> GitHub 웹에서 이 파일을 `.github/workflows/blog-health.yml` 경로로
> 옮기면(파일 열기 → 연필 → 파일명 수정) 매일 자동 실행이 켜집니다.
