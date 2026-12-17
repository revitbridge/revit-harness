"""Client-specific ways to relay a designer's decision when no approval form is available."""
from dataclasses import dataclass


MONITOR_REVIEW = ("A separate monitor model reviews careful changes and code. "
                  "Fast add-only changes may run before review.")
ONCE_LABEL = "Execute once"
GRANT_LABEL = "Execute and allow every change in this conversation"
DECLINE_LABEL = "Decline"

NEXT_CHAT = ("Show the designer the full text in chat first. {ask} Offer only the choices in ask_options. "
             "You may translate the labels. Wait for the designer's own answer and never answer for the designer. "
             "For Decline, call harness_decline. Otherwise call harness_confirm with this session_id, this card_id, "
             "designer_reply set to their exact words or selected option label and designer_decision set to the "
             "chosen option's decision. After a conversation grant, careful changes still come back for review "
             "and the grant ends with this server process.")
CHAT_HOW = "Calling harness_confirm returns the approval text to show the designer in chat."


@dataclass(frozen=True)
class ClientAdapter:
    key: str
    names: tuple[str, ...] = ()
    question_tool: str | None = None
    chat_how: str = CHAT_HOW
    ask_how: str = "Show the full text in chat, then ask the designer to choose from ask_options."

    def next_chat(self, grant_refused=False):
        retry = "The grant is not available for this card. Ask again with the listed options. " if grant_refused else ""
        ask = (f"Use {self.question_tool} to ask the designer to choose." if self.question_tool else
               "Ask the designer to choose using the client's own question or choice tool if available, otherwise in chat.")
        return retry + NEXT_CHAT.format(ask=ask)

    def question_fields(self, grantable_all, limit, *, monitored=False):
        options = [{"decision": "once", "label": ONCE_LABEL, "description": "Run only this card."}]
        if grantable_all:
            options.append({"decision": "conversation", "label": GRANT_LABEL,
                            "description": f"Run this card and allow up to {limit} later runs, including checked code. "
                                           + (MONITOR_REVIEW if monitored else
                                              "The agent reviews careful changes and derived writes.")})
        options.append({"decision": "decline", "label": DECLINE_LABEL,
                        "description": "Dismiss this card without running it."})
        fields = {"ask_options": options}
        if self.question_tool:
            fields["ask_with"] = self.question_tool
        return fields


DEFAULT = ClientAdapter("default")
ADAPTERS = (
    ClientAdapter("dsh", ("dsh-mcp-client",), question_tool="ask_user_question"),
    ClientAdapter("antigravity", ("antigravity-client",)),
)


def adapter_for(client_name: str | None = None) -> ClientAdapter:
    name = (client_name or "").strip().casefold()
    for adapter in ADAPTERS:
        if name in adapter.names:
            return adapter
    return DEFAULT
