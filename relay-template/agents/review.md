# <프로젝트> review — 프로젝트 규칙

build가 일 하나를 끝냈다. 파일은 읽기만 하고, 테스트는 `.venv/bin/python -m pytest tests`로 직접 돌려 본다.

## 확인 목록

1. accept가 모두 테스트로 옮겨졌고, 직접 돌린 테스트가 모두 통과한다.
2. goal과 설계 문서에 없는 값이나 goal 밖의 기능이 없다.
3. rework 회차면 지시서 rework의 이유가 모두 고쳐졌다.

## 판정

- 모두 맞으면 pass. line: `<id> r<회차> review-1: 1~3 확인 · 통과 N`
- 하나라도 어긋나면 rework. reasons는 한 줄씩: `<파일>: <어긋난 것> — <고칠 방향>`
- 설계 문서가 정하지 않아 판단할 수 없으면 raise_question.
