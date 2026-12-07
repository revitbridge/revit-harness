"""Turn driving shared by the terminal and MCP hosts."""
import asyncio
import re
from contextlib import aclosing
from dataclasses import dataclass

from revit_harness import auto
from revit_harness.engine import MAX_MESSAGE_CHARS, answers_for
from revit_harness.events import Event


def message_language(text, language):
    return language or ("zh" if re.search(r"[\u3400-\u9fff]", text) else "en")


def form_reply(form, replies, language):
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


async def drive_turn(harness, session, stream, observe, *, policy=None, user_message=None,
                     stop_after_plan_report=False):
    """Consume in the caller's task, inspecting proposals while their evidence is current."""
    stages = []
    selection_target = False
    lean_proposal = False

    async def events():
        nonlocal selection_target, lean_proposal
        async for event in stream:
            if event.name == "spec" and event.data.get("selection_target"):
                selection_target = True
            if event.name == "stage":
                if event.data["status"] == "start":
                    stages.append(event.data)
                else:
                    stages.pop()
            await observe(event)
            if event.name == "spec" and session.lean_card_profile:
                lean_proposal = True
                continue
            yield event
            if stop_after_plan_report and event.name == "token":
                break

    try:
        async with aclosing(stream), aclosing(events()) as frames:
            if policy is not None:
                refusal = await auto.decide(harness, session, frames, user_message, policy)
                if lean_proposal:
                    return "lean_needs_person"
                return "selection_target" if selection_target else refusal
            async for _ in frames:
                pass
    except (KeyboardInterrupt, asyncio.CancelledError):
        # A provider needs a reply for every interrupted assistant tool call.
        replied = set()
        for message in reversed(session.history):
            if message["role"] == "tool":
                replied.add(message["tool_call_id"])
                continue
            for call in message.get("tool_calls", []):
                if call["id"] not in replied:
                    session.add({"role": "tool", "tool_call_id": call["id"],
                                 "content": '{"error":"turn_interrupted"}'})
            break
        for stage in reversed(stages):
            await observe(Event("stage", {"role": stage["role"], "model": stage["model"], "status": "end"}))
        raise
