import base64
import shutil
import subprocess
import sys

from rich.console import Console
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.rule import Rule
from rich.table import Table
from rich.text import Text


class AgentUI:
    accent = "#67e8d2"
    highlight = "#a5b4fc"
    muted = "#8290a8"

    def __init__(self, version=""):
        self.console = Console()
        self.version = version
        self.chat_history = []
        self.status = "Ready"
        self.model_info = ""
        self.current_agent = None
        self.agent_usage = {}
        self.live = None
        self.thinking_agent = ""
        self.thinking_model = ""
        self.thinking_text = ""
        self.response_agent = ""
        self.response_model = ""
        self.response_text = ""
        self.tool_calls = []
        self.voice_mode = False
        self._voice_hint_shown = False

    def render_header(self):
        title = Text("RACER / DOER", style=f"bold {self.accent}")
        if self.version:
            title.append(f"  {self.version}", style=self.muted)

        header = Table.grid(expand=True)
        header.add_column(ratio=1)
        header.add_column(justify="right")
        header.add_row(title, Text("LOCAL AGENT SYSTEM", style=self.highlight))
        self.console.print(
            Panel(header, border_style=self.accent, padding=(0, 1))
        )

    def _agent_row(self, agent_name, entry):
        requests = entry["requests"]
        reported_requests = entry["reported_requests"]
        if reported_requests == 0:
            token_counts = "N/A / N/A"
        else:
            token_counts = (
                f'{entry["input_tokens"]:,} / {entry["output_tokens"]:,}'
            )
            if reported_requests < requests:
                token_counts = f"partial {token_counts}"

        agent_label = agent_name
        if entry["state"] == "RUNNING":
            agent_label = f"{agent_label} *"
        return (
            Text(agent_label, style="bold"),
            Text(entry["model"], style=self.highlight),
            Text(token_counts, style="bold"),
        )

    def render_usage_panel(self):
        table = Table(
            expand=True,
            show_header=True,
            header_style=f"bold {self.accent}",
            border_style="#344156",
            pad_edge=False,
        )
        table.add_column("AGENT", ratio=2)
        table.add_column("MODEL", ratio=2)
        table.add_column("IN / OUT", justify="right", ratio=2)

        for agent_name, entry in self.agent_usage.items():
            table.add_row(*self._agent_row(agent_name, entry))
        if not self.agent_usage:
            table.add_row("Waiting", "N/A", "N/A / N/A")

        return Panel(
            table,
            title=Text("AGENT TOKENS", style=f"bold {self.accent}"),
            subtitle=Text("This turn | exact input / output", style=self.muted),
            border_style="#53627a",
            padding=(0, 1),
        )

    def render_dashboard(self):
        status = Table.grid(expand=True)
        status.add_column()
        status.add_row(Text(self.status.upper(), style=f"bold {self.accent}"))
        if self.model_info:
            status.add_row(Text(self.model_info, style=self.highlight))
        status.add_row(Text("Live agent activity", style=self.muted))

        top_row = Table.grid(expand=True, padding=(0, 1))
        top_row.add_column(ratio=2)
        top_row.add_column(ratio=5)
        top_row.add_row(
            Panel(status, title="RACER", border_style=self.accent, padding=(1, 2)),
            self.render_usage_panel(),
        )
        dashboard = Table.grid(expand=True)
        dashboard.add_column()
        dashboard.add_row(top_row)
        dashboard.add_row(self.render_tool_calls_panel(live=True))
        content_row = Table.grid(expand=True, padding=(0, 1))
        content_row.add_column(ratio=5)
        content_row.add_column(ratio=2)
        content_row.add_row(
            self.render_response_panel(live=True),
            self.render_thinking_panel(live=True),
        )
        dashboard.add_row(content_row)
        return dashboard

    @staticmethod
    def _live_preview(content, max_characters):
        if len(content) <= max_characters:
            return content
        return "[Live preview; full output follows]\n..." + content[-max_characters:]

    def render_tool_calls_panel(self, live=False):
        visible_calls = self.tool_calls[-3:] if live else self.tool_calls[-30:]
        lines = []
        if not visible_calls:
            lines.append("No tools called this turn.")
        else:
            omitted = len(self.tool_calls) - len(visible_calls)
            if omitted:
                lines.append(f"{omitted} earlier tool call(s) omitted.")
            for call in visible_calls:
                state = call["state"]
                label = "RUNNING" if state == "running" else state.upper()
                lines.append(
                    f"{label}  {call['name']}({call['arguments'][:100]})"
                )
        return Panel(
            Text("\n".join(lines), style="white"),
            title=Text("TOOL CALLS", style=f"bold {self.accent}"),
            border_style="#53627a",
            padding=(0, 1),
        )

    def render_response_panel(self, response=None, final=False, live=False):
        content = response if response is not None else self.response_text
        if not content:
            content = "Waiting for model response text."
        title = "RACER / DOER" if final else "LIVE RESPONSE"
        if live:
            content = self._live_preview(content, 400)
        subtitle = None
        if not final and self.response_agent:
            subtitle = Text(
                f"{self.response_agent} | {self.response_model}",
                style=self.muted,
            )
        return Panel(
            Markdown(content),
            title=Text(title, style=f"bold {self.highlight}"),
            subtitle=subtitle,
            border_style=self.highlight,
            padding=(1, 2),
        )

    def render_thinking_panel(self, live=False):
        thinking = self.thinking_text or "Waiting for model thinking text."
        if live:
            thinking = self._live_preview(thinking, 200)
        elif len(thinking) > 5000:
            thinking = "[Earlier thinking omitted]\n" + thinking[-5000:]
        trace = Text(thinking, style="white")
        subtitle = None
        if self.thinking_agent:
            subtitle = Text(
                f"{self.thinking_agent} | {self.thinking_model}",
                style=self.muted,
            )
        return Panel(
            trace,
            title=Text("MODEL THINKING", style=f"bold {self.highlight}"),
            subtitle=subtitle,
            border_style="#53627a",
            padding=(0, 1),
        )

    def _refresh_live(self):
        if self.live is not None:
            self.live.update(self.render_dashboard())

    def set_status(self, status, model_info=""):
        previous_agent = self.current_agent
        if previous_agent and previous_agent != status:
            previous_usage = self.agent_usage.get(previous_agent)
            if previous_usage and previous_usage["state"] == "RUNNING":
                previous_usage["state"] = "DONE"

        self.status = status
        self.model_info = model_info
        self.current_agent = status
        if model_info:
            self.thinking_agent = status
            self.thinking_model = model_info
            self.thinking_text = "Waiting for model thinking text."
            usage = self.agent_usage.setdefault(
                status,
                {
                    "model": model_info,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "requests": 0,
                    "reported_requests": 0,
                    "state": "IDLE",
                },
            )
            usage["model"] = model_info
            usage["state"] = "RUNNING"
        self._refresh_live()

    def print_status(self, status, model_info=""):
        self.set_status(status, model_info)
        if self.live is None:
            self.live = Live(
                self.render_dashboard(),
                console=self.console,
                refresh_per_second=8,
                transient=True,
            )
            self.live.start()

    def begin_request(self):
        self.agent_usage.clear()
        self.current_agent = None
        self.model_info = ""
        self.thinking_agent = ""
        self.thinking_model = ""
        self.thinking_text = ""
        self.response_agent = ""
        self.response_model = ""
        self.response_text = ""
        self.tool_calls.clear()

    def start_thinking(self, agent_name, model_info):
        self.thinking_agent = agent_name
        self.thinking_model = model_info
        self.thinking_text = "Waiting for model thinking text."
        self.response_agent = agent_name
        self.response_model = model_info
        self.response_text = "Waiting for model response text."
        self._refresh_live()

    def update_thinking(self, agent_name, model_info, text):
        self.thinking_agent = agent_name
        self.thinking_model = model_info
        self.thinking_text = text
        self._refresh_live()

    def update_response(self, agent_name, model_info, text):
        self.response_agent = agent_name
        self.response_model = model_info
        self.response_text = text
        self._refresh_live()

    def record_tool_call(self, name, arguments):
        self.tool_calls.append({
            "name": name,
            "arguments": arguments[:120],
            "state": "running",
        })
        self._refresh_live()
        return len(self.tool_calls) - 1

    def finish_tool_call(self, call_index, succeeded):
        if 0 <= call_index < len(self.tool_calls):
            self.tool_calls[call_index]["state"] = (
                "done" if succeeded else "failed"
            )
            self._refresh_live()

    def record_usage(self, agent_name, model_info, response):
        usage = self.agent_usage.setdefault(
            agent_name,
            {
                "model": model_info,
                "input_tokens": 0,
                "output_tokens": 0,
                "requests": 0,
                "reported_requests": 0,
                "state": "IDLE",
            },
        )
        usage["model"] = model_info
        usage["requests"] += 1

        prompt_tokens = getattr(response, "prompt_eval_count", None)
        output_tokens = getattr(response, "eval_count", None)
        if (
            isinstance(prompt_tokens, int)
            and not isinstance(prompt_tokens, bool)
            and isinstance(output_tokens, int)
            and not isinstance(output_tokens, bool)
        ):
            usage["input_tokens"] += prompt_tokens
            usage["output_tokens"] += output_tokens
            usage["reported_requests"] += 1

        usage["state"] = "RUNNING" if self.current_agent == agent_name else "DONE"
        self._refresh_live()

    def print_info(self, message):
        self.console.print(f"[{self.muted}]* {message} *[/{self.muted}]")

    def render_chat_list(self, chats, active_chat_id):
        table = Table(
            expand=True,
            show_header=True,
            header_style=f"bold {self.accent}",
            border_style="#53627a",
        )
        table.add_column("ACTIVE", width=6)
        table.add_column("ID", width=10)
        table.add_column("TITLE", ratio=4)
        table.add_column("MESSAGES", justify="right")
        table.add_column("UPDATED", width=20)
        for chat in sorted(
            chats,
            key=lambda item: item["updated_at"],
            reverse=True,
        ):
            table.add_row(
                "*" if chat["id"] == active_chat_id else "",
                chat["id"],
                chat["title"],
                str(len(chat["messages"])),
                chat["updated_at"].replace("T", " ")[:19],
            )
        self.console.print(Panel(table, title="SAVED CHATS", border_style=self.accent))

    @staticmethod
    def confirm_action(message):
        return Confirm.ask(message, default=False)

    def stop_live(self):
        if self.live is not None:
            self.live.stop()
            self.live = None

    def choose_prompt_option(self, question, choices):
        self.stop_live()
        choices = [str(choice) for choice in choices]
        selection_labels = [str(index) for index in range(1, len(choices) + 1)]
        selection_labels.extend(["C", "Y"])

        self.console.print(question)
        for index, choice in enumerate(choices, start=1):
            self.console.print(f"{index}) {choice}")
        self.console.print("C) Custom")
        self.console.print("Y) You decide")

        while True:
            selected = Prompt.ask(
                "Choose",
                choices=selection_labels,
                default="1",
                show_choices=False,
                case_sensitive=False,
            )
            normalized = selected.casefold()
            if normalized == "c":
                custom = Prompt.ask(
                    "Enter a custom value",
                    default="",
                    show_default=False,
                )
                if custom.strip():
                    return {"kind": "value", "value": custom.strip()}
                self.print_info("Custom value cannot be empty.")
                continue
            if normalized == "y":
                return {"kind": "you_decide"}
            return {
                "kind": "value",
                "value": choices[int(normalized) - 1],
            }

    def add_message(self, role, content):
        self.chat_history.append((role, content))

    @staticmethod
    def _run_speech_command(script, timeout, input_text=None):
        if sys.platform != "win32":
            raise RuntimeError("Built-in voice mode is currently available only on Windows.")

        powershell = shutil.which("powershell.exe")
        if powershell is None:
            raise RuntimeError("Windows PowerShell was not found on PATH.")

        try:
            result = subprocess.run(
                [
                    powershell,
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    script,
                ],
                input=input_text,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise RuntimeError("The Windows speech operation timed out.") from error
        except OSError as error:
            raise RuntimeError(f"Could not start Windows speech support: {error}") from error

        if result.returncode != 0:
            details = result.stderr.strip() or result.stdout.strip()
            raise RuntimeError(
                details or f"Windows speech support exited with code {result.returncode}."
            )
        return result.stdout.strip()

    @classmethod
    def _recognize_speech(cls):
        script = r"""
$ErrorActionPreference = 'Stop'
try {
    Add-Type -AssemblyName System.Speech
    $recognizer = New-Object System.Speech.Recognition.SpeechRecognitionEngine
    try {
        $recognizer.SetInputToDefaultAudioDevice()
        $recognizer.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar))
        $recognizer.InitialSilenceTimeout = [TimeSpan]::FromSeconds(10)
        $recognizer.BabbleTimeout = [TimeSpan]::FromSeconds(4)
        $result = $recognizer.Recognize()
        if ($null -ne $result -and -not [string]::IsNullOrWhiteSpace($result.Text)) {
            $bytes = [Text.Encoding]::UTF8.GetBytes($result.Text)
            [Console]::WriteLine([Convert]::ToBase64String($bytes))
        }
    } finally {
        $recognizer.Dispose()
    }
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
"""
        output = cls._run_speech_command(script, timeout=60)
        try:
            return base64.b64decode(output, validate=True).decode("utf-8").strip()
        except (ValueError, UnicodeDecodeError) as error:
            raise RuntimeError("Windows speech recognition returned an invalid transcript.") from error

    @classmethod
    def _speak_text(cls, text):
        encoded_text = base64.b64encode(text.encode("utf-8")).decode("ascii")
        script = r"""
$ErrorActionPreference = 'Stop'
try {
    Add-Type -AssemblyName System.Speech
    $encoded = [Console]::In.ReadLine()
    $bytes = [Convert]::FromBase64String($encoded)
    $text = [Text.Encoding]::UTF8.GetString($bytes)
    $speaker = New-Object System.Speech.Synthesis.SpeechSynthesizer
    try {
        $speaker.Speak($text)
    } finally {
        $speaker.Dispose()
    }
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
"""
        cls._run_speech_command(
            script,
            timeout=300,
            input_text=encoded_text + "\n",
        )

    def prompt(self):
        self.stop_live()
        if not self._voice_hint_shown:
            self.print_info(
                "Type /voice on for push-to-talk voice mode; type /voice off to return to text."
            )
            self._voice_hint_shown = True

        while True:
            prompt_label = f"[bold {self.accent}]>[/bold {self.accent}]"
            if self.voice_mode:
                prompt_label += " (Enter to talk, or type a message /voice off)"
            user_input = Prompt.ask(prompt_label, default="")
            command = user_input.strip().casefold()
            if command in {"/voice", "/voice toggle"}:
                self.voice_mode = not self.voice_mode
            elif command == "/voice on":
                self.voice_mode = True
            elif command == "/voice off":
                self.voice_mode = False
            elif command == "/voice help":
                self.print_info(
                    "Use /voice on or /voice off. In voice mode, press Enter to speak. "
                    "Windows speech support is required; audio stays local."
                )
                continue
            else:
                if user_input.strip():
                    return user_input
                if not self.voice_mode:
                    continue

                self.print_info("Listening... pause briefly when you finish speaking.")
                try:
                    transcript = self._recognize_speech()
                except RuntimeError as error:
                    self.voice_mode = False
                    self.print_info(f"Voice input failed; returning to text mode: {error}")
                    continue
                if not transcript:
                    self.print_info("No speech was recognized. Press Enter to try again.")
                    continue
                self.print_info(f"Heard: {transcript}")
                return transcript

            mode = "enabled" if self.voice_mode else "disabled"
            self.print_info(f"Voice mode {mode}.")

    def render_response(self, user_prompt, response, timings=None):
        if self.current_agent:
            usage = self.agent_usage.get(self.current_agent)
            if usage and usage["state"] == "RUNNING":
                usage["state"] = "DONE"
        if self.live is not None:
            self.live.stop()
            self.live = None

        self.console.print(Rule(style="#344156"))
        self.console.print(
            Panel(
                Text(user_prompt, style="bold"),
                title=Text("YOU", style=f"bold {self.accent}"),
                border_style="#53627a",
                padding=(0, 1),
            )
        )
        self.console.print(self.render_usage_panel())
        self.console.print(self.render_tool_calls_panel())
        result = Table.grid(expand=True, padding=(0, 1))
        result.add_column(ratio=5)
        result.add_column(ratio=2)
        result.add_row(
            self.render_response_panel(response, final=True),
            self.render_thinking_panel(),
        )
        self.console.print(result, crop=False)
        if timings:
            self.console.print(Text(timings, style=self.muted), justify="right")
        self.console.print(Rule(style="#344156"))
        if self.voice_mode and response.strip():
            try:
                self._speak_text(response)
            except RuntimeError as error:
                self.print_info(f"Could not read the response aloud: {error}")
