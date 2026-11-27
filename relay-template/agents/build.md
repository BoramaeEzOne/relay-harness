# <프로젝트> build — 프로젝트 규칙

이 세션의 cwd는 <프로젝트>다. 일 하나는 지시서의 goal 하나다. 설계 문서는 `docs/design.md`다.

## 단위 둘

1/2 테스트: accept를 테스트로 옮기고 `.venv/bin/python -m pytest tests`로 돌려 새 테스트가 실패하는 것을 본다.
2/2 구현: goal대로 고치고 같은 명령으로 모두 통과시킨다.
handoff line: `<id> r<회차> build: 통과 N, 실패 M · 바꾼 파일 <목록>`

## 지킬 것

- 고치는 곳은 `src/`와 `tests/`뿐이다. 테스트는 `.venv/bin/python -m pytest tests …`로만 돌린다.
- 설계 문서와 goal에 없는 값(이름, 수치, 형식)은 지어내지 않고 raise_question으로 묻는다.
- goal 밖의 기능을 더하지 않는다.
