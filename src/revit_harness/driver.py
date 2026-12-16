"""Form composition, presentation labels and JSON turn outcomes."""
import re

from revit_harness.errors import ApiError
from revit_harness.new_tools import review_summary
from revit_harness.session import MAX_MESSAGE_CHARS


def repeat_advice(chinese=False, *, attached=True):
    if not attached:
        return ("该工具已运行过\u3002如需再次运行\uff0c请用 harness_call 调用该工具\u3002" if chinese else
                "This tool already ran. Call the tool with harness_call to run it again.")
    if chinese:
        return "已附上先前的结果\u3002如需再次运行该工具\uff0c请用 harness_call 调用该工具\u3002"
    return "The earlier result is attached. Call the tool with harness_call to run it again."


def selection_preview(ids, chinese):
    limit = 20
    count = len(ids)
    if count > limit:
        head = ", ".join(map(str, ids[:limit]))
        if chinese:
            return f"{head} (另有 {count - limit:,} 个; 当前共选择 {count:,} 个)"
        return f"{head} (+{count - limit:,} more; {count:,} from the current selection)"


def request_label(source, chinese):
    if source == "designer":
        return "来自你的请求" if chinese else "from your request"
    return "模型选择" if chinese else "chosen by the model"


def binding_label(binding, chinese):
    if binding.evidence == "tool:current_selection":
        return "来自当前选择" if chinese else "from the current selection"
    if binding.evidence == "preference:sketch_match":
        return "与你的草图一致，由模型选择" if chinese else "matches your sketch, chosen by the model"
    if binding.evidence.startswith("result:selection_") and binding.evidence.endswith(".id"):
        return "来自你的选择" if chinese else "from your selection"
    if binding.source in ("designer", "preference"):
        return request_label(binding.source, chinese)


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
    # Bound the displayed reply in UTF-16 code units.
    encoded = "\n".join(lines).encode("utf-16-le", errors="surrogatepass")
    # A split surrogate displays as U+FFFD and must remain encodable for the model.
    return encoded[:2 * MAX_MESSAGE_CHARS].decode("utf-16-le", errors="replace"), answers


def outcome(harness, session, turn_events, *, redactor) -> dict:
    """Summarize engine state and the displayed events without transport policy or usage."""
    result = {"session_id": session.session_id, "state": "answered"}
    tokens = []
    errors = []
    for event in turn_events:
        if event.name == "token":
            tokens.append(event.data)
        elif event.name == "spec":
            result.update(card=event.data, state="card")
        elif event.name == "execution":
            result[event.name] = event.data
            saved = event.data.get("saved_tool") if isinstance(event.data, dict) else None
            if isinstance(saved, dict) and (saved.get("saved") or saved.get("state") == "saving"):
                result["new_tools"] = [review_summary(saved)]
        elif event.name == "no_tool_fits":
            result.update(no_tool_fits=True, nearest_tools=event.data["nearest_tools"],
                          no_tool_reason=event.data["reason"])
            if harness.options.delegate:
                result["code"] = "no_tool_fits"
        elif event.name == "repeated_run":
            # The planner only asked again for something that already ran: say so, with that result.
            result.update(repeated_run=True, earlier_result=event.data["earlier"])
            if "nearest_tools" in event.data:
                result["nearest_tools"] = event.data["nearest_tools"]
        elif event.name == "planner_stopped":
            # The planner was stopped; whatever ran before stays in the result.
            result["nearest_tools"] = event.data.get("nearest_tools", [])
            if event.data.get("ran_tools"):
                result["ran_tools"] = event.data["ran_tools"]
            if event.data["reason"] == "planner_budget":
                result.update(code="planner_budget", planner_budget=True, budget_s=event.data["budget_s"])
            elif harness.options.delegate:
                result["code"] = event.data["reason"]
        elif event.name == "error":
            errors.append(event.data)
            if "nearest_tools" in event.data:
                result["nearest_tools"] = event.data["nearest_tools"]
    if form := harness.pending_form(session):
        result.update(form=form, state="form")
    result["text"] = "".join(tokens)
    if errors:
        code = errors[-1].get("error") or errors[-1].get("code") or "turn_error"
        result.update(state="error", code=code, errors=errors, text=result["text"] or errors[-1]["detail"])
    return redactor.clean(result) if redactor is not None else result


def raise_for_status(result):
    """Recover a pre-execution harness exception for clients with an error channel."""
    if "status" in result and result["state"] == "error":
        error = ApiError(result["status"], **result["errors"][0])
        error.thread_id = result["session_id"]
        raise error
