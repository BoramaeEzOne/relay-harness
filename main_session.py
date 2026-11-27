"""main_session.py — 감독이 다루는 메인 세션의 모양. 진짜(sdk_session.py)와 가짜(fake_session.py)가 같이 쓴다.

  open() → turn(prompt)가 이벤트를 하나씩 낸다 → context() · running() → close()
  (4단계) interrupt(): 감독이 도는 턴을 끊는다(시간 한도). 턴은 끝 이벤트를 내고 끝난다.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, AsyncGenerator, Protocol


@dataclass
class Event:
    """메인 세션이 턴 안에서 내는 일 하나. 진짜(SDK 메시지)와 가짜가 같은 모양이다."""
    kind: str           # tool(메인이 툴을 부름·결과를 받음) · text(메인의 글) · agent(서브에이전트의 한 걸음) · end(턴 끝)
                        # · limit(사용 한도 상태: status · resets_at · type)
    say: str = ""       # 감독 터미널에 보일 한 줄
    main: bool = True   # 메인 세션 context에 들어가는 일인가. agent는 아니다
    data: Any = None


class SessionDied(Exception):
    """메인 세션이 턴 끝 없이 죽었다(프로세스가 죽음, 연결이 끊김, 열지 못함)."""


class MainSession(Protocol):
    async def open(self) -> None: ...
    def turn(self, prompt: str | None) -> AsyncGenerator[Event, None]: ...  # None: 보내지 않고 다음 턴을 받는다
    async def context(self) -> dict: ...                                # {"percent": 0~100, ...}
    def running(self) -> list[str]: ...                                 # 아직 도는 백그라운드 서브에이전트
    async def interrupt(self) -> None: ...                              # 도는 턴을 끊는다(Esc와 같다)
    async def close(self) -> None: ...
