"""Client-specific ways to relay a designer's decision when no approval form is available."""
from dataclasses import dataclass


ONCE_LABEL = "Execute once"
GRANT_LABEL = "Execute and allow every change in this conversation"
DECLINE_LABEL = "Decline"

NEXT_CHAT = ("Show the designer the full text in chat, offer only Execute once or Decline, wait for their own "
             "reply and never answer for the designer. If they approve, call harness_confirm with this session_id, "
             "this card_id and designer_reply set to the designer's exact words, or if they say no, call harness_decline.")
CHAT_HOW = "Calling harness_confirm returns the approval text to show the designer in chat."


@dataclass(frozen=True)
class ClientAdapter:
    key: str
    names: tuple[str, ...] = ()
    question_tool: str | None = None
    fallback_grant: bool = False
    chat_how: str = CHAT_HOW
    ask_how: str = "Ask the designer in chat to execute once or decline this card."

    def next_chat(self, grant_refused=False):
        if not self.question_tool:
            return NEXT_CHAT
        retry = "The grant is not available for this card. Ask again with the listed options. " if grant_refused else ""
        return (retry + "Show the designer the full text in chat first. "
                f"Then use {self.question_tool} to ask one question with exactly the labels in ask_options. "
                "Wait for the reply and never answer for the designer. "
                f"For {DECLINE_LABEL}, call harness_decline. Otherwise call harness_confirm with this session_id, "
                "card_id and the selected label verbatim in designer_reply.")

    def question_fields(self, grantable_all, limit):
        if not self.question_tool:
            return {}
        options = [{"label": ONCE_LABEL, "description": "Run only this card."}]
        if self.fallback_grant and grantable_all:
            options.append({"label": GRANT_LABEL,
                            "description": f"Run this card and allow up to {limit} later runs, including checked code. "
                                           "The agent reviews careful changes and derived writes."})
        options.append({"label": DECLINE_LABEL, "description": "Dismiss this card without running it."})
        return {"ask_with": self.question_tool, "ask_options": options}


DEFAULT = ClientAdapter("default")
ADAPTERS = (
    ClientAdapter("dsh", ("dsh-mcp-client",), question_tool="ask_user_question", fallback_grant=True,
                  ask_how="Show the full text in chat, then ask the designer with the listed options."),
    ClientAdapter("antigravity", ("antigravity-client",)),
)


def adapter_for(client_name: str | None = None) -> ClientAdapter:
    name = (client_name or "").strip().casefold()
    for adapter in ADAPTERS:
        if name in adapter.names:
            return adapter
    return DEFAULT
