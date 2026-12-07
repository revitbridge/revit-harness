"""Form composition, presentation labels and JSON turn outcomes."""
import re
from dataclasses import dataclass

from revit_harness.errors import ApiError
from revit_harness.session import MAX_MESSAGE_CHARS


def request_label(source, chinese):
    if source == "designer":
        return "来自你的请求" if chinese else "from your request"
    return "模型选择" if chinese else "chosen by the model"


def message_language(text, language):
    return language or ("zh" if re.search(r"[\u3400-\u9fff]", text) else "en")


def form_reply(form, replies, language):
    from revit_harness.engine import answers_for

    answers = answers_for(form, replies)
    colon, comma = ("：", "、") if language == "zh" else (": ", ", ")
    lines = []
    for index, question in enumerate(form["questions"], 1):
        labels = [item["label"] for item in answers["items"] if item["id"] == question["id"]]
        lines.append(f"{index}. {question['text']}{colon}{comma.join(labels)}")
    # QuestionForm.tsx slices the displayed message in UTF-16 code units.
    encoded = "\n".join(lines).encode("utf-16-le", errors="surrogatepass")
    # A split surrogate displays as U+FFFD and must remain encodable for the model.
    return encoded[:2 * MAX_MESSAGE_CHARS].decode("utf-16-le", errors="replace"), answers


@dataclass
class DesignerInput:
    original: str | None = None

    def message(self, harness, session, text, *, answers=None, language=None, **options):
        if answers is None:
            self.original = text
        return harness.message(session, text, answers=answers, language=message_language(text, language), **options)


def outcome(harness, session, turn_events, *, redactor) -> dict:
    """Summarize engine state and the displayed events without transport policy or usage."""
    result = {"session_id": session.session_id, "state": "answered"}
    if session.plan:
        result.update(plan=session.plan.event(), state="plan" if session.plan.current else "answered")
    tokens = []
    errors = []
    for event in turn_events:
        if event.name == "token":
            tokens.append(event.data)
        elif event.name == "spec":
            result.update(card=event.data, state="card")
        elif event.name in ("execution", "review"):
            result[event.name] = event.data
        elif event.name == "error":
            errors.append(event.data)
    if form := harness.pending_form(session):
        result.update(form=form, state="form")
    result["text"] = "".join(tokens)
    if errors:
        result.update(state="error", code="turn_error", errors=errors, text=result["text"] or errors[-1]["detail"])
    return redactor.clean(result) if redactor is not None else result


def raise_for_status(result):
    """Recover a pre-execution harness exception for clients with an error channel."""
    if "status" in result and result["state"] == "error":
        error = ApiError(result["status"], **result["errors"][0])
        error.thread_id = result["session_id"]
        raise error
