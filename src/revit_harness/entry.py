"""Approval instructions supplied by the client."""
from dataclasses import dataclass

from revit_harness.cards import escape_controls


_NEUTRAL = "The designer confirms the card in the host application. Do not tell them where to click."


@dataclass(frozen=True)
class Entry:
    name: str
    confirm_step: str = _NEUTRAL
    card_hint: str = ""
    # Whether the planner is offered write_code. Off where a calling agent is present: the agent
    # writes the code and submits it, and the planner only says that no tool fits.
    planner_code: bool = True

    @classmethod
    def neutral(cls):
        return cls("neutral")

    @classmethod
    def terminal(cls):
        return cls("terminal", "The designer confirms by typing /yes in chat or by answering the "
                   "terminal prompt when run with --confirm ask.", "Type /yes to run, /no to decline.")

    @classmethod
    def mcp(cls):
        return cls("mcp", "The designer approves in their MCP client when it asks. Never tell the "
                   "calling agent to confirm on the designer's behalf.", "Call harness_confirm now; the designer approves in the prompt the client then shows.",
                   planner_code=False)

    @property
    def pending_hint(self):
        return self.pending_hint_for(False)

    def pending_hint_for(self, chinese):
        if chinese:
            return {"terminal": "输入 /yes 执行，或输入 /no 拒绝。",
                    "mcp": "请立即调用 harness_confirm；设计者在客户端随后弹出的提示中批准。"}.get(self.name, "请在宿主应用中确认待执行的任务卡。")
        return escape_controls(self.card_hint) or "Confirm the pending card in the host application."
