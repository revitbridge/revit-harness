"""The instructions and presentation supplied by a host adapter."""
import re
from dataclasses import dataclass

from revit_bridge import host_instructions


_SENTINEL = "HARNESS_CONFIRM"
_NEUTRAL = "The designer confirms the card in the host application. Do not tell them where to click."
_FORM_ANSWERS = "In form answers, other: true marks the designer's own words."
_NO_CODE = (
    "This host runs only saved tools: it never runs code the model writes, so an execute_code "
    "spec is not shown to the designer. Propose a run_tool spec with a tool from list_tools. If "
    "no saved tool fits, write no code: tell the designer that no tool here does this, describe "
    "in one sentence the tool they would need"
)


@dataclass(frozen=True)
class Entry:
    name: str
    confirm_step: str = _NEUTRAL
    card_hint: str = ""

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
                   "calling agent to confirm on the designer's behalf.", "Approve in your client when asked.")

    @classmethod
    def web(cls, button_label="确认并执行"):
        return _WebEntry("web", "Ask the designer to click a write card.", button_label=button_label)

    def instructions(self, role=None, *, mentions=False):
        text = host_instructions(role=role, code=False, mentions=mentions, confirm_button_label=_SENTINEL)
        if role not in (None, "planner", "analyst", "supervisor"):
            if _SENTINEL in text:
                raise RuntimeError(f"Unexpected revit_bridge confirmation instruction for {role}")
            return text
        replacement = self.confirm_step
        if role in (None, "planner"):
            # Exclude the number, indentation and final newline from the edit.
            pattern = (r"(?m)^(?P<indent>[ \t]*)\d+\. "
                       r"(?P<body>[^\r\n]+(?:\r?\n(?P=indent)[ \t]+\S[^\r\n]*)*)")
        elif role == "analyst":
            # The analyst repeats the same direction on an unnumbered route line.
            pattern = rf'(?m)^[ \t]+(?P<body>Ask the designer to click "{_SENTINEL}"[^\r\n]*)'
        else:
            pattern = rf'(?P<body>by clicking "{_SENTINEL}" on the card in this chat)'
            replacement = "in the host application"
        matches = [m for m in re.finditer(pattern, text) if _SENTINEL in m["body"]]
        if text.count(_SENTINEL) != 1 or len(matches) != 1:
            raise RuntimeError(f"Expected one revit_bridge confirmation instruction for {role or 'single'}")
        start, end = matches[0].span("body")
        return text[:start] + replacement + text[end:]

    def host_lines(self, role):
        if role in (None, "planner"):
            return ("- When no tool fits, describe the tool the designer would need. " + _FORM_ANSWERS,)
        return ()

    @property
    def pending_hint(self):
        return self.pending_hint_for(False)

    def pending_hint_for(self, chinese):
        if chinese:
            return {"terminal": "输入 /yes 执行，或输入 /no 拒绝。",
                    "mcp": "请在客户端提示时批准执行。"}.get(self.name, "请在宿主应用中确认待执行的任务卡。")
        return self.card_hint or "Confirm the pending card in the host application."

    @property
    def code_not_offered(self):
        return _NO_CODE + "."

    workbench_link = ""
    workbench_path = ""
    result_recipient = "host"
    integer_range_error = "integer option values must be in the safe integer range (-(2^53-1) to 2^53-1)"
    ready_notice_zh = "本轮任务卡已保留，仍可由设计者确认。"
    retained_result_zh = "已保留执行结果，可以在下一条消息中说明执行情况。"

    def missing_tool_choices(self, chinese):
        return {"dismiss": "知道了" if chinese else "Dismiss"}

    def missing_tool_question(self, chinese):
        return "没有现成的工具能完成这件事。" if chinese else "No existing tool can do this."


@dataclass(frozen=True)
class _WebEntry(Entry):
    button_label: str = "确认并执行"
    workbench_path = "/capabilities/authoring"
    workbench_link = f"[workbench]({workbench_path})"
    result_recipient = "page"
    integer_range_error = "integer option values must be in the browser's safe integer range"
    ready_notice_zh = "本轮任务卡已保留，仍可确认并执行。"
    retained_result_zh = "页面保留了执行结果，可以在下一条消息中说明执行情况。"

    def pending_hint_for(self, chinese):
        if chinese:
            return f"请在待执行的任务卡上点击“{self.button_label}”。"
        return f'Click "{self.button_label}" on the pending card.'

    def instructions(self, role=None, *, mentions=False):
        text = host_instructions(role=role, code=False, mentions=mentions, confirm_button_label=self.button_label)
        if role in (None, "planner") and len(re.findall(r'(?m)^[ \t]*\d+\. Ask the designer to click "', text)) != 1:
            raise RuntimeError(f"Expected one revit_bridge confirmation instruction for {role or 'single'}")
        return text

    def host_lines(self, role):
        if role == "analyst":
            return ("", "With route none, end `note` with exactly this Markdown link to where a new tool is tried "
                    f"and saved: {self.workbench_link}.")
        if role in (None, "planner"):
            return (f"- When no tool fits, describe it with exactly this Markdown link: {self.workbench_link} "
                    f"to try and save it for list_tools. {_FORM_ANSWERS}",)
        return ()

    @property
    def code_not_offered(self):
        return _NO_CODE + f", and that a new one can be made in the {self.workbench_link}."

    def missing_tool_choices(self, chinese):
        return {"authoring": "去工具编写页" if chinese else "Open tool authoring",
                "remote_mcp": "用远程 MCP 让外部代理试写" if chinese else "Draft with an external agent via Remote MCP",
                "dismiss": "不添加" if chinese else "Not now"}

    def missing_tool_question(self, chinese):
        return "没有现成的工具能完成这件事，要现在添加吗？" if chinese else "No existing tool can do this. Add one now?"
