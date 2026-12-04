from __future__ import annotations

from collections.abc import Sequence

from redis import Redis
from rq import Queue, Worker

from packages.shared.config import get_settings

QUEUE_NAME = "football"
LLM_QUEUE_NAME = "football-llm"


def build_queue(queue_name: str = QUEUE_NAME) -> Queue:
    settings = get_settings()
    connection = Redis.from_url(settings.redis_url)
    return Queue(queue_name, connection=connection)


def configured_queue_names(raw: str | None = None) -> list[str]:
    source = get_settings().worker_queues if raw is None else raw
    names = [part.strip() for part in source.split(",") if part.strip()]
    return names or [QUEUE_NAME]


def main(queues: Sequence[str] | None = None) -> None:
    names = list(queues) if queues is not None else configured_queue_names()
    Worker([build_queue(name) for name in names]).work()


if __name__ == "__main__":
    main()
