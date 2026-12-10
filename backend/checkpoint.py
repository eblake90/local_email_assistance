"""Short-term memory: a LangGraph checkpointer that saves through the broker.

LangGraph saves the graph state after every step. Its own SQLite checkpointer needs the database file, and the
sandbox has no files. So this checkpointer keeps the same rows (tables `checkpoints` and `writes`, same columns as
LangGraph's SqliteSaver) but hands them to the broker, which writes them into raw.sqlite. The broker fixes the
thread id to the current run, so one run can never read or overwrite another run's state.
"""
from __future__ import annotations

import base64
import json
import random
from typing import Any, Iterator, Sequence

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (WRITES_IDX_MAP, BaseCheckpointSaver, ChannelVersions, Checkpoint,
                                       CheckpointMetadata, CheckpointTuple, get_checkpoint_id,
                                       get_checkpoint_metadata)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


class BrokerSaver(BaseCheckpointSaver[str]):
    def __init__(self, request) -> None:
        """`request(op, **fields)` sends one message to the broker and returns its answer."""
        super().__init__()
        self.request = request

    def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        conf = config["configurable"]
        ns = conf.get("checkpoint_ns", "")
        row = self.request("ckpt_get", ns=ns, checkpoint_id=get_checkpoint_id(config) or "")
        if not row:
            return None
        base = {"thread_id": conf["thread_id"], "checkpoint_ns": ns}
        writes = [(w["task_id"], w["channel"], self.serde.loads_typed((w["type"], base64.b64decode(w["blob"]))))
                  for w in row["writes"]]
        return CheckpointTuple(
            config={"configurable": {**base, "checkpoint_id": row["checkpoint_id"]}},
            checkpoint=self.serde.loads_typed((row["type"], base64.b64decode(row["blob"]))),
            metadata=json.loads(row["metadata"] or "{}"),
            parent_config={"configurable": {**base, "checkpoint_id": row["parent_id"]}} if row["parent_id"] else None,
            pending_writes=writes)

    def put(self, config: RunnableConfig, checkpoint: Checkpoint, metadata: CheckpointMetadata,
            new_versions: ChannelVersions) -> RunnableConfig:
        conf = config["configurable"]
        ns = conf.get("checkpoint_ns", "")
        kind, blob = self.serde.dumps_typed(checkpoint)
        self.request("ckpt_put", ns=ns, checkpoint_id=checkpoint["id"], parent_id=conf.get("checkpoint_id") or "",
                     type=kind, blob=_b64(blob),
                     metadata=json.dumps(get_checkpoint_metadata(config, metadata), default=str))
        return {"configurable": {"thread_id": conf["thread_id"], "checkpoint_ns": ns,
                                 "checkpoint_id": checkpoint["id"]}}

    def put_writes(self, config: RunnableConfig, writes: Sequence[tuple[str, Any]], task_id: str,
                   task_path: str = "") -> None:
        conf = config["configurable"]
        rows = []
        for idx, (channel, value) in enumerate(writes):
            kind, blob = self.serde.dumps_typed(value)
            rows.append({"idx": WRITES_IDX_MAP.get(channel, idx), "channel": channel, "type": kind,
                         "blob": _b64(blob)})
        self.request("ckpt_writes", ns=conf.get("checkpoint_ns", ""), checkpoint_id=conf["checkpoint_id"],
                     task_id=task_id, task_path=task_path, writes=rows)

    def list(self, config, *, filter=None, before=None, limit=None) -> Iterator[CheckpointTuple]:
        return iter(())                        # history browsing is not offered to the sandbox

    def get_next_version(self, current: str | None, channel: None) -> str:
        current_v = 0 if current is None else current if isinstance(current, int) else int(current.split(".")[0])
        return f"{current_v + 1:032}.{random.random():016}"
