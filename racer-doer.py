import ollama
import ast
import csv
import ctypes
import difflib
import html.parser
import importlib.metadata
import ipaddress
import os
import time
import subprocess
import hashlib
import json
import inspect
import re
import tempfile
import platform
import shutil
import stat
import requests
import socket
import ssl
import sys
import urllib.parse
import uuid
import venv
from datetime import datetime
from pathlib import Path
from ui_handler import AgentUI

version = "v4.2.3-release"
ui = AgentUI(version)
ui.render_header()
tool_steps = {"pondering", "thinking", "evaluating", "reforming"}
registered_tools = {}
tool_activity = []
context_summary_threshold = 12
context_recent_message_count = 8
script_directory = Path(__file__).resolve().parent
content_directory = script_directory / "content"
artifacts_directory = script_directory / "artifacts"
chat_history_file = script_directory / "chats.json"
system_messages_file = script_directory / "system_messages.json"

def load_system_messages():
    """Load and validate reusable system-message templates."""
    try:
        prompts = json.loads(system_messages_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(
            f"Could not load system-message templates from {system_messages_file}: {error}"
        ) from error
    if not isinstance(prompts, dict):
        raise ValueError(f"System-message templates in {system_messages_file} must be a JSON object.")

    required_prompts = {
        "assistant_identity",
        "context_summarization",
        "context_summary_prefix",
        "prompt_rewrite",
        "role_assessment",
        "pondering",
        "tool_guidance",
        "tool_call_limit",
        "malformed_tool_call",
        "unsaved_artifact_feedback",
        "evaluation",
        "reforming",
    }
    missing_prompts = required_prompts - prompts.keys()
    invalid_prompts = {
        name for name in required_prompts
        if name in prompts and not isinstance(prompts[name], str)
    }
    if missing_prompts or invalid_prompts:
        details = []
        if missing_prompts:
            details.append(f"missing keys: {', '.join(sorted(missing_prompts))}")
        if invalid_prompts:
            details.append(f"non-string values: {', '.join(sorted(invalid_prompts))}")
        raise ValueError(
            f"Invalid system-message templates in {system_messages_file}: {'; '.join(details)}"
        )
    return prompts


def parse_prompt_choice_request(rewritten_prompt):
    """Parse a model-generated prompt-choice request, or return None for plain text."""
    stripped = rewritten_prompt.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[0].strip().casefold().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        stripped = "\n".join(lines).strip()

    if not stripped.startswith("{") or not stripped.endswith("}"):
        return None

    try:
        request = json.loads(stripped)
    except json.JSONDecodeError:
        try:
            request = ast.literal_eval(stripped)
        except (SyntaxError, ValueError) as error:
            raise ValueError("choice request is not valid JSON") from error

    if not isinstance(request, dict):
        raise ValueError("choice request must be a JSON object")

    required_keys = {"question", "choices", "prompt", "you_decide_prompt"}
    if set(request) != required_keys:
        raise ValueError(
            "choice request must contain question, choices, prompt, and you_decide_prompt"
        )

    question = request["question"]
    prompt_template = request["prompt"]
    you_decide_prompt = request["you_decide_prompt"]
    choices = request["choices"]

    if not isinstance(question, str) or not question.strip():
        raise ValueError("choice request question must be non-empty text")
    if not isinstance(prompt_template, str) or not prompt_template.strip():
        raise ValueError("choice request prompt must be non-empty text")
    if not isinstance(you_decide_prompt, str) or not you_decide_prompt.strip():
        raise ValueError("choice request you_decide_prompt must be non-empty text")
    if not isinstance(choices, list) or not 2 <= len(choices) <= 5:
        raise ValueError("choice request choices must contain 2 to 5 values")

    normalized_choices = []
    for choice in choices:
        if isinstance(choice, bool) or not isinstance(choice, (str, int, float)):
            raise ValueError("choice request choices must be text or numbers")
        normalized = str(choice).strip()
        if not normalized:
            raise ValueError("choice request choices cannot be empty")
        if normalized.casefold() in {"custom", "you decide"}:
            raise ValueError("choice request choices cannot use reserved app options")
        normalized_choices.append(normalized)

    if len(set(normalized_choices)) != len(normalized_choices):
        raise ValueError("choice request choices must be unique")
    if prompt_template.count("{choice}") != 1 or "{{choice}}" in prompt_template:
        raise ValueError("choice request prompt must contain one {choice} placeholder")
    if "{choice}" in you_decide_prompt:
        raise ValueError("you_decide_prompt must be a complete prompt")

    try:
        prompt_template.format(choice="test")
    except (AttributeError, IndexError, KeyError, ValueError) as error:
        raise ValueError("choice request prompt is an invalid template") from error

    return {
        "question": question.strip(),
        "choices": normalized_choices,
        "prompt": prompt_template,
        "you_decide_prompt": you_decide_prompt.strip(),
    }


def resolve_prompt_choice_request(choice_request, selection):
    """Apply a UI choice selection to a parsed prompt-choice request."""
    if not isinstance(selection, dict):
        raise ValueError("choice selection must be an object")

    kind = selection.get("kind")
    if kind == "you_decide":
        return choice_request["you_decide_prompt"]
    if kind != "value":
        raise ValueError("choice selection has an unknown kind")

    value = selection.get("value")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("choice selection value must be non-empty text")
    return choice_request["prompt"].format(choice=value.strip())


def build_essay_page_choice_request(rewritten_prompt):
    """Create a page-count choice request for a plain essay prompt."""
    prompt = rewritten_prompt.strip()
    if not re.search(r"\bessay\b", prompt, re.IGNORECASE):
        return None

    explicit_length = (
        r"\b(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|"
        r"eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|"
        r"eighteen|nineteen|twenty)\s*(?:-?\s*)(?:page|pages|word|words)\b"
    )
    if re.search(explicit_length, prompt, re.IGNORECASE):
        return None

    prompt = prompt.rstrip()
    return {
        "question": "How many pages should the essay be?",
        "choices": ["1 page", "2 pages", "3 pages"],
        "prompt": f"{prompt} The essay should be {{choice}} long.",
        "you_decide_prompt": f"{prompt} Choose an appropriate page count.",
    }


def _empty_chat_store():
    return {"active_chat_id": None, "chats": []}


def _clean_chat_messages(saved_messages):
    if not isinstance(saved_messages, list) or any(
        not isinstance(message, dict)
        or message.get("role") not in {"user", "assistant", "system"}
        or not isinstance(message.get("content"), str)
        for message in saved_messages
    ):
        return None
    return [
        {"role": message["role"], "content": message["content"]}
        for message in saved_messages
        if message["role"] in {"user", "assistant"}
    ]


def _chat_title_from_messages(chat_messages, fallback="New chat"):
    first_user_message = next(
        (
            message["content"].strip()
            for message in chat_messages
            if message.get("role") == "user" and message.get("content", "").strip()
        ),
        "",
    )
    title = " ".join(first_user_message.split()) or fallback
    return title[:77].rstrip() + "..." if len(title) > 80 else title


def _new_chat_record(title="New chat", existing_chats=()):
    existing_ids = {chat["id"] for chat in existing_chats}
    chat_id = uuid.uuid4().hex[:8]
    while chat_id in existing_ids:
        chat_id = uuid.uuid4().hex[:8]
    timestamp = datetime.now().astimezone().isoformat()
    return {
        "id": chat_id,
        "title": title.strip()[:100] or "New chat",
        "created_at": timestamp,
        "updated_at": timestamp,
        "messages": [],
        "context_summary": "",
    }


def _save_chat_store(state):
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=script_directory,
            prefix="chats-",
            suffix=".tmp",
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            json.dump(state, temporary_file, ensure_ascii=False, indent=2)
            temporary_file.write("\n")
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        os.replace(temporary_path, chat_history_file)
    except OSError as error:
        raise RuntimeError(
            f"Could not save chat manager data to {chat_history_file}: {error}"
        ) from error
    finally:
        if temporary_path is not None and temporary_path.exists():
            try:
                temporary_path.unlink()
            except OSError as error:
                ui.print_info(
                    f"Could not remove temporary chat file {temporary_path}: {error}"
                )


def load_chat_history():
    """Load chats, migrating the previous single-conversation file if needed."""
    needs_save = False
    if not chat_history_file.exists():
        state = _empty_chat_store()
        needs_save = True
    else:
        try:
            saved_state = json.loads(chat_history_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as error:
            state = recover_corrupt_chat_history(error)
            needs_save = True
        except OSError as error:
            raise RuntimeError(
                f"Could not load chat history from {chat_history_file}: {error}"
            ) from error
        else:
            if not isinstance(saved_state, dict):
                state = recover_corrupt_chat_history("expected a JSON object")
                needs_save = True
            elif "chats" not in saved_state:
                legacy_messages = _clean_chat_messages(saved_state.get("messages", []))
                summary = saved_state.get("context_summary", "")
                if legacy_messages is None or not isinstance(summary, str):
                    state = recover_corrupt_chat_history("invalid legacy chat structure")
                else:
                    fallback = "Recovered chat" if legacy_messages or summary else "New chat"
                    chat = _new_chat_record(
                        _chat_title_from_messages(legacy_messages, fallback)
                    )
                    chat["messages"] = legacy_messages
                    chat["context_summary"] = summary
                    state = {
                        "active_chat_id": chat["id"],
                        "chats": [chat],
                    }
                needs_save = True
            else:
                saved_chats = saved_state.get("chats")
                state = _empty_chat_store()
                if not isinstance(saved_chats, list):
                    state = recover_corrupt_chat_history("invalid chat list")
                    needs_save = True
                else:
                    seen_ids = set()
                    valid_chats = []
                    for saved_chat in saved_chats:
                        if not isinstance(saved_chat, dict):
                            valid_chats = None
                            break
                        chat_id = saved_chat.get("id")
                        title = saved_chat.get("title")
                        created_at = saved_chat.get("created_at")
                        updated_at = saved_chat.get("updated_at")
                        chat_messages = _clean_chat_messages(saved_chat.get("messages"))
                        summary = saved_chat.get("context_summary")
                        if (
                            not isinstance(chat_id, str)
                            or not chat_id
                            or chat_id in seen_ids
                            or not isinstance(title, str)
                            or not isinstance(created_at, str)
                            or not isinstance(updated_at, str)
                            or chat_messages is None
                            or not isinstance(summary, str)
                        ):
                            valid_chats = None
                            break
                        seen_ids.add(chat_id)
                        valid_chats.append({
                            "id": chat_id,
                            "title": title,
                            "created_at": created_at,
                            "updated_at": updated_at,
                            "messages": chat_messages,
                            "context_summary": summary,
                        })
                    if valid_chats is None:
                        state = recover_corrupt_chat_history("invalid chat entry")
                        needs_save = True
                    else:
                        state["chats"] = valid_chats
                        active_id = saved_state.get("active_chat_id")
                        if not any(chat["id"] == active_id for chat in valid_chats):
                            active_id = max(
                                valid_chats,
                                key=lambda chat: chat["updated_at"],
                                default=None,
                            )
                            active_id = active_id["id"] if active_id else None
                            needs_save = True
                        state["active_chat_id"] = active_id

    if not state["chats"]:
        chat = _new_chat_record()
        state["chats"].append(chat)
        state["active_chat_id"] = chat["id"]
        needs_save = True
    if needs_save:
        _save_chat_store(state)

    active_chat = next(
        chat for chat in state["chats"]
        if chat["id"] == state["active_chat_id"]
    )
    return state, list(active_chat["messages"]), active_chat["context_summary"]


def save_chat_history(chat_messages, summary):
    """Persist the active conversation into the multi-chat store."""
    active_chat = next(
        (
            chat for chat in chat_store["chats"]
            if chat["id"] == chat_store["active_chat_id"]
        ),
        None,
    )
    if active_chat is None:
        raise RuntimeError("Cannot save conversation: no active chat is selected.")

    cleaned_messages = _clean_chat_messages(chat_messages)
    if cleaned_messages is None or not isinstance(summary, str):
        raise ValueError("Cannot save conversation: invalid messages or summary.")
    if active_chat["title"] == "New chat" and not active_chat["messages"]:
        active_chat["title"] = _chat_title_from_messages(cleaned_messages)
    active_chat["messages"] = cleaned_messages
    active_chat["context_summary"] = summary
    active_chat["updated_at"] = datetime.now().astimezone().isoformat()
    _save_chat_store(chat_store)

def recover_corrupt_chat_history(reason):
    """Preserve an invalid history file, then start with a clean chat store."""
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup_file = chat_history_file.with_name(
        f"{chat_history_file.stem}.corrupt-{timestamp}{chat_history_file.suffix}"
    )
    try:
        chat_history_file.replace(backup_file)
    except OSError as error:
        raise RuntimeError(
            f"Chat history at {chat_history_file} is invalid ({reason}) and could not be "
            f"preserved at {backup_file}: {error}"
        ) from error

    ui.print_info(
        f"Chat history was invalid ({reason}); preserved the original at "
        f"{backup_file} and starting a fresh chat list."
    )
    return _empty_chat_store()


def _match_chat_id(chat_id):
    matches = [
        chat for chat in chat_store["chats"]
        if chat["id"] == chat_id or chat["id"].startswith(chat_id)
    ]
    if not matches:
        return None, f"No chat matches id {chat_id!r}."
    if len(matches) > 1:
        return None, f"Chat id {chat_id!r} is ambiguous; use the full id."
    return matches[0], ""


def handle_chat_command(user_input):
    """Run a local chat-manager command instead of sending it to the model."""
    global messages, context_summary

    command, _, arguments = user_input.strip().partition(" ")
    command = command.casefold()
    if command not in {"/help", "/chats", "/new", "/switch", "/rename", "/delete"}:
        return False

    if command == "/help":
        ui.print_info(
            "Chat commands: /chats, /new [title], /switch <id>, "
            "/rename <id> <title>, /delete <id>."
        )
        return True
    if command == "/chats":
        ui.render_chat_list(chat_store["chats"], chat_store["active_chat_id"])
        return True
    if command == "/new":
        save_chat_history(messages, context_summary)
        chat = _new_chat_record(arguments.strip() or "New chat", chat_store["chats"])
        chat_store["chats"].append(chat)
        chat_store["active_chat_id"] = chat["id"]
        messages = []
        context_summary = ""
        _save_chat_store(chat_store)
        ui.print_info(f"Started chat {chat['id']}: {chat['title']}")
        return True

    if command in {"/switch", "/delete"}:
        chat_id = arguments.strip()
        if not chat_id:
            ui.print_info(f"Usage: {command} <chat-id>. Use /chats to see ids.")
            return True
        chat, error = _match_chat_id(chat_id)
        if chat is None:
            ui.print_info(error)
            return True
        if command == "/switch":
            save_chat_history(messages, context_summary)
            chat_store["active_chat_id"] = chat["id"]
            messages = list(chat["messages"])
            context_summary = chat["context_summary"]
            _save_chat_store(chat_store)
            ui.print_info(f"Switched to chat {chat['id']}: {chat['title']}")
            return True

        if not ui.confirm_action(
            f"Delete chat {chat['id']} ({chat['title']}) and its saved history?"
        ):
            ui.print_info("Chat deletion cancelled.")
            return True
        deleting_active = chat["id"] == chat_store["active_chat_id"]
        if deleting_active:
            save_chat_history(messages, context_summary)
        chat_store["chats"] = [
            item for item in chat_store["chats"] if item["id"] != chat["id"]
        ]
        if deleting_active:
            if not chat_store["chats"]:
                replacement = _new_chat_record()
                chat_store["chats"].append(replacement)
            replacement = max(
                chat_store["chats"],
                key=lambda item: item["updated_at"],
            )
            chat_store["active_chat_id"] = replacement["id"]
            messages = list(replacement["messages"])
            context_summary = replacement["context_summary"]
        _save_chat_store(chat_store)
        ui.print_info(f"Deleted chat {chat['id']}.")
        return True

    if command == "/rename":
        parts = arguments.strip().split(maxsplit=1)
        if len(parts) != 2 or not parts[1].strip():
            ui.print_info("Usage: /rename <chat-id> <new title>.")
            return True
        chat, error = _match_chat_id(parts[0])
        if chat is None:
            ui.print_info(error)
            return True
        title = parts[1].strip()
        if len(title) > 100:
            ui.print_info("Chat titles must be 100 characters or fewer.")
            return True
        chat["title"] = title
        chat["updated_at"] = datetime.now().astimezone().isoformat()
        _save_chat_store(chat_store)
        ui.print_info(f"Renamed chat {chat['id']} to {title}.")
        return True

    return False


def requires_saved_artifact(user_task, candidate_response):
    """Determine whether a task requires a code artifact to be saved."""
    task = user_task.casefold()
    if any(
        phrase in task
        for phrase in ("do not save", "don't save", "without saving", "no need to save")
    ):
        return False
    words = set(re.findall(r"[a-z0-9]+", task))
    if "save" in words or "saving" in words:
        return True
    if words & {"example", "snippet"}:
        return False

    creation_verbs = {
        "create", "build", "make", "develop", "implement", "design",
        "write", "generate", "construct", "produce",
    }
    artifact_terms = {
        "app", "application", "program", "script", "calculator", "website",
        "game", "tool", "project", "code", "software",
    }
    return bool(words & creation_verbs) and (
        bool(words & artifact_terms) or "```" in candidate_response
    )

def has_verified_saved_artifact(activity):
    """Require a successful write_file and a successful existence check for its path."""
    written_paths = {
        entry.get("file_path")
        for entry in activity
        if entry.get("tool") == "write_file"
        and entry.get("succeeded")
        and isinstance(entry.get("file_path"), str)
        and entry["file_path"]
    }
    return any(
        entry.get("tool") == "file_exists"
        and entry.get("succeeded")
        and entry.get("result") == "True"
        and entry.get("path") in written_paths
        for entry in activity
    )

system_messages = load_system_messages()
chat_store, messages, context_summary = load_chat_history()
ui.print_info(
    "Chat manager: /help, /chats, /new [title], /switch <id>, "
    "/rename <id> <title>, /delete <id>."
)


def summarize_context(history, previous_summary):
    """Summarize older conversation messages while preserving recent turns."""
    if len(history) < context_summary_threshold:
        return previous_summary, history

    older_messages = history[:-context_recent_message_count]
    prompt = system_messages["context_summarization"].format(
        previous_summary=previous_summary or "(none)",
        older_messages=json.dumps(older_messages, ensure_ascii=False),
    )
    try:
        model = "gemma4:e4b"
        ui.print_status("Summarizing", model)
        response = generate_with_trace("Summarizing", model, prompt=prompt)
        summary = response.response.strip()
    except Exception as error:
        ui.print_info(f"Context summarization failed; keeping full history: {error}")
        return previous_summary, history
    if not summary:
        ui.print_info("Context summarization returned no summary; keeping full history.")
        return previous_summary, history

    ui.print_info("Summarized older conversation context.")
    return summary, history[-context_recent_message_count:]


def getrequest(url, params=None, headers=None):
    """Perform an HTTP GET request and return the response text."""
    try:
        response = requests.get(url, params=params, headers=headers, timeout=10)
        response.raise_for_status()
        return response.text
    except requests.RequestException as e:
        return f"Error performing GET request: {str(e)}"


def postrequest(url, data=None, json_data=None, headers=None):
    """Perform an HTTP POST request and return the response text."""
    try:
        response = requests.post(url, data=data, json=json_data, headers=headers, timeout=10)
        response.raise_for_status()
        return response.text
    except requests.RequestException as e:
        return f"Error performing POST request: {str(e)}"

def generate_with_trace(agent_name, model, **arguments):
    """Stream Ollama's separate thinking and response fields into the UI."""
    ui.start_thinking(agent_name, model)
    thinking_parts = []
    response_parts = []
    final_chunk = None
    for chunk in ollama.generate(
        model=model,
        think=True,
        stream=True,
        **arguments,
    ):
        final_chunk = chunk
        if chunk.thinking:
            thinking_parts.append(chunk.thinking)
            ui.update_thinking(agent_name, model, "".join(thinking_parts))
        if chunk.response:
            response_parts.append(chunk.response)
            ui.update_response(agent_name, model, "".join(response_parts))

    if final_chunk is None:
        raise RuntimeError(f"Ollama returned no response chunks for {model}.")

    thinking = "".join(thinking_parts)
    ui.update_thinking(
        agent_name,
        model,
        thinking or "This model returned no separate thinking text.",
    )
    response = final_chunk.model_copy(update={
        "thinking": thinking,
        "response": "".join(response_parts),
    })
    ui.record_usage(agent_name, model, response)
    return response


def generate(prompt, model="gemma4:e2b"):
    """Generate a response with the model's streamed thinking trace. Only use for subagents, not for main tasks."""
    return generate_with_trace(
        f"Tool generate ({model})",
        model,
        prompt=prompt,
    )


def chat_with_trace(model, chat_messages, agent_name, tools=None):
    """Stream a chat response while preserving its final answer and tool calls."""
    ui.start_thinking(agent_name, model)
    thinking_parts = []
    content_parts = []
    final_chunk = None
    tool_calls = None
    for chunk in ollama.chat(
        model=model,
        messages=chat_messages,
        tools=tools,
        think=True,
        stream=True,
    ):
        final_chunk = chunk
        if chunk.message.thinking:
            thinking_parts.append(chunk.message.thinking)
            ui.update_thinking(agent_name, model, "".join(thinking_parts))
        if chunk.message.content:
            content_parts.append(chunk.message.content)
            ui.update_response(agent_name, model, "".join(content_parts))
        if chunk.message.tool_calls:
            tool_calls = chunk.message.tool_calls

    if final_chunk is None:
        raise RuntimeError(f"Ollama returned no response chunks for {model}.")

    thinking = "".join(thinking_parts)
    ui.update_thinking(
        agent_name,
        model,
        thinking or "This model returned no separate thinking text.",
    )
    message_updates = {
        "thinking": thinking,
        "content": "".join(content_parts),
    }
    if tool_calls is not None:
        message_updates["tool_calls"] = tool_calls
    message = final_chunk.message.model_copy(update=message_updates)
    response = final_chunk.model_copy(update={"message": message})
    ui.record_usage(agent_name, model, response)
    return response

    

def terminalCommand(command):
    """Run a Windows shell command, such as a test or build.

    Do not use this to create or edit file contents; use the file tools instead.
    """
    try:
        result = subprocess.run(
            command,
            shell=True,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
        )
        return result.stdout.decode().strip()
    except subprocess.CalledProcessError as e:
        return f"Error executing command: {e.stderr.decode().strip()}"
    except subprocess.TimeoutExpired:
        return "Error executing command: timed out after 60 seconds."

def sha256_hash(input_string):
    """Return the SHA-256 hash of the input string."""
    return hashlib.sha256(input_string.encode()).hexdigest()

def _resolve_artifact_path(file_path):
    """Resolve generated output paths inside the app's artifacts directory."""
    candidate = Path(file_path).expanduser()
    artifact_root = artifacts_directory.resolve()
    if candidate.is_absolute():
        try:
            candidate = candidate.resolve().relative_to(artifact_root)
        except ValueError as error:
            raise ValueError(
                f"Output files must be saved inside {artifact_root}; "
                "pass a filename or a path beneath artifacts."
            ) from error
    elif candidate.parts and candidate.parts[0].casefold() == "artifacts":
        candidate = Path(*candidate.parts[1:])
    if not candidate.parts or candidate == Path("."):
        raise ValueError("A filename inside artifacts is required.")
    target = (artifact_root / candidate).resolve()
    try:
        target.relative_to(artifact_root)
    except ValueError as error:
        raise ValueError("Output paths must remain inside the artifacts directory.") from error
    return target

def read_file(file_path):
    """Read the contents of a file and return it as a string."""
    try:
        with open(file_path, 'r') as file:
            return file.read()
    except Exception as e:
        return f"Error reading file: {str(e)}"

def write_file(file_path, content):
    """Create or replace an output file beneath the app's artifacts directory.

    Requires both file_path (the destination path) and content. Prefer this over
    terminalCommand for writing files.
    """
    try:
        target = _resolve_artifact_path(file_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('w', encoding="utf-8") as file:
            file.write(content)
        return f"Successfully wrote to {target}"
    except (OSError, ValueError) as e:
        return f"Error writing to file: {str(e)}"

def run_python_code(code):
    """Execute Python code and return the output."""
    try:
        exec_globals = {}
        exec(code, exec_globals)
        return exec_globals.get('result', 'Code executed successfully, but no result returned.')
    except Exception as e:
        return f"Error executing code: {str(e)}"

def list_directory(path="."):
    """List the contents of a directory."""
    try:
        return os.listdir(path)
    except Exception as e:
        return f"Error listing directory: {str(e)}"

def find_files(pattern, directory="."):
    """Find files recursively by filename pattern."""
    try:
        root = Path(directory)
        if not root.is_dir():
            return f"Error finding files: {directory} is not a directory."
        return sorted(str(path) for path in root.rglob(pattern) if path.is_file())
    except (OSError, ValueError) as e:
        return f"Error finding files: {str(e)}"

def search_file_contents(query, directory=".", file_pattern="*"):
    """Search matching files recursively for lines containing a query."""
    try:
        if not query:
            return "Error searching files: query must not be empty."
        root = Path(directory)
        if not root.is_dir():
            return f"Error searching files: {directory} is not a directory."
        matches = []
        errors = []
        for path in root.rglob(file_pattern):
            if not path.is_file():
                continue
            try:
                with path.open("r", encoding="utf-8") as file:
                    for line_number, line in enumerate(file, start=1):
                        if query in line:
                            matches.append(f"{path}:{line_number}:{line.rstrip()}")
            except (OSError, UnicodeError) as e:
                errors.append(f"{path}: {e}")
        if errors:
            return {"matches": matches, "errors": errors}
        return matches
    except (OSError, ValueError) as e:
        return f"Error searching files: {str(e)}"

def file_exists(path):
    """Check whether a file or directory exists."""
    return os.path.exists(path)

def get_file_info(path):
    """Return basic information about a file or directory."""
    try:
        file_stat = os.stat(path)
        return {
            "type": "directory" if stat.S_ISDIR(file_stat.st_mode) else "file",
            "size_bytes": file_stat.st_size,
            "modified_time": datetime.fromtimestamp(file_stat.st_mtime).astimezone().isoformat(),
        }
    except OSError as e:
        return f"Error getting file info: {str(e)}"

def create_directory(path):
    """Create a directory and any missing parent directories."""
    try:
        os.makedirs(path, exist_ok=True)
        return f"Successfully created directory {path}"
    except OSError as e:
        return f"Error creating directory: {str(e)}"

def append_file(path, content):
    """Append text to an output file beneath the app's artifacts directory."""
    try:
        target = _resolve_artifact_path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as file:
            file.write(content)
        return f"Successfully appended to {target}"
    except (OSError, ValueError) as e:
        return f"Error appending to file: {str(e)}"

def copy_file(source, destination):
    """Copy a file into artifacts without overwriting an existing destination."""
    destination_created = False
    try:
        destination = _resolve_artifact_path(destination)
        with open(source, "rb") as source_file:
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination_fd = os.open(
                str(destination),
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o666,
            )
            destination_created = True
            with os.fdopen(destination_fd, "wb") as destination_file:
                shutil.copyfileobj(source_file, destination_file)
        return f"Successfully copied {source} to {destination}"
    except (OSError, ValueError) as e:
        if destination_created:
            try:
                os.remove(destination)
            except OSError as cleanup_error:
                return (
                    f"Error copying file: {str(e)}. "
                    f"Could not remove partial destination: {str(cleanup_error)}"
                )
        return f"Error copying file: {str(e)}"

def git_status(path="."):
    """Return concise Git repository status."""
    try:
        result = subprocess.run(
            ["git", "-C", path, "status", "--short", "--branch"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        return result.stdout.strip()
    except (OSError, subprocess.CalledProcessError) as e:
        error = e.stderr.strip() if isinstance(e, subprocess.CalledProcessError) else str(e)
        return f"Error getting Git status: {error}"

def git_diff(path="."):
    """Return the unstaged Git diff for a repository."""
    try:
        subprocess.run(
            ["git", "-C", path, "rev-parse", "--show-toplevel"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        result = subprocess.run(
            ["git", "-C", path, "diff", "--"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        return result.stdout
    except (OSError, subprocess.CalledProcessError) as e:
        error = e.stderr.strip() if isinstance(e, subprocess.CalledProcessError) else str(e)
        return f"Error getting Git diff: {error}"

def get_python_version():
    """Return the version of the active Python interpreter."""
    return platform.python_version()

def _project_files(directory: str, max_files: int = 5000, max_depth: int = 12):
    """Return bounded project files while skipping common generated directories."""
    root = Path(directory).expanduser().resolve()
    if not root.exists():
        raise FileNotFoundError(f"Project directory does not exist: {directory}")
    if not root.is_dir():
        raise NotADirectoryError(f"Project path is not a directory: {directory}")

    ignored_directories = {
        ".git", ".hg", ".svn", ".venv", "venv", "node_modules",
        "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
        ".tox", "dist", "build", "site-packages",
    }
    files = []
    walk_errors = []
    truncated = False

    for current, directories, filenames in os.walk(
        root,
        topdown=True,
        onerror=walk_errors.append,
        followlinks=False,
    ):
        current_path = Path(current)
        depth = len(current_path.relative_to(root).parts)
        directories[:] = sorted(
            name for name in directories
            if name.casefold() not in ignored_directories
            and not (current_path / name).is_symlink()
        )
        if depth >= max_depth and directories:
            directories.clear()
            truncated = True

        for filename in sorted(filenames):
            file_path = current_path / filename
            if file_path.is_symlink():
                continue
            if len(files) >= max_files:
                truncated = True
                break
            files.append(file_path)
        if truncated and len(files) >= max_files:
            break

    if walk_errors:
        raise OSError(f"Could not scan project directory {root}: {walk_errors[0]}")
    return root, files, truncated


def inspect_python_file(file_path: str) -> dict[str, object]:
    """Summarize Python declarations and imports without executing the file."""
    path = Path(file_path).expanduser()
    try:
        source = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as error:
        return {"error": f"Could not read {file_path}: {error}"}

    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as error:
        return {
            "file": str(path),
            "syntax_error": error.msg,
            "line": error.lineno,
            "column": error.offset,
        }

    declarations = []
    imports = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            declarations.append({
                "kind": (
                    "class" if isinstance(node, ast.ClassDef)
                    else "async function" if isinstance(node, ast.AsyncFunctionDef)
                    else "function"
                ),
                "name": node.name,
                "line": node.lineno,
            })
        elif isinstance(node, ast.Import):
            imports.extend({
                "module": alias.name,
                "line": node.lineno,
            } for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.append({
                "module": "." * node.level + (node.module or ""),
                "names": [alias.name for alias in node.names],
                "line": node.lineno,
            })

    return {
        "file": str(path),
        "functions_and_classes": sorted(
            declarations,
            key=lambda item: (item["line"], item["name"]),
        ),
        "imports": sorted(imports, key=lambda item: (item["line"], item["module"])),
    }


def analyze_dependencies(directory: str = ".") -> dict[str, object] | str:
    """Compare project imports with standard-library, local, and installed modules."""
    try:
        root, python_files, truncated = _project_files(directory)
    except OSError as error:
        return f"Error analyzing dependencies: {error}"

    imported_modules = set()
    syntax_errors = []
    read_errors = []
    for path in python_files:
        if path.suffix.casefold() != ".py":
            continue
        try:
            source = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as error:
            read_errors.append({"file": str(path), "error": str(error)})
            continue
        try:
            tree = ast.parse(source, filename=str(path))
        except SyntaxError as error:
            syntax_errors.append({
                "file": str(path),
                "error": error.msg,
                "line": error.lineno,
            })
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_modules.update(alias.name.split(".", 1)[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported_modules.add(node.module.split(".", 1)[0])

    distributions = importlib.metadata.packages_distributions()
    distribution_by_module = {
        module.casefold(): names for module, names in distributions.items()
    }
    standard_library = sys.stdlib_module_names | set(sys.builtin_module_names)
    dependencies = []
    missing_modules = []
    for module in sorted(imported_modules, key=str.casefold):
        local_path = root.joinpath(*module.split("."))
        if (
            module in standard_library
            or module.casefold() in {"__future__", "builtins"}
        ):
            status = "standard library"
            package_names = []
        elif (
            local_path.with_suffix(".py").is_file()
            or (local_path / "__init__.py").is_file()
            or local_path.is_dir()
        ):
            status = "local project module"
            package_names = []
        else:
            package_names = distribution_by_module.get(module.casefold(), [])
            status = "installed" if package_names else "missing"
            if not package_names:
                missing_modules.append(module)
        dependencies.append({
            "module": module,
            "status": status,
            "distributions": package_names,
        })

    return {
        "project": str(root),
        "python_files_scanned": sum(path.suffix.casefold() == ".py" for path in python_files),
        "dependencies": dependencies,
        "missing_modules": missing_modules,
        "syntax_errors": syntax_errors,
        "read_errors": read_errors,
        "truncated": truncated,
    }


def check_syntax(file_path: str) -> dict[str, object]:
    """Compile-check Python syntax in memory without executing or writing bytecode."""
    path = Path(file_path).expanduser()
    try:
        source = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as error:
        return {"file": str(path), "valid": False, "error": str(error)}

    try:
        compile(source, str(path), "exec", dont_inherit=True)
    except SyntaxError as error:
        return {
            "file": str(path),
            "valid": False,
            "error": error.msg,
            "line": error.lineno,
            "column": error.offset,
            "source": error.text.rstrip() if error.text else None,
        }
    except ValueError as error:
        return {"file": str(path), "valid": False, "error": str(error)}
    return {"file": str(path), "valid": True}


def project_map(directory: str = ".") -> str:
    """List a bounded, read-only tree of project files and directories."""
    try:
        root, files, truncated = _project_files(directory)
    except OSError as error:
        return f"Error mapping project: {error}"

    entries = {}
    for path in files:
        relative = path.relative_to(root)
        for depth in range(1, len(relative.parts)):
            entries[Path(*relative.parts[:depth])] = True
        entries[relative] = False

    lines = [f"{root.name or root}/"]
    for relative in sorted(entries, key=lambda path: tuple(part.casefold() for part in path.parts)):
        is_directory = entries[relative]
        indent = "  " * (len(relative.parts) - 1)
        suffix = "/" if is_directory else ""
        lines.append(f"{indent}{relative.name}{suffix}")
    if truncated:
        lines.append("... project listing truncated by scan limits")
    return "\n".join(lines)


def entrypoint_finder(directory: str = ".") -> dict[str, object] | str:
    """Find likely Python entry points by filename and main-guard patterns."""
    try:
        root, files, truncated = _project_files(directory)
    except OSError as error:
        return f"Error finding entry points: {error}"

    priorities = {
        "__main__.py": 0,
        "main.py": 1,
        "app.py": 2,
        "run.py": 3,
        "manage.py": 4,
        "cli.py": 5,
    }
    candidates = []
    scan_errors = []
    for path in files:
        if path.suffix.casefold() != ".py":
            continue
        name = path.name.casefold()
        has_main_function = False
        has_main_guard = False
        try:
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        except (OSError, UnicodeError, SyntaxError) as error:
            tree = None
            scan_errors.append({"file": str(path.relative_to(root)), "error": str(error)})
        if tree is not None:
            has_main_function = any(
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == "main"
                for node in ast.walk(tree)
            )
            has_main_guard = any(
                isinstance(node, ast.If)
                and isinstance(node.test, ast.Compare)
                and isinstance(node.test.left, ast.Name)
                and node.test.left.id == "__name__"
                and any(
                    isinstance(value, ast.Constant) and value.value == "__main__"
                    for value in node.test.comparators
                )
                for node in ast.walk(tree)
            )
        if name in priorities or has_main_function or has_main_guard:
            candidates.append({
                "file": str(path.relative_to(root)),
                "filename_priority": priorities.get(name, len(priorities)),
                "has_main_function": has_main_function,
                "has_main_guard": has_main_guard,
            })

    candidates.sort(key=lambda item: (
        item["filename_priority"],
        not item["has_main_guard"],
        item["file"].casefold(),
    ))
    return {
        "project": str(root),
        "candidates": candidates,
        "scan_errors": scan_errors,
        "truncated": truncated,
    }


def config_inspector(directory: str = ".") -> dict[str, object] | str:
    """Identify common configuration files without reading their contents."""
    try:
        root, files, truncated = _project_files(directory)
    except OSError as error:
        return f"Error inspecting project configuration: {error}"

    exact_names = {
        ".env", ".env.example", ".env.template", "pyproject.toml",
        "requirements.txt", "setup.py", "setup.cfg", "pipfile",
        "pipfile.lock", "poetry.lock", "uv.lock", "tox.ini", "pytest.ini",
        "mypy.ini", "ruff.toml", ".ruff.toml", ".python-version",
        "dockerfile", "makefile", "package.json", "tsconfig.json",
    }
    configs = []
    for path in files:
        name = path.name.casefold()
        if (
            name in exact_names
            or (name.startswith("requirements") and name.endswith(".txt"))
            or (name.startswith(".env.") and name != ".env.")
            or name.startswith("docker-compose.")
        ):
            configs.append({
                "file": str(path.relative_to(root)),
                "contents_read": False,
            })
    return {
        "project": str(root),
        "configuration_files": configs,
        "truncated": truncated,
    }


def traceback_analyzer(traceback_text: str) -> dict[str, object] | str:
    """Extract Python exception details and the most likely failing frame."""
    if not traceback_text.strip():
        return "Error analyzing traceback: traceback_text must not be empty."

    frame_pattern = re.compile(
        r'^\s*File ["\'](.+?)["\'], line (\d+)(?:, in (.+))?$'
    )
    frames = []
    for line in traceback_text.splitlines():
        match = frame_pattern.match(line)
        if match:
            frames.append({
                "file": match.group(1),
                "line": int(match.group(2)),
                "function": match.group(3),
            })
    nonempty_lines = [line.strip() for line in traceback_text.splitlines() if line.strip()]
    return {
        "exception": nonempty_lines[-1] if nonempty_lines else "",
        "frames": frames,
        "likely_location": frames[-1] if frames else None,
    }


def ollama_model_list() -> list[dict[str, object]]:
    """List locally available Ollama models and their reported metadata."""
    response = ollama.list()
    return [
        {
            "model": model.model,
            "size_bytes": model.size,
            "modified_at": model.modified_at.isoformat(),
            "family": model.details.family if model.details else None,
            "parameter_size": model.details.parameter_size if model.details else None,
            "quantization": (
                model.details.quantization_level if model.details else None
            ),
        }
        for model in sorted(response.models, key=lambda item: item.model.casefold())
    ]


def tool_success_tracker() -> dict[str, object]:
    """Summarize tool call success and failure counts for the current turn."""
    stats = {}
    for activity in tool_activity:
        tool_name = activity.get("tool")
        if not isinstance(tool_name, str):
            continue
        entry = stats.setdefault(tool_name, {
            "calls": 0,
            "successes": 0,
            "failures": 0,
            "steps": {},
        })
        entry["calls"] += 1
        if activity.get("succeeded"):
            entry["successes"] += 1
        else:
            entry["failures"] += 1
        step = activity.get("step")
        if isinstance(step, str):
            entry["steps"][step] = entry["steps"].get(step, 0) + 1
    return {
        "scope": "current turn",
        "total_calls": sum(entry["calls"] for entry in stats.values()),
        "tools": stats,
    }


def _run_process(
    arguments: list[str], directory: str = ".", timeout: int = 60
) -> dict[str, object]:
    """Run a bounded argument-vector command without invoking a shell."""
    cwd = Path(directory).expanduser().resolve()
    if not cwd.is_dir():
        return {"error": f"Working directory does not exist: {cwd}"}
    try:
        completed = subprocess.run(
            arguments,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return {"error": f"{type(error).__name__}: {error}"}
    return {
        "command": arguments,
        "working_directory": str(cwd),
        "return_code": completed.returncode,
        "stdout": completed.stdout[-12000:],
        "stderr": completed.stderr[-12000:],
    }


def _tool_state_path() -> Path:
    return Path.home() / ".racer-doer" / "tool-state.json"


def _load_tool_state() -> dict[str, object]:
    path = _tool_state_path()
    if not path.exists():
        return {}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(f"Could not read tool state from {path}: {error}") from error
    if not isinstance(state, dict):
        raise ValueError(f"Tool state in {path} must be a JSON object.")
    return state


def _save_tool_state(state: dict[str, object]) -> None:
    path = _tool_state_path()
    temporary_path = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent, delete=False
        ) as temporary:
            json.dump(state, temporary, ensure_ascii=False, indent=2)
            temporary.write("\n")
            temporary_path = Path(temporary.name)
        os.replace(temporary_path, path)
    except OSError as error:
        raise RuntimeError(f"Could not save tool state to {path}: {error}") from error
    finally:
        if temporary_path is not None and temporary_path.exists():
            try:
                temporary_path.unlink()
            except OSError as error:
                raise RuntimeError(
                    f"Could not remove temporary tool-state file {temporary_path}: {error}"
                ) from error


def install_package(
    package: str, directory: str = ".", python_executable: str = sys.executable
) -> dict[str, object]:
    """Install one explicitly named package into the selected Python environment."""
    if not package.strip() or package.startswith("-") or "\n" in package:
        return {"error": "Provide one package specification, not a pip option."}
    return _run_process(
        [
            python_executable,
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--",
            package.strip(),
        ],
        directory=directory,
        timeout=300,
    )


def run_tests(directory: str = ".", test_path: str = "") -> dict[str, object]:
    """Run pytest when installed, otherwise discover tests with unittest."""
    try:
        importlib.metadata.version("pytest")
        runner = [sys.executable, "-m", "pytest", "-q"]
    except importlib.metadata.PackageNotFoundError:
        runner = [sys.executable, "-m", "unittest", "discover", "-v"]
    if test_path.strip():
        runner.append(test_path.strip())
    return _run_process(runner, directory=directory, timeout=300)


def profile_code(
    file_path: str, arguments: list[str] | None = None, timeout: int = 120
) -> dict[str, object]:
    """Profile a Python script with cProfile and return its cumulative-time report."""
    target = Path(file_path).expanduser().resolve()
    if not target.is_file() or target.suffix.casefold() != ".py":
        return {"error": f"Expected an existing Python file: {target}"}
    return _run_process(
        [sys.executable, "-m", "cProfile", "-s", "cumtime", str(target), *(arguments or [])],
        directory=str(target.parent),
        timeout=max(1, min(timeout, 300)),
    )


def compare_files(first_path: str, second_path: str) -> dict[str, object] | str:
    """Return a unified text diff for two readable files."""
    first = Path(first_path).expanduser()
    second = Path(second_path).expanduser()
    try:
        first_text = first.read_text(encoding="utf-8-sig")
        second_text = second.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as error:
        return f"Error comparing files: {error}"
    return {
        "first_file": str(first.resolve()),
        "second_file": str(second.resolve()),
        "identical": first_text == second_text,
        "diff": "".join(difflib.unified_diff(
            first_text.splitlines(keepends=True),
            second_text.splitlines(keepends=True),
            fromfile=str(first),
            tofile=str(second),
        ))[:20000],
    }


def find_duplicates(directory: str = ".") -> dict[str, object] | str:
    """Find byte-identical files and structurally identical top-level Python functions."""
    try:
        root, files, truncated = _project_files(directory)
    except OSError as error:
        return f"Error scanning duplicate files: {error}"
    file_hashes: dict[str, list[str]] = {}
    function_bodies: dict[str, list[dict[str, object]]] = {}
    scan_errors = []
    for path in files:
        try:
            content = path.read_bytes()
        except OSError as error:
            scan_errors.append({"file": str(path.relative_to(root)), "error": str(error)})
            continue
        file_hashes.setdefault(hashlib.sha256(content).hexdigest(), []).append(
            str(path.relative_to(root))
        )
        if path.suffix.casefold() != ".py":
            continue
        try:
            tree = ast.parse(content.decode("utf-8-sig"), filename=str(path))
        except (UnicodeError, SyntaxError) as error:
            scan_errors.append({"file": str(path.relative_to(root)), "error": str(error)})
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                signature = (
                    ast.dump(node.args, include_attributes=False)
                    + "::"
                    + ast.dump(ast.Module(body=node.body, type_ignores=[]), include_attributes=False)
                )
                function_bodies.setdefault(signature, []).append({
                    "file": str(path.relative_to(root)),
                    "function": node.name,
                    "line": node.lineno,
                })
    return {
        "project": str(root),
        "identical_file_groups": [
            {"sha256": digest, "files": paths}
            for digest, paths in file_hashes.items()
            if len(paths) > 1
        ],
        "identical_function_groups": [
            {"definitions": definitions}
            for definitions in function_bodies.values()
            if len(definitions) > 1
        ],
        "scan_errors": scan_errors,
        "truncated": truncated,
    }


def format_code(file_path: str, formatter: str = "ruff") -> dict[str, object]:
    """Format a file with an installed Ruff or Black executable."""
    target = Path(file_path).expanduser().resolve()
    if not target.is_file():
        return {"error": f"File does not exist: {target}"}
    selected = formatter.casefold()
    if selected not in {"ruff", "black"}:
        return {"error": "formatter must be 'ruff' or 'black'."}
    executable = shutil.which(selected)
    if executable is None:
        return {"error": f"{selected} is not installed or not available on PATH."}
    command = [executable, "format", str(target)] if selected == "ruff" else [
        executable, str(target)
    ]
    return _run_process(command, directory=str(target.parent), timeout=120)


def generate_requirements(directory: str = ".", output_path: str = "requirements.txt") -> dict[str, object] | str:
    """Write requirements.txt from import names resolved to installed distributions."""
    dependencies = analyze_dependencies(directory)
    if not isinstance(dependencies, dict):
        return f"Could not analyze dependencies: {dependencies}"
    imports = dependencies.get("dependencies", [])
    if not isinstance(imports, list):
        return "Could not generate requirements: dependency scan returned an invalid shape."
    lines = []
    unresolved = []
    for item in imports:
        if not isinstance(item, dict):
            continue
        module = item.get("module")
        if not isinstance(module, str) or item.get("status") in {
            "standard library", "local project module"
        }:
            continue
        distributions = item.get("distributions", [])
        if isinstance(distributions, list) and distributions:
            for distribution in distributions:
                if not isinstance(distribution, str):
                    continue
                try:
                    lines.append(
                        f"{distribution}=={importlib.metadata.version(distribution)}"
                    )
                except importlib.metadata.PackageNotFoundError:
                    unresolved.append(module)
        else:
            unresolved.append(module)
    content = "\n".join(sorted(set(lines))) + ("\n" if lines else "")
    try:
        target = _resolve_artifact_path(output_path)
    except ValueError as error:
        return f"Error generating requirements: {error}"
    if target.exists():
        return {"error": f"Refusing to overwrite existing file: {target}"}
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    except OSError as error:
        return f"Error writing requirements file {target}: {error}"
    return {
        "file": str(target),
        "packages_written": len(set(lines)),
        "unresolved_imports": sorted(set(unresolved)),
    }


def error_history(
    action: str = "list",
    original_error: str = "",
    traceback_text: str = "",
    root_cause: str = "",
    solution: str = "",
    files: list[str] | None = None,
    verified: bool = False,
) -> dict[str, object] | str:
    """Store, list, or search locally persisted error diagnoses and solutions."""
    state = _load_tool_state()
    entries = state.get("error_history", [])
    if not isinstance(entries, list):
        raise ValueError("Saved error history must be a list.")
    selected_action = action.casefold()
    if selected_action == "record":
        if not original_error.strip() or not solution.strip():
            return "Error recording history: original_error and solution are required."
        entry = {
            "id": uuid.uuid4().hex,
            "created_at": datetime.now().astimezone().isoformat(),
            "original_error": original_error[:4000],
            "traceback": traceback_text[:12000],
            "root_cause": root_cause[:4000],
            "solution": solution[:8000],
            "files": (files or [])[:100],
            "verified": bool(verified),
        }
        entries.append(entry)
        state["error_history"] = entries[-500:]
        _save_tool_state(state)
        return {"recorded": entry}
    if selected_action not in {"list", "search"}:
        return "action must be 'record', 'list', or 'search'."
    query = original_error.casefold().strip()
    matches = [
        entry for entry in entries
        if isinstance(entry, dict)
        and (
            selected_action == "list"
            or query in " ".join(str(entry.get(key, "")) for key in (
                "original_error", "traceback", "root_cause", "solution"
            )).casefold()
        )
    ]
    return {"count": len(matches), "entries": matches[-50:]}


def debug_variable(file_path: str, variable_name: str, line: int = 0) -> dict[str, object] | str:
    """Show static assignments and nearby source for a variable without executing code."""
    target = Path(file_path).expanduser()
    if not variable_name.isidentifier():
        return "Error inspecting variable: variable_name must be a Python identifier."
    try:
        source = target.read_text(encoding="utf-8-sig")
        tree = ast.parse(source, filename=str(target))
    except (OSError, UnicodeError, SyntaxError) as error:
        return f"Error inspecting variable: {error}"
    assignments = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(
                isinstance(child, ast.Name) and child.id == variable_name
                for target_node in targets for child in ast.walk(target_node)
            ):
                assignments.append({
                    "line": node.lineno,
                    "statement": ast.get_source_segment(source, node),
                })
    lines = source.splitlines()
    if line > 0:
        start, end = max(1, line - 5), min(len(lines), line + 5)
    elif assignments:
        start = max(1, assignments[0]["line"] - 5)
        end = min(len(lines), assignments[0]["line"] + 5)
    else:
        start, end = 1, min(len(lines), 10)
    return {
        "file": str(target.resolve()),
        "variable": variable_name,
        "assignments": assignments,
        "source_context": [
            {"line": number, "text": lines[number - 1]}
            for number in range(start, end + 1)
        ],
        "runtime_value": None,
        "note": "Static source inspection only; runtime values are not evaluated.",
    }


def memory_profiler(
    file_path: str, arguments: list[str] | None = None, timeout: int = 120
) -> dict[str, object]:
    """Run a Python file under tracemalloc and report its peak traced allocation."""
    target = Path(file_path).expanduser().resolve()
    if not target.is_file() or target.suffix.casefold() != ".py":
        return {"error": f"Expected an existing Python file: {target}"}
    wrapper = (
        "import runpy, sys, tracemalloc; "
        "target, *args = sys.argv[1:]; sys.argv = [target, *args]; "
        "tracemalloc.start(); runpy.run_path(target, run_name='__main__'); "
        "current, peak = tracemalloc.get_traced_memory(); "
        "print(f'\\ntracemalloc current={current} bytes peak={peak} bytes')"
    )
    return _run_process(
        [sys.executable, "-c", wrapper, str(target), *(arguments or [])],
        directory=str(target.parent),
        timeout=max(1, min(timeout, 300)),
    )


def repair_imports(file_path: str) -> dict[str, object]:
    """Remove unused imports from a Python file using Ruff's safe F401 fix."""
    target = Path(file_path).expanduser().resolve()
    executable = shutil.which("ruff")
    if executable is None:
        return {"error": "Ruff is not installed or not available on PATH."}
    if not target.is_file() or target.suffix.casefold() != ".py":
        return {"error": f"Expected an existing Python file: {target}"}
    return _run_process(
        [executable, "check", "--select", "F401", "--fix", str(target)],
        directory=str(target.parent),
        timeout=120,
    )


def dependency_conflict_checker(directory: str = ".") -> dict[str, object] | str:
    """Report installed package requirements that cannot be satisfied."""
    result = _run_process(
        [sys.executable, "-m", "pip", "check"],
        directory=directory,
        timeout=60,
    )
    result["scope"] = "Python environment used by Racer-Doer"
    return result


def code_risk_analyzer(directory: str = ".") -> dict[str, object] | str:
    """Find potentially destructive Python calls using static syntax patterns."""
    try:
        root, files, truncated = _project_files(directory)
    except OSError as error:
        return f"Error analyzing code risks: {error}"
    risky_calls = {
        "eval", "exec", "os.remove", "os.unlink", "os.rmdir", "shutil.rmtree",
        "subprocess.Popen", "subprocess.run", "os.system", "Path.unlink",
        "Path.rmdir", "open",
    }
    findings = []
    scan_errors = []
    for path in files:
        if path.suffix.casefold() != ".py":
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        except (OSError, UnicodeError, SyntaxError) as error:
            scan_errors.append({"file": str(path.relative_to(root)), "error": str(error)})
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = ast.unparse(node.func)
            if name in risky_calls or name.endswith((".unlink", ".rmtree", ".system")):
                findings.append({
                    "file": str(path.relative_to(root)),
                    "line": node.lineno,
                    "call": name,
                    "severity": "review",
                })
    return {
        "project": str(root),
        "findings": findings,
        "scan_errors": scan_errors,
        "truncated": truncated,
        "note": "Heuristic findings need human review; this is not a security proof.",
    }


def regression_detector(
    baseline_path: str, current_path: str, expected_patterns: list[str] | None = None
) -> dict[str, object] | str:
    """Compare two text baselines and optionally verify required output patterns."""
    comparison = compare_files(baseline_path, current_path)
    if isinstance(comparison, str) or "error" in comparison:
        return comparison
    try:
        current = Path(current_path).expanduser().read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as error:
        return f"Error checking regression expectations: {error}"
    missing = [
        pattern for pattern in (expected_patterns or [])
        if pattern not in current
    ]
    return {
        **comparison,
        "missing_expected_patterns": missing,
        "regression_detected": bool(missing),
        "note": "Text comparison only; behavioral regressions require tests.",
    }


def dependency_graph(directory: str = ".") -> dict[str, object] | str:
    """Map local Python module imports as a Mermaid flowchart."""
    try:
        root, files, truncated = _project_files(directory)
    except OSError as error:
        return f"Error building dependency graph: {error}"
    module_paths = set()
    for path in files:
        if path.suffix.casefold() != ".py":
            continue
        relative = path.relative_to(root).with_suffix("")
        module = ".".join(relative.parts)
        if module.endswith(".__init__"):
            module = module[:-9]
        if module:
            module_paths.add(module)
    edges = set()
    scan_errors = []
    for path in files:
        if path.suffix.casefold() != ".py":
            continue
        relative = path.relative_to(root).with_suffix("")
        source_module = ".".join(relative.parts)
        if source_module.endswith(".__init__"):
            source_module = source_module[:-9]
        try:
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        except (OSError, UnicodeError, SyntaxError) as error:
            scan_errors.append({"file": str(path.relative_to(root)), "error": str(error)})
            continue
        for node in ast.walk(tree):
            target = None
            if isinstance(node, ast.Import):
                for alias in node.names:
                    candidate = alias.name
                    if any(
                        candidate == module or candidate.startswith(module + ".")
                        or module.startswith(candidate + ".")
                        for module in module_paths
                    ):
                        edges.add((source_module, candidate))
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    source_parts = source_module.split(".")[:-1]
                    source_parts = source_parts[:max(0, len(source_parts) - node.level + 1)]
                    if node.module:
                        source_parts.extend(node.module.split("."))
                    candidate = ".".join(source_parts)
                else:
                    candidate = node.module or ""
                if candidate and any(
                    candidate == module or candidate.startswith(module + ".")
                    or module.startswith(candidate + ".")
                    for module in module_paths
                ):
                    target = candidate
                if target:
                    edges.add((source_module, target))
    lines = ["flowchart TD"]
    lines.extend(
        f'  "{source}" --> "{target}"'
        for source, target in sorted(edges, key=lambda edge: (edge[0].casefold(), edge[1].casefold()))
    )
    return {
        "project": str(root),
        "modules": sorted(module_paths, key=str.casefold),
        "edges": [{"from": source, "to": target} for source, target in sorted(edges)],
        "mermaid": "\n".join(lines),
        "scan_errors": scan_errors,
        "truncated": truncated,
    }


def project_language_stats(directory: str = ".") -> dict[str, object] | str:
    """Count project files and readable source lines by file extension."""
    try:
        root, files, truncated = _project_files(directory)
    except OSError as error:
        return f"Error collecting language statistics: {error}"
    languages = {
        ".py": "Python", ".pyi": "Python", ".js": "JavaScript",
        ".jsx": "JavaScript", ".ts": "TypeScript", ".tsx": "TypeScript",
        ".html": "HTML", ".htm": "HTML", ".css": "CSS",
        ".json": "JSON", ".md": "Markdown", ".sql": "SQL",
        ".sh": "Shell", ".ps1": "PowerShell", ".rs": "Rust",
        ".go": "Go", ".java": "Java", ".c": "C", ".h": "C/C++",
        ".cpp": "C++", ".cs": "C#", ".toml": "TOML", ".yaml": "YAML",
        ".yml": "YAML",
    }
    stats: dict[str, dict[str, int]] = {}
    unreadable = []
    for path in files:
        language = languages.get(path.suffix.casefold(), "Other")
        entry = stats.setdefault(language, {"files": 0, "lines": 0})
        entry["files"] += 1
        try:
            entry["lines"] += len(path.read_text(encoding="utf-8-sig").splitlines())
        except (OSError, UnicodeError):
            unreadable.append(str(path.relative_to(root)))
    return {
        "project": str(root),
        "total_files": len(files),
        "languages": dict(sorted(stats.items(), key=lambda item: item[0].casefold())),
        "unreadable_files": unreadable,
        "truncated": truncated,
    }


def unused_code_detector(directory: str = ".") -> dict[str, object] | str:
    """Heuristically report unreferenced module-level Python declarations."""
    try:
        root, files, truncated = _project_files(directory)
    except OSError as error:
        return f"Error checking unused code: {error}"
    declarations = []
    used_names = set()
    scan_errors = []
    for path in files:
        if path.suffix.casefold() != ".py":
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        except (OSError, UnicodeError, SyntaxError) as error:
            scan_errors.append({"file": str(path.relative_to(root)), "error": str(error)})
            continue
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                declarations.append({
                    "name": node.name,
                    "kind": "class" if isinstance(node, ast.ClassDef) else "function",
                    "file": str(path.relative_to(root)),
                    "line": node.lineno,
                })
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Name) and not target.id.startswith("_"):
                        declarations.append({
                            "name": target.id,
                            "kind": "variable",
                            "file": str(path.relative_to(root)),
                            "line": node.lineno,
                        })
        used_names.update(
            node.id for node in ast.walk(tree)
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
        )
        used_names.update(
            node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
        )
    likely_unused = [
        item for item in declarations
        if item["name"] not in used_names
        and item["name"] not in {"main", "setup", "teardown"}
        and not item["name"].startswith("test_")
    ]
    return {
        "project": str(root),
        "likely_unused": likely_unused,
        "declarations_checked": len(declarations),
        "scan_errors": scan_errors,
        "truncated": truncated,
        "note": "Heuristic only; dynamic imports and public APIs can look unused.",
    }


def symbol_search(query: str, directory: str = ".") -> dict[str, object] | str:
    """Find Python declarations and name references matching a text query."""
    if not query.strip():
        return "Error searching symbols: query must not be empty."
    try:
        root, files, truncated = _project_files(directory)
    except OSError as error:
        return f"Error searching symbols: {error}"
    needle = query.casefold()
    matches = []
    scan_errors = []
    for path in files:
        if path.suffix.casefold() != ".py":
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        except (OSError, UnicodeError, SyntaxError) as error:
            scan_errors.append({"file": str(path.relative_to(root)), "error": str(error)})
            continue
        for node in ast.walk(tree):
            name = None
            kind = None
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = node.name
                kind = "definition"
            elif isinstance(node, ast.Name):
                name = node.id
                kind = "reference"
            elif isinstance(node, ast.Attribute):
                name = node.attr
                kind = "attribute"
            if name and needle in name.casefold():
                matches.append({
                    "name": name,
                    "kind": kind,
                    "file": str(path.relative_to(root)),
                    "line": node.lineno,
                })
                if len(matches) >= 500:
                    break
        if len(matches) >= 500:
            break
    return {
        "project": str(root),
        "query": query,
        "matches": sorted(matches, key=lambda item: (
            str(item["file"]).casefold(), item["line"], str(item["name"]).casefold()
        )),
        "scan_errors": scan_errors,
        "truncated": truncated,
        "results_truncated": len(matches) >= 500,
    }


def project_analyzer(directory: str = ".") -> dict[str, object] | str:
    """Summarize project architecture from language, import, and entry-point scans."""
    stats = project_language_stats(directory)
    dependencies = analyze_dependencies(directory)
    entrypoints = entrypoint_finder(directory)
    if not all(isinstance(value, dict) for value in (stats, dependencies, entrypoints)):
        return {
            "error": "Project analysis was incomplete.",
            "language_stats": stats,
            "dependencies": dependencies,
            "entrypoints": entrypoints,
        }
    return {
        "project": stats["project"],
        "language_stats": stats,
        "python_dependencies": dependencies,
        "entrypoints": entrypoints,
        "summary": {
            "total_files": stats["total_files"],
            "python_files": dependencies["python_files_scanned"],
            "missing_dependencies": dependencies["missing_modules"],
            "entrypoint_candidates": len(entrypoints["candidates"]),
        },
    }


def project_documentation(directory: str = ".") -> dict[str, object] | str:
    """Draft README content from project structure without writing files."""
    analysis = project_analyzer(directory)
    graph = dependency_graph(directory)
    if not isinstance(analysis, dict) or not isinstance(graph, dict):
        return {
            "error": "Could not draft project documentation.",
            "analysis": analysis,
            "dependency_graph": graph,
        }
    project = Path(str(analysis["project"]))
    summary = analysis["summary"]
    entrypoints = analysis["entrypoints"]["candidates"]
    dependencies = analysis["python_dependencies"]["dependencies"]
    external = [
        item["module"] for item in dependencies
        if item["status"] in {"installed", "missing"}
    ]
    lines = [
        f"# {project.name}",
        "",
        "## Project overview",
        "",
        f"- Files scanned: {summary['total_files']}",
        f"- Python files: {summary['python_files']}",
        f"- Missing Python dependencies: {', '.join(summary['missing_dependencies']) or 'none detected'}",
        "",
        "## Entrypoints",
        "",
    ]
    if entrypoints:
        lines.extend(f"- `{item['file']}`" for item in entrypoints)
    else:
        lines.append("No likely Python entry point was detected.")
    lines.extend(["", "## External Python imports", ""])
    lines.extend(f"- `{name}`" for name in external) if external else lines.append(
        "No external Python imports were detected."
    )
    lines.extend(["", "## Module dependency graph", "", "```mermaid", graph["mermaid"], "```", ""])
    return {"project": str(project), "readme_draft": "\n".join(lines)}


def project_health_check(directory: str = ".") -> dict[str, object] | str:
    """Combine static project checks into an actionable health report."""
    analysis = project_analyzer(directory)
    risks = code_risk_analyzer(directory)
    syntax = check_syntax
    try:
        root, files, truncated = _project_files(directory)
    except OSError as error:
        return f"Error checking project health: {error}"
    syntax_errors = []
    for path in files:
        if path.suffix.casefold() == ".py":
            result = syntax(str(path))
            if not result.get("valid", False):
                syntax_errors.append(result)
    if not isinstance(analysis, dict) or not isinstance(risks, dict):
        return {"error": "Health report was incomplete.", "analysis": analysis, "risks": risks}
    missing = analysis["summary"]["missing_dependencies"]
    findings = risks["findings"]
    return {
        "project": str(root),
        "checks": {
            "python_syntax_errors": syntax_errors,
            "missing_dependencies": missing,
            "static_risk_findings": findings,
            "entrypoints": analysis["entrypoints"]["candidates"],
        },
        "summary": {
            "syntax_error_count": len(syntax_errors),
            "missing_dependency_count": len(missing),
            "risk_finding_count": len(findings),
            "truncated": truncated,
        },
        "note": "Static checks do not replace running the project's test suite.",
    }


def _system_memory() -> dict[str, int | None] | None:
    if platform.system().casefold() != "windows":
        try:
            page_size = os.sysconf("SC_PAGE_SIZE")
            total_pages = os.sysconf("SC_PHYS_PAGES")
            total_bytes = page_size * total_pages
            available_bytes = None
            if "SC_AVPHYS_PAGES" in os.sysconf_names:
                available_bytes = page_size * os.sysconf("SC_AVPHYS_PAGES")
            used_percent = (
                round((total_bytes - available_bytes) / total_bytes * 100)
                if total_bytes and available_bytes is not None
                else None
            )
            return {
                "total_bytes": total_bytes,
                "available_bytes": available_bytes,
                "used_percent": used_percent,
            }
        except (AttributeError, OSError, ValueError):
            return None

    class MemoryStatus(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    status = MemoryStatus()
    status.dwLength = ctypes.sizeof(MemoryStatus)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        raise OSError("GlobalMemoryStatusEx failed.")
    return {
        "total_bytes": status.ullTotalPhys,
        "available_bytes": status.ullAvailPhys,
        "used_percent": status.dwMemoryLoad,
    }


def system_info() -> dict[str, object]:
    """Report operating system, processor architecture, and available memory."""
    memory = _system_memory()
    return {
        "operating_system": platform.platform(),
        "system": platform.system(),
        "release": platform.release(),
        "architecture": platform.machine(),
        "processor": platform.processor() or None,
        "logical_cpu_count": os.cpu_count(),
        "memory": memory,
        "memory_note": (
            None if memory else "Physical memory details are unavailable on this platform."
        ),
    }


def disk_usage(path: str = ".") -> dict[str, object] | str:
    """Report total, used, and free bytes for a filesystem path."""
    target = Path(path).expanduser().resolve()
    try:
        usage = shutil.disk_usage(target)
    except OSError as error:
        return f"Error reading disk usage for {target}: {error}"
    return {
        "path": str(target),
        "total_bytes": usage.total,
        "used_bytes": usage.used,
        "free_bytes": usage.free,
        "used_percent": round(usage.used / usage.total * 100, 2) if usage.total else 0,
    }


def environment_variables(query: str = "", include_values: bool = True) -> dict[str, object]:
    """List environment variables, redacting values for keys likely to contain secrets."""
    secret_pattern = re.compile(
        r"(SECRET|TOKEN|PASSWORD|PASSWD|ACCESS[_-]?KEY|API[_-]?KEY|"
        r"CREDENTIAL|PRIVATE|AUTH|COOKIE|BEARER|JWT)",
        re.IGNORECASE,
    )
    variables = []
    for name, value in sorted(os.environ.items(), key=lambda item: item[0].casefold()):
        if query and query.casefold() not in name.casefold():
            continue
        is_secret = bool(secret_pattern.search(name))
        variables.append({
            "name": name,
            "value": (
                "[REDACTED]" if is_secret
                else value[:1000] if include_values
                else None
            ),
            "redacted": is_secret,
        })
    return {"count": len(variables), "variables": variables}


def installed_programs(limit: int = 100) -> dict[str, object] | str:
    """List installed Windows applications, or Python distributions on other systems."""
    limit = max(1, min(limit, 500))
    if platform.system().casefold() == "windows":
        try:
            import winreg
        except ImportError as error:
            return f"Windows registry access is unavailable: {error}"
        locations = [
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        ]
        programs = {}
        for hive, subkey in locations:
            try:
                with winreg.OpenKey(hive, subkey) as key:
                    count = winreg.QueryInfoKey(key)[0]
                    for index in range(count):
                        try:
                            name = winreg.EnumKey(key, index)
                            with winreg.OpenKey(key, name) as program_key:
                                display_name = winreg.QueryValueEx(program_key, "DisplayName")[0]
                        except OSError:
                            continue
                        try:
                            version = winreg.QueryValueEx(program_key, "DisplayVersion")[0]
                        except OSError:
                            version = ""
                        if isinstance(display_name, str) and display_name.strip():
                            programs[(display_name, str(version) if version else "")] = True
            except OSError:
                continue
        rows = [
            {"name": name, "version": version or None}
            for name, version in sorted(programs, key=lambda item: item[0].casefold())
        ]
        return {
            "source": "Windows uninstall registry",
            "total_found": len(rows),
            "programs": rows[:limit],
            "truncated": len(rows) > limit,
        }
    packages = sorted(
        (
            {"name": distribution.metadata.get("Name") or "unknown", "version": distribution.version}
            for distribution in importlib.metadata.distributions()
        ),
        key=lambda item: str(item["name"]).casefold(),
    )
    return {
        "source": "Python distributions available to Racer-Doer",
        "total_found": len(packages),
        "programs": packages[:limit],
        "truncated": len(packages) > limit,
    }


def process_list(query: str = "", limit: int = 50) -> dict[str, object]:
    """List processes using the operating system's standard process utility."""
    limit = max(1, min(limit, 200))
    if platform.system().casefold() == "windows":
        result = _run_process(["tasklist", "/FO", "CSV", "/NH"], timeout=30)
        if result.get("error"):
            return result
        rows = []
        for row in csv.reader(str(result.get("stdout", "")).splitlines()):
            if len(row) < 5:
                continue
            if query and query.casefold() not in row[0].casefold():
                continue
            rows.append({
                "name": row[0],
                "pid": row[1],
                "memory": row[4],
            })
        return {"processes": rows[:limit], "total_found": len(rows), "truncated": len(rows) > limit}
    result = _run_process(["ps", "-eo", "pid,comm,%cpu,%mem,rss", "--no-headers"], timeout=30)
    if result.get("error"):
        return result
    rows = []
    for line in str(result.get("stdout", "")).splitlines():
        parts = line.split(None, 4)
        if len(parts) != 5:
            continue
        if query and query.casefold() not in parts[1].casefold():
            continue
        rows.append({
            "pid": parts[0],
            "name": parts[1],
            "cpu_percent": parts[2],
            "memory_percent": parts[3],
            "resident_memory_kib": parts[4],
        })
    return {"processes": rows[:limit], "total_found": len(rows), "truncated": len(rows) > limit}


def process_monitor(pid: int | None = None) -> dict[str, object]:
    """Report process-list resource details without installing monitoring packages."""
    processes = process_list(limit=200)
    if "error" in processes:
        return processes
    entries = processes["processes"]
    if pid is not None:
        entries = [entry for entry in entries if str(entry.get("pid")) == str(pid)]
    return {
        "processes": entries,
        "scope": "single operating-system snapshot; CPU usage is unavailable on Windows tasklist",
    }


def network_status() -> dict[str, object]:
    """Check outbound DNS and TLS connectivity to a fixed public endpoint."""
    host = "example.com"
    try:
        addresses = sorted({
            item[4][0] for item in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        })
    except OSError as error:
        return {"connected": False, "host": host, "stage": "dns", "error": str(error)}
    try:
        with socket.create_connection((host, 443), timeout=5) as connection:
            with ssl.create_default_context().wrap_socket(
                connection, server_hostname=host
            ) as secure_connection:
                peer = secure_connection.getpeername()
            return {
                "connected": True,
                "host": host,
                "resolved_addresses": addresses,
                "peer": peer,
                "tls": True,
            }
    except OSError as error:
        return {
            "connected": False,
            "host": host,
            "resolved_addresses": addresses,
            "stage": "connection",
            "error": str(error),
        }


def service_status(query: str = "", limit: int = 50) -> dict[str, object]:
    """List local service states using the platform's standard service manager."""
    limit = max(1, min(limit, 200))
    if platform.system().casefold() == "windows":
        result = _run_process(["sc.exe", "query", "type=", "service", "state=", "all"], timeout=60)
        pattern = re.compile(r"^\s*(SERVICE_NAME|STATE)\s*:\s*(.+?)\s*$")
        services = []
        current = {}
        for line in str(result.get("stdout", "")).splitlines():
            match = pattern.match(line)
            if not match:
                continue
            key, value = match.groups()
            if key == "SERVICE_NAME":
                if current:
                    services.append(current)
                current = {"name": value}
            else:
                current["state"] = value
        if current:
            services.append(current)
    else:
        result = _run_process(
            ["systemctl", "list-units", "--type=service", "--all", "--no-legend", "--no-pager"],
            timeout=60,
        )
        services = []
        for line in str(result.get("stdout", "")).splitlines():
            parts = line.split(None, 4)
            if len(parts) >= 4:
                services.append({"name": parts[0], "state": parts[3]})
    if result.get("error"):
        return result
    if result.get("return_code", 0) != 0:
        return result
    if query:
        services = [item for item in services if query.casefold() in item["name"].casefold()]
    services.sort(key=lambda item: item["name"].casefold())
    return {"services": services[:limit], "total_found": len(services), "truncated": len(services) > limit}


def gpu_info() -> dict[str, object]:
    """Read NVIDIA GPU details when nvidia-smi is installed."""
    executable = shutil.which("nvidia-smi")
    if executable is None:
        return {"available": False, "reason": "nvidia-smi was not found on PATH."}
    result = _run_process(
        [
            executable,
            "--query-gpu=name,memory.total,memory.free,utilization.gpu",
            "--format=csv,noheader",
        ],
        timeout=15,
    )
    return {"available": result.get("return_code") == 0, "details": result}


def python_environment_list(directory: str = ".", max_environments: int = 100) -> dict[str, object] | str:
    """Find virtual environments under a bounded directory scan."""
    root = Path(directory).expanduser().resolve()
    if not root.is_dir():
        return f"Error searching Python environments: not a directory: {root}"
    ignored = {".git", "node_modules", "__pycache__", "Windows", "Program Files"}
    environments = []
    visited = 0
    for current, directories, _ in os.walk(root, followlinks=False):
        current_path = Path(current)
        depth = len(current_path.relative_to(root).parts)
        directories[:] = [
            name for name in directories
            if name not in ignored and not (current_path / name).is_symlink()
        ]
        visited += 1
        if depth >= 10:
            directories.clear()
        config = current_path / "pyvenv.cfg"
        if config.is_file():
            try:
                version_line = next(
                    (line.partition("=")[2].strip() for line in config.read_text(
                        encoding="utf-8", errors="replace"
                    ).splitlines() if line.startswith("version")),
                    None,
                )
            except OSError as error:
                version_line = f"unreadable: {error}"
            executable = current_path / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            environments.append({
                "path": str(current_path),
                "python_executable": str(executable),
                "version": version_line,
            })
            directories.clear()
        if visited >= 5000 or len(environments) >= max(1, min(max_environments, 500)):
            break
    return {
        "root": str(root),
        "environments": environments,
        "directories_scanned": visited,
        "truncated": visited >= 5000 or len(environments) >= max_environments,
    }


def port_scanner(ports: list[int] | None = None, start_port: int = 1, end_port: int = 256) -> dict[str, object] | str:
    """Check a bounded list of TCP ports on localhost only."""
    selected = ports if ports is not None else list(range(start_port, end_port + 1))
    if not selected or len(selected) > 256:
        return "Error scanning ports: provide between 1 and 256 local ports."
    if any(
        not isinstance(port, int) or isinstance(port, bool) or port < 1 or port > 65535
        for port in selected
    ):
        return "Error scanning ports: ports must be integers between 1 and 65535."
    checked = []
    for port in sorted(set(selected)):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.15):
                checked.append({"port": port, "status": "open"})
        except (ConnectionRefusedError, TimeoutError, OSError):
            checked.append({"port": port, "status": "closed_or_filtered"})
    return {
        "host": "127.0.0.1",
        "ports_checked": len(checked),
        "results": checked,
        "scope": "localhost only",
    }


def ollama_model_recommender() -> dict[str, object] | str:
    """Recommend among installed Ollama models based on available system memory."""
    models = ollama_model_list()
    memory = _system_memory()
    available_bytes = memory.get("available_bytes") if memory else None
    available_gib = (
        available_bytes / (1024 ** 3)
        if isinstance(available_bytes, int)
        else None
    )
    ranked = sorted(models, key=lambda model: model["size_bytes"])
    if available_gib is None:
        recommended = ranked[:3]
        reason = "Available physical memory could not be measured; smallest installed models are listed first."
    else:
        recommended = [
            model for model in ranked
            if model["size_bytes"] / (1024 ** 3) <= available_gib * 0.65
        ][-3:]
        reason = f"Selected models use at most 65% of approximately {available_gib:.1f} GiB currently available."
    return {
        "available_memory_gib": round(available_gib, 2) if available_gib is not None else None,
        "recommended_installed_models": recommended,
        "reason": reason,
        "scope": "Installed models only; no external catalog lookup or downloads.",
    }


def _git_root(path: str) -> str | None:
    result = _run_process(["git", "-C", str(Path(path).expanduser().resolve()), "rev-parse", "--show-toplevel"])
    if result.get("return_code") != 0:
        return None
    return str(result["stdout"]).strip()


def git_log(path: str = ".", limit: int = 20) -> dict[str, object]:
    """Read recent Git commits without changing repository state."""
    limit = max(1, min(limit, 100))
    root = _git_root(path)
    if root is None:
        return {"error": f"Not a Git repository: {Path(path).expanduser().resolve()}"}
    return _run_process([
        "git", "-C", root, "log", f"-{limit}",
        "--date=iso-strict", "--pretty=format:%H%x09%h%x09%ad%x09%an%x09%s",
    ])


def git_branch_list(path: str = ".") -> dict[str, object]:
    """List local and remote Git branches."""
    root = _git_root(path)
    if root is None:
        return {"error": f"Not a Git repository: {Path(path).expanduser().resolve()}"}
    return _run_process(["git", "-C", root, "branch", "--all", "--no-color"])


def git_create_branch(branch_name: str, path: str = ".") -> dict[str, object]:
    """Create and switch to a new Git branch."""
    root = _git_root(path)
    if root is None:
        return {"error": f"Not a Git repository: {Path(path).expanduser().resolve()}"}
    validation = _run_process(["git", "-C", root, "check-ref-format", "--branch", branch_name])
    if validation.get("return_code") != 0:
        return {"error": "Invalid Git branch name.", "details": validation}
    return _run_process(["git", "-C", root, "switch", "-c", branch_name])


def git_commit(message: str, path: str = ".") -> dict[str, object]:
    """Commit already-staged Git changes; this tool does not stage files."""
    if not message.strip():
        return {"error": "A non-empty commit message is required."}
    root = _git_root(path)
    if root is None:
        return {"error": f"Not a Git repository: {Path(path).expanduser().resolve()}"}
    staged = _run_process(["git", "-C", root, "diff", "--cached", "--quiet"])
    if staged.get("return_code") == 0:
        return {"error": "There are no staged changes to commit."}
    if staged.get("return_code") != 1:
        return {"error": "Could not inspect staged changes.", "details": staged}
    return _run_process(["git", "-C", root, "commit", "-m", message])


def git_restore_file(file_path: str, path: str = ".", confirm: bool = False) -> dict[str, object]:
    """Restore one worktree file from HEAD; requires confirm=true and leaves the index untouched."""
    if not confirm:
        return {"error": "Set confirm=true to restore this file from HEAD."}
    root = _git_root(path)
    if root is None:
        return {"error": f"Not a Git repository: {Path(path).expanduser().resolve()}"}
    target = Path(root, file_path).resolve()
    try:
        relative = target.relative_to(Path(root))
    except ValueError:
        return {"error": "file_path must resolve inside the Git repository."}
    if relative == Path(".") or file_path.startswith("-"):
        return {"error": "Provide one repository-relative file path."}
    return _run_process(["git", "-C", root, "restore", "--", relative.as_posix()])


def git_stash(message: str = "Racer-Doer temporary stash", path: str = ".") -> dict[str, object]:
    """Save tracked and untracked work in a named Git stash."""
    root = _git_root(path)
    if root is None:
        return {"error": f"Not a Git repository: {Path(path).expanduser().resolve()}"}
    return _run_process(["git", "-C", root, "stash", "push", "--include-untracked", "-m", message])


def git_show_commit(commit: str, path: str = ".") -> dict[str, object]:
    """Show metadata and changed-file summary for a Git commit."""
    root = _git_root(path)
    if root is None:
        return {"error": f"Not a Git repository: {Path(path).expanduser().resolve()}"}
    verified = _run_process([
        "git", "-C", root, "rev-parse", "--verify", "--end-of-options", f"{commit}^{{commit}}"
    ])
    if verified.get("return_code") != 0:
        return {"error": f"Commit does not resolve in this repository: {commit}", "details": verified}
    return _run_process(["git", "-C", root, "show", "--stat", "--format=fuller", str(verified["stdout"]).strip()])


def git_diff_staged(path: str = ".") -> dict[str, object]:
    """Read the staged Git diff."""
    root = _git_root(path)
    if root is None:
        return {"error": f"Not a Git repository: {Path(path).expanduser().resolve()}"}
    return _run_process(["git", "-C", root, "diff", "--cached", "--"])


def git_blame(file_path: str, path: str = ".", start_line: int = 0, end_line: int = 0) -> dict[str, object]:
    """Show line attribution for one repository file, optionally bounded to a range."""
    root = _git_root(path)
    if root is None:
        return {"error": f"Not a Git repository: {Path(path).expanduser().resolve()}"}
    target = Path(root, file_path).resolve()
    try:
        relative = target.relative_to(Path(root))
    except ValueError:
        return {"error": "file_path must resolve inside the Git repository."}
    command = ["git", "-C", root, "blame", "--", relative.as_posix()]
    if start_line or end_line:
        if start_line < 1 or end_line < start_line:
            return {"error": "Provide a valid inclusive line range."}
        command = ["git", "-C", root, "blame", "-L", f"{start_line},{end_line}", "--", relative.as_posix()]
    return _run_process(command)


def git_rollback(commit: str, path: str = ".", confirm: bool = False) -> dict[str, object]:
    """Create a new revert commit for the selected commit; never rewrites history."""
    if not confirm:
        return {"error": "Set confirm=true to create a revert commit."}
    root = _git_root(path)
    if root is None:
        return {"error": f"Not a Git repository: {Path(path).expanduser().resolve()}"}
    verified = _run_process([
        "git", "-C", root, "rev-parse", "--verify", "--end-of-options", f"{commit}^{{commit}}"
    ])
    if verified.get("return_code") != 0:
        return {"error": f"Commit does not resolve in this repository: {commit}", "details": verified}
    return _run_process([
        "git", "-C", root, "revert", "--no-edit", str(verified["stdout"]).strip()
    ])


def _validate_public_http_url(url: str) -> None:
    if len(url) > 8192:
        raise ValueError("URL exceeds the 8,192-character limit.")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Only absolute HTTP or HTTPS URLs are supported.")
    if parsed.username or parsed.password:
        raise ValueError("URLs containing embedded credentials are not supported.")
    hostname = parsed.hostname.rstrip(".").casefold()
    if hostname == "localhost" or hostname.endswith((".localhost", ".local")):
        raise ValueError("Local and .local network hosts are not supported.")
    try:
        addresses = {
            item[4][0] for item in socket.getaddrinfo(
                hostname, parsed.port or (443 if parsed.scheme.casefold() == "https" else 80)
            )
        }
    except OSError as error:
        raise ValueError(f"Could not resolve public URL host {hostname}: {error}") from error
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if not ip.is_global:
            raise ValueError(f"URL host resolves to a non-public address: {address}")


def _public_http_request(
    url: str, method: str = "GET", max_bytes: int = 1_000_000
) -> dict[str, object]:
    method = method.upper()
    if method not in {"GET", "HEAD"}:
        raise ValueError("Only GET and HEAD requests are supported.")
    current_url = url
    for redirect_number in range(6):
        _validate_public_http_url(current_url)
        try:
            response = requests.request(
                method,
                current_url,
                timeout=(5, 10),
                allow_redirects=False,
                stream=True,
                headers={"User-Agent": "Racer-Doer/2.3.4 (public information retrieval)"},
            )
        except requests.RequestException as error:
            raise RuntimeError(f"HTTP request failed: {error}") from error
        if response.is_redirect or response.is_permanent_redirect:
            location = response.headers.get("Location")
            response.close()
            if not location or redirect_number >= 5:
                raise RuntimeError("Too many redirects or redirect without a Location header.")
            current_url = urllib.parse.urljoin(current_url, location)
            continue
        content = bytearray()
        try:
            if method == "GET":
                for chunk in response.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    if len(content) + len(chunk) > max_bytes:
                        raise ValueError(f"Response exceeds the {max_bytes}-byte limit.")
                    content.extend(chunk)
            return {
                "url": current_url,
                "status_code": response.status_code,
                "headers": dict(response.headers),
                "content": bytes(content),
            }
        finally:
            response.close()
    raise RuntimeError("Redirect limit exceeded.")


class _PageParser(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.skip_depth = 0
        self.in_title = False
        self.title_parts = []
        self.text_parts = []
        self.metadata = {}
        self.links = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {key.casefold(): value or "" for key, value in attrs}
        tag = tag.casefold()
        if tag in {"script", "style", "noscript", "svg", "template"}:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if tag == "title":
            self.in_title = True
        if tag == "meta":
            name = attributes.get("name") or attributes.get("property")
            content = attributes.get("content")
            if name and content:
                self.metadata[name.casefold()] = content.strip()
        elif tag == "link" and attributes.get("rel", "").casefold() == "canonical":
            self.metadata["canonical"] = attributes.get("href", "")
        elif tag == "a" and attributes.get("href"):
            self.links.append(attributes["href"])
        if tag in {"br", "p", "div", "li", "h1", "h2", "h3", "h4", "section", "article"}:
            self.text_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.casefold()
        if tag in {"script", "style", "noscript", "svg", "template"} and self.skip_depth:
            self.skip_depth -= 1
        elif tag == "title":
            self.in_title = False
        elif not self.skip_depth and tag in {
            "p", "div", "li", "h1", "h2", "h3", "h4", "section", "article"
        }:
            self.text_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self.skip_depth:
            return
        if self.in_title:
            self.title_parts.append(data)
        self.text_parts.append(data)


class _SearchParser(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results = []
        self.current = None
        self.capture = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {key.casefold(): value or "" for key, value in attrs}
        classes = attributes.get("class", "").split()
        if tag == "a" and "result__a" in classes:
            self.current = {"title": "", "url": attributes.get("href", ""), "snippet": ""}
            self.results.append(self.current)
            self.capture = "title"
        elif self.current is not None and "result__snippet" in classes:
            self.capture = "snippet"

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self.capture == "title":
            self.capture = None

    def handle_data(self, data: str) -> None:
        if self.current is not None and self.capture in {"title", "snippet"}:
            self.current[self.capture] += data


def search_web(query: str, limit: int = 8) -> dict[str, object] | str:
    """Search public web results using DuckDuckGo's HTML endpoint."""
    if not query.strip():
        return "Error searching web: query must not be empty."
    limit = max(1, min(limit, 20))
    url = "https://html.duckduckgo.com/html/?" + urllib.parse.urlencode({"q": query})
    try:
        response = _public_http_request(url, max_bytes=1_000_000)
    except (ValueError, RuntimeError) as error:
        return f"Error searching web: {error}"
    parser = _SearchParser()
    parser.feed(bytes(response["content"]).decode("utf-8", errors="replace"))
    results = [
        {
            "title": " ".join(item["title"].split()),
            "url": urllib.parse.urljoin(str(response["url"]), item["url"]),
            "snippet": " ".join(item["snippet"].split()),
        }
        for item in parser.results[:limit]
        if item["url"]
    ]
    return {"query": query, "results": results, "status_code": response["status_code"]}


def extract_webpage(url: str, max_characters: int = 12000) -> dict[str, object] | str:
    """Extract readable text from a public webpage, omitting scripts and styles."""
    try:
        response = _public_http_request(url)
    except (ValueError, RuntimeError) as error:
        return f"Error extracting webpage: {error}"
    parser = _PageParser()
    parser.feed(bytes(response["content"]).decode("utf-8", errors="replace"))
    text = " ".join(" ".join(parser.text_parts).split())
    return {
        "url": response["url"],
        "status_code": response["status_code"],
        "title": " ".join(" ".join(parser.title_parts).split()),
        "text": text[:max(1, min(max_characters, 50000))],
        "truncated": len(text) > max_characters,
    }


def extract_links(url: str, limit: int = 100) -> dict[str, object] | str:
    """Extract and normalize public-page links."""
    try:
        response = _public_http_request(url)
    except (ValueError, RuntimeError) as error:
        return f"Error extracting links: {error}"
    parser = _PageParser()
    parser.feed(bytes(response["content"]).decode("utf-8", errors="replace"))
    links = []
    seen = set()
    for href in parser.links:
        absolute = urllib.parse.urljoin(str(response["url"]), href)
        parsed = urllib.parse.urlsplit(absolute)
        if parsed.scheme.casefold() not in {"http", "https"} or absolute in seen:
            continue
        seen.add(absolute)
        links.append(absolute)
    result_limit = max(1, min(limit, 500))
    return {
        "url": response["url"],
        "links": links[:result_limit],
        "count": min(len(links), result_limit),
        "truncated": len(links) > result_limit,
    }


def extract_metadata(url: str) -> dict[str, object] | str:
    """Extract title, description, canonical URL, and Open Graph metadata."""
    try:
        response = _public_http_request(url)
    except (ValueError, RuntimeError) as error:
        return f"Error extracting metadata: {error}"
    parser = _PageParser()
    parser.feed(bytes(response["content"]).decode("utf-8", errors="replace"))
    metadata = dict(parser.metadata)
    metadata["title"] = " ".join(" ".join(parser.title_parts).split())
    if metadata.get("canonical"):
        metadata["canonical"] = urllib.parse.urljoin(str(response["url"]), metadata["canonical"])
    return {
        "url": response["url"],
        "status_code": response["status_code"],
        "content_type": response["headers"].get("Content-Type"),
        "metadata": metadata,
    }


def download_file(url: str, destination: str) -> dict[str, object] | str:
    """Download a public file into artifacts, refusing to overwrite an existing path."""
    try:
        target = _resolve_artifact_path(destination)
    except ValueError as error:
        return f"Error downloading file: {error}"
    if target.exists():
        return f"Error downloading file: refusing to overwrite {target}"
    try:
        response = _public_http_request(url, max_bytes=10_000_000)
    except (ValueError, RuntimeError) as error:
        return f"Error downloading file: {error}"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(response["content"])
    except OSError as error:
        return f"Error writing downloaded file to {target}: {error}"
    return {
        "url": response["url"],
        "file": str(target),
        "bytes_written": len(response["content"]),
        "status_code": response["status_code"],
    }


def check_url(url: str) -> dict[str, object] | str:
    """Check a public URL's HTTP response and content type."""
    try:
        response = _public_http_request(url, method="HEAD", max_bytes=0)
    except (ValueError, RuntimeError) as error:
        return f"Error checking URL: {error}"
    return {
        "url": response["url"],
        "status_code": response["status_code"],
        "reachable": 200 <= response["status_code"] < 400,
        "content_type": response["headers"].get("Content-Type"),
        "content_length": response["headers"].get("Content-Length"),
    }


def api_schema_inspector(url: str) -> dict[str, object] | str:
    """Inspect a public OpenAPI or Swagger JSON document without executing it."""
    try:
        response = _public_http_request(url, max_bytes=2_000_000)
        document = json.loads(bytes(response["content"]).decode("utf-8-sig"))
    except (ValueError, RuntimeError, UnicodeError, json.JSONDecodeError) as error:
        return f"Error inspecting API schema: {error}"
    if not isinstance(document, dict) or not (
        isinstance(document.get("openapi"), str) or isinstance(document.get("swagger"), str)
    ):
        return "Error inspecting API schema: document is not a recognized OpenAPI/Swagger object."
    paths = document.get("paths", {})
    endpoints = []
    if isinstance(paths, dict):
        for path, operations in paths.items():
            if not isinstance(operations, dict):
                continue
            for method, details in operations.items():
                if method.casefold() not in {"get", "post", "put", "patch", "delete", "head", "options"}:
                    continue
                details = details if isinstance(details, dict) else {}
                endpoints.append({
                    "path": path,
                    "method": method.upper(),
                    "summary": details.get("summary"),
                    "operation_id": details.get("operationId"),
                })
    info = document.get("info", {})
    return {
        "url": response["url"],
        "specification": document.get("openapi") or document.get("swagger"),
        "title": info.get("title") if isinstance(info, dict) else None,
        "version": info.get("version") if isinstance(info, dict) else None,
        "endpoint_count": len(endpoints),
        "endpoints": endpoints[:500],
        "truncated": len(endpoints) > 500,
    }


def json_validator(document_text: str, schema_text: str) -> dict[str, object] | str:
    """Validate JSON against a bounded subset of JSON Schema without extra packages."""
    if len(document_text) > 1_000_000 or len(schema_text) > 100_000:
        return "Error validating JSON: document or schema exceeds the size limit."
    try:
        document = json.loads(document_text)
        schema = json.loads(schema_text)
    except json.JSONDecodeError as error:
        return f"Error validating JSON: {error}"
    if not isinstance(schema, dict):
        return "Error validating JSON: schema must be a JSON object."
    errors = []

    def validate(value, rule, path, depth=0):
        if depth > 32:
            errors.append(f"{path}: schema nesting limit exceeded")
            return
        if not isinstance(rule, dict):
            errors.append(f"{path}: schema rule must be an object")
            return
        expected = rule.get("type")
        type_matches = {
            "object": isinstance(value, dict),
            "array": isinstance(value, list),
            "string": isinstance(value, str),
            "number": isinstance(value, (int, float)) and not isinstance(value, bool),
            "integer": isinstance(value, int) and not isinstance(value, bool),
            "boolean": isinstance(value, bool),
            "null": value is None,
        }
        if expected is not None and (
            not isinstance(expected, str) or expected not in type_matches
        ):
            errors.append(f"{path}: unsupported schema type {expected!r}")
            return
        if expected in type_matches and not type_matches[expected]:
            errors.append(f"{path}: expected {expected}")
            return
        if "enum" in rule:
            if not isinstance(rule["enum"], list):
                errors.append(f"{path}: enum must be an array")
            elif value not in rule["enum"]:
                errors.append(f"{path}: value is not in enum")
        if isinstance(value, dict):
            required = rule.get("required", [])
            if isinstance(required, list):
                for name in required:
                    if not isinstance(name, str):
                        errors.append(f"{path}: required entries must be strings")
                    elif name not in value:
                        errors.append(f"{path}: missing required property {name!r}")
            properties = rule.get("properties", {})
            if isinstance(properties, dict):
                for name, child_rule in properties.items():
                    if name in value:
                        validate(value[name], child_rule, f"{path}.{name}", depth + 1)
            if rule.get("additionalProperties") is False and isinstance(properties, dict):
                for name in value.keys() - properties.keys():
                    errors.append(f"{path}: unexpected property {name!r}")
        if isinstance(value, list) and isinstance(rule.get("items"), dict):
            for index, item in enumerate(value[:10000]):
                validate(item, rule["items"], f"{path}[{index}]", depth + 1)
        if isinstance(value, str):
            if isinstance(rule.get("minLength"), int) and len(value) < rule["minLength"]:
                errors.append(f"{path}: shorter than minLength")
            if isinstance(rule.get("maxLength"), int) and len(value) > rule["maxLength"]:
                errors.append(f"{path}: longer than maxLength")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if isinstance(rule.get("minimum"), (int, float)) and value < rule["minimum"]:
                errors.append(f"{path}: below minimum")
            if isinstance(rule.get("maximum"), (int, float)) and value > rule["maximum"]:
                errors.append(f"{path}: above maximum")

    validate(document, schema, "$")
    return {
        "valid": not errors,
        "errors": errors[:200],
        "truncated": len(errors) > 200,
        "supported_keywords": [
            "type", "required", "properties", "additionalProperties", "items",
            "enum", "minLength", "maxLength", "minimum", "maximum",
        ],
    }


def api_tester(url: str, method: str = "GET") -> dict[str, object] | str:
    """Make one public, unauthenticated GET or HEAD request to inspect an API response."""
    if method.upper() not in {"GET", "HEAD"}:
        return "Error testing API: only GET and HEAD are supported; request bodies and credentials are disabled."
    try:
        response = _public_http_request(url, method=method, max_bytes=500_000)
    except (ValueError, RuntimeError) as error:
        return f"Error testing API: {error}"
    content_type = response["headers"].get("Content-Type", "")
    body = bytes(response["content"]).decode("utf-8", errors="replace")
    return {
        "url": response["url"],
        "method": method.upper(),
        "status_code": response["status_code"],
        "headers": {
            key: value for key, value in response["headers"].items()
            if key.casefold() in {"content-type", "content-length", "allow", "cache-control"}
        },
        "body_preview": body[:5000] if "text" in content_type or "json" in content_type else None,
        "bytes_read": len(response["content"]),
    }


def documentation_search(query: str, limit: int = 8) -> dict[str, object] | str:
    """Search public web results for technical documentation."""
    return search_web(f"{query.strip()} official documentation", limit=limit)


def create_task_plan(task: str) -> dict[str, object] | str:
    """Turn a complex request into a small, ordered implementation checklist."""
    if not task.strip():
        return "Error creating task plan: task must not be empty."
    normalized = " ".join(task.split())
    steps = [
        {"id": 1, "title": "Inspect relevant files and existing patterns", "status": "pending"},
        {"id": 2, "title": "Define the smallest change that satisfies the request", "status": "pending"},
        {"id": 3, "title": "Implement the change while preserving unrelated behavior", "status": "pending"},
        {"id": 4, "title": "Run focused checks and review the resulting diff", "status": "pending"},
    ]
    if re.search(r"\b(test|bug|error|crash|diagnos)\w*\b", normalized, re.IGNORECASE):
        steps.insert(1, {
            "id": 2,
            "title": "Reproduce the reported behavior and capture a failing case",
            "status": "pending",
        })
        for index, step in enumerate(steps, start=1):
            step["id"] = index
    return {"task": normalized, "steps": steps, "source": "deterministic checklist template"}


def task_tracker(
    action: str = "list",
    title: str = "",
    task_id: str = "",
    status: str = "pending",
    description: str = "",
) -> dict[str, object] | str:
    """Persist and update a local checklist of pending and completed tasks."""
    state = _load_tool_state()
    tasks = state.get("tasks", [])
    if not isinstance(tasks, list):
        raise ValueError("Saved task tracker state must be a list.")
    selected_action = action.casefold()
    if selected_action == "add":
        if not title.strip():
            return "Error adding task: title is required."
        task = {
            "id": uuid.uuid4().hex[:12],
            "title": title.strip()[:300],
            "description": description[:2000],
            "status": "pending",
            "created_at": datetime.now().astimezone().isoformat(),
            "updated_at": datetime.now().astimezone().isoformat(),
        }
        tasks.append(task)
        state["tasks"] = tasks[-500:]
        _save_tool_state(state)
        return {"task": task}
    if selected_action == "update":
        if status not in {"pending", "in_progress", "done", "blocked"}:
            return "Error updating task: status must be pending, in_progress, done, or blocked."
        task = next(
            (item for item in tasks if isinstance(item, dict) and item.get("id") == task_id),
            None,
        )
        if task is None:
            return f"Error updating task: no saved task has id {task_id!r}."
        task["status"] = status
        task["updated_at"] = datetime.now().astimezone().isoformat()
        if title.strip():
            task["title"] = title.strip()[:300]
        if description:
            task["description"] = description[:2000]
        state["tasks"] = tasks
        _save_tool_state(state)
        return {"task": task}
    if selected_action != "list":
        return "action must be 'add', 'update', or 'list'."
    return {"count": len(tasks), "tasks": tasks[-200:]}


def task_checkpoint(
    action: str = "save",
    title: str = "",
    summary: str = "",
    task_id: str = "",
) -> dict[str, object] | str:
    """Save or list concise local progress checkpoints."""
    state = _load_tool_state()
    checkpoints = state.get("checkpoints", [])
    if not isinstance(checkpoints, list):
        raise ValueError("Saved checkpoints must be a list.")
    if action.casefold() == "save":
        if not title.strip() or not summary.strip():
            return "Error saving checkpoint: title and summary are required."
        checkpoint = {
            "id": uuid.uuid4().hex[:12],
            "task_id": task_id[:100],
            "title": title.strip()[:300],
            "summary": summary[:8000],
            "created_at": datetime.now().astimezone().isoformat(),
        }
        checkpoints.append(checkpoint)
        state["checkpoints"] = checkpoints[-500:]
        _save_tool_state(state)
        return {"checkpoint": checkpoint}
    if action.casefold() == "list":
        matching = [
            item for item in checkpoints
            if not task_id or (isinstance(item, dict) and item.get("task_id") == task_id)
        ]
        return {"count": len(matching), "checkpoints": matching[-100:]}
    return "action must be 'save' or 'list'."


def verify_output(
    file_path: str,
    expected_patterns: list[str] | None = None,
    expected_format: str = "auto",
) -> dict[str, object] | str:
    """Check artifact existence, readability, selected syntax, and required text."""
    target = Path(file_path).expanduser().resolve()
    if not target.is_file():
        return f"Error verifying output: file does not exist: {target}"
    try:
        if target.stat().st_size > 2_000_000:
            return "Error verifying output: file exceeds the 2 MB inspection limit."
        content = target.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as error:
        return f"Error verifying output: {error}"
    selected_format = expected_format.casefold()
    if selected_format == "auto":
        selected_format = {
            ".py": "python", ".pyi": "python", ".json": "json",
        }.get(target.suffix.casefold(), "text")
    syntax_error = None
    if selected_format == "python":
        try:
            compile(content, str(target), "exec", dont_inherit=True)
        except SyntaxError as error:
            syntax_error = f"{error.msg} at line {error.lineno}"
    elif selected_format == "json":
        try:
            json.loads(content)
        except json.JSONDecodeError as error:
            syntax_error = f"{error.msg} at line {error.lineno}, column {error.colno}"
    elif selected_format != "text":
        return "Error verifying output: expected_format must be auto, python, json, or text."
    missing = [pattern for pattern in (expected_patterns or []) if pattern not in content]
    return {
        "file": str(target),
        "exists": True,
        "bytes": target.stat().st_size,
        "format": selected_format,
        "valid": syntax_error is None and not missing,
        "syntax_error": syntax_error,
        "missing_patterns": missing,
    }


def self_test(directory: str = ".", file_path: str = "") -> dict[str, object] | str:
    """Run focused syntax validation for a file or the project's discovered test suite."""
    if file_path.strip():
        result = check_syntax(file_path)
        return {"mode": "syntax", "result": result}
    return {"mode": "tests", "result": run_tests(directory=directory)}


def solution_compare(
    candidates: list[str], language: str = "python"
) -> dict[str, object] | str:
    """Compare two or three solution drafts by syntax and transparent complexity heuristics."""
    if not 2 <= len(candidates) <= 3:
        return "Error comparing solutions: provide two or three candidate strings."
    results = []
    for index, candidate in enumerate(candidates, start=1):
        if len(candidate) > 50000:
            return f"Error comparing solutions: candidate {index} exceeds 50,000 characters."
        complexity = 0
        syntax_error = None
        if language.casefold() == "python":
            try:
                tree = ast.parse(candidate)
                complexity = sum(
                    isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.Match))
                    for node in ast.walk(tree)
                )
            except SyntaxError as error:
                syntax_error = f"{error.msg} at line {error.lineno}"
                complexity = 10000
        else:
            complexity = len(re.findall(r"\b(if|for|while|switch|case|catch)\b", candidate))
        results.append({
            "candidate": index,
            "characters": len(candidate),
            "lines": len(candidate.splitlines()),
            "branch_constructs": complexity,
            "syntax_error": syntax_error,
            "heuristic_score": complexity * 10 + len(candidate) / 1000,
        })
    ranked = sorted(results, key=lambda item: (
        item["syntax_error"] is not None, item["heuristic_score"]
    ))
    return {
        "language": language,
        "candidates": results,
        "heuristic_ranking": [item["candidate"] for item in ranked],
        "note": "Complexity metrics do not establish correctness, performance, or suitability.",
    }


def benchmark_solutions(
    candidates: list[str], timeout: int = 5
) -> dict[str, object] | str:
    """Run up to three Python snippets in temporary directories and record runtime results."""
    if not 1 <= len(candidates) <= 3:
        return "Error benchmarking solutions: provide one to three candidate strings."
    timeout = max(1, min(timeout, 30))
    results = []
    for index, candidate in enumerate(candidates, start=1):
        if len(candidate) > 50000:
            return f"Error benchmarking solutions: candidate {index} exceeds 50,000 characters."
        try:
            compile(candidate, f"candidate_{index}.py", "exec")
        except SyntaxError as error:
            results.append({
                "candidate": index,
                "return_code": None,
                "error": f"SyntaxError: {error.msg} at line {error.lineno}",
            })
            continue
        with tempfile.TemporaryDirectory(prefix="racer-benchmark-") as directory:
            script = Path(directory, "candidate.py")
            script.write_text(candidate, encoding="utf-8")
            started = time.perf_counter()
            try:
                completed = subprocess.run(
                    [sys.executable, str(script)],
                    cwd=directory,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
                elapsed = time.perf_counter() - started
                results.append({
                    "candidate": index,
                    "return_code": completed.returncode,
                    "seconds": round(elapsed, 6),
                    "stdout": completed.stdout[-2000:],
                    "stderr": completed.stderr[-2000:],
                })
            except subprocess.TimeoutExpired:
                results.append({"candidate": index, "timed_out": True, "timeout_seconds": timeout})
    return {
        "results": results,
        "note": "Snippets execute as local Python processes; temporary working files are isolated, but this is not a security sandbox.",
    }


def knowledge_store(
    title: str, content: str, tags: list[str] | None = None
) -> dict[str, object] | str:
    """Save a concise reusable note in local Racer-Doer tool state."""
    if not title.strip() or not content.strip():
        return "Error storing knowledge: title and content are required."
    if len(content) > 12000:
        return "Error storing knowledge: content exceeds 12,000 characters."
    state = _load_tool_state()
    entries = state.get("knowledge", [])
    if not isinstance(entries, list):
        raise ValueError("Saved knowledge must be a list.")
    entry = {
        "id": uuid.uuid4().hex[:12],
        "title": title.strip()[:300],
        "content": content,
        "tags": [tag[:100] for tag in (tags or [])[:30]],
        "created_at": datetime.now().astimezone().isoformat(),
    }
    entries.append(entry)
    state["knowledge"] = entries[-1000:]
    _save_tool_state(state)
    return {"stored": entry}


def knowledge_retrieve(query: str, limit: int = 10) -> dict[str, object] | str:
    """Retrieve saved local notes using simple term-overlap ranking."""
    if not query.strip():
        return "Error retrieving knowledge: query must not be empty."
    state = _load_tool_state()
    entries = state.get("knowledge", [])
    if not isinstance(entries, list):
        raise ValueError("Saved knowledge must be a list.")
    terms = set(re.findall(r"\w+", query.casefold()))
    ranked = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        haystack = " ".join([
            str(entry.get("title", "")),
            str(entry.get("content", "")),
            " ".join(entry.get("tags", [])) if isinstance(entry.get("tags"), list) else "",
        ]).casefold()
        score = sum(term in haystack for term in terms)
        if score:
            ranked.append((score, entry))
    ranked.sort(key=lambda result: (-result[0], result[1].get("created_at", "")))
    selected = [
        {"score": score, "entry": entry}
        for score, entry in ranked[:max(1, min(limit, 50))]
    ]
    return {"query": query, "matches": selected, "count": len(selected)}

def content_rag_search(query: str, limit: int = 8) -> dict[str, object] | str:
    """Retrieve relevant text chunks from files under the app's content directory."""
    if not query.strip():
        return "Error searching content: query must not be empty."
    if not content_directory.is_dir():
        return {
            "query": query,
            "source_directory": str(content_directory),
            "matches": [],
            "count": 0,
            "notice": "The content directory does not exist yet.",
        }

    query_terms = set(re.findall(r"\w+", query.casefold()))
    if not query_terms:
        return "Error searching content: query must contain searchable text."
    ranked = []
    errors = []
    files_scanned = 0
    max_files = 1000
    max_file_bytes = 2_000_000
    max_total_bytes = 20_000_000
    total_bytes_read = 0
    chunk_size = 1200
    overlap = 200
    try:
        for path in sorted(content_directory.rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            if files_scanned >= max_files:
                errors.append(f"Stopped after the {max_files}-file scan limit.")
                break
            files_scanned += 1
            try:
                file_size = path.stat().st_size
                if file_size > max_file_bytes:
                    errors.append(f"Skipped {path}: file exceeds {max_file_bytes} bytes.")
                    continue
                if total_bytes_read + file_size > max_total_bytes:
                    errors.append(
                        f"Stopped at the {max_total_bytes}-byte total content scan limit."
                    )
                    break
                text = path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeError) as error:
                errors.append(f"Skipped {path}: {error}")
                continue
            total_bytes_read += file_size

            title_terms = set(re.findall(r"\w+", path.stem.casefold()))
            start = 0
            while start < len(text):
                end = min(start + chunk_size, len(text))
                if end < len(text):
                    boundary = text.rfind(" ", start, end)
                    if boundary > start + chunk_size // 2:
                        end = boundary
                chunk = text[start:end]
                term_counts = {}
                for term in re.findall(r"\w+", chunk.casefold()):
                    if term in query_terms:
                        term_counts[term] = min(3, term_counts.get(term, 0) + 1)
                if term_counts:
                    score = sum(min(count, 3) for count in term_counts.values())
                    score += 2 * len(query_terms & title_terms)
                    score += len(term_counts) / len(query_terms)
                    ranked.append({
                        "score": round(score, 3),
                        "source": str(path.relative_to(content_directory)),
                        "line": text.count("\n", 0, start) + 1,
                        "text": " ".join(chunk.split()),
                    })
                if end >= len(text):
                    break
                start = max(start + 1, end - overlap)
    except OSError as error:
        return f"Error searching content directory {content_directory}: {error}"

    ranked.sort(key=lambda result: (-result["score"], result["source"], result["line"]))
    selected = ranked[:max(1, min(limit, 20))]
    return {
        "query": query,
        "source_directory": str(content_directory),
        "files_scanned": files_scanned,
        "matches": selected,
        "count": len(selected),
        "scan_errors": errors,
    }


def environment_setup(directory: str = ".", environment_path: str = ".venv") -> dict[str, object] | str:
    """Create a new project virtual environment without installing project packages."""
    root = Path(directory).expanduser().resolve()
    if not root.is_dir():
        return f"Error setting up environment: not a project directory: {root}"
    target = (root / environment_path).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return "Error setting up environment: environment_path must remain inside the project directory."
    if target.exists():
        return f"Error setting up environment: target already exists: {target}"
    try:
        venv.EnvBuilder(with_pip=True, clear=False).create(target)
    except (OSError, subprocess.SubprocessError) as error:
        return f"Error creating virtual environment at {target}: {error}"
    python_path = target / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    return {
        "environment": str(target),
        "python_executable": str(python_path),
        "packages_installed": False,
    }


def artifact_inspector(file_path: str, include_preview: bool = False) -> dict[str, object] | str:
    """Inspect an output file's size, checksum, syntax, and optional short text preview."""
    target = Path(file_path).expanduser().resolve()
    if not target.is_file():
        return f"Error inspecting artifact: file does not exist: {target}"
    try:
        size = target.stat().st_size
        if size > 2_000_000:
            return "Error inspecting artifact: file exceeds the 2 MB inspection limit."
        content = target.read_bytes()
    except OSError as error:
        return f"Error inspecting artifact: {error}"
    result: dict[str, object] = {
        "file": str(target),
        "size_bytes": size,
        "sha256": hashlib.sha256(content).hexdigest(),
        "extension": target.suffix.casefold(),
    }
    if target.suffix.casefold() in {".py", ".pyi"}:
        try:
            compile(content.decode("utf-8-sig"), str(target), "exec", dont_inherit=True)
            result["syntax_valid"] = True
        except (UnicodeError, SyntaxError) as error:
            result["syntax_valid"] = False
            result["syntax_error"] = str(error)
    elif target.suffix.casefold() == ".json":
        try:
            json.loads(content.decode("utf-8-sig"))
            result["syntax_valid"] = True
        except (UnicodeError, json.JSONDecodeError) as error:
            result["syntax_valid"] = False
            result["syntax_error"] = str(error)
    if include_preview:
        result["preview"] = content[:1000].decode("utf-8", errors="replace")
    return result


def model_capabilities(model: str) -> dict[str, object] | str:
    """Inspect local Ollama model metadata and reported capabilities."""
    details = ollama.show(model)
    if isinstance(details, dict):
        data = details
    elif hasattr(details, "model_dump"):
        data = details.model_dump()
    else:
        data = {
            key: getattr(details, key)
            for key in ("capabilities", "details", "model_info", "license")
            if hasattr(details, key)
        }
    model_details = data.get("details", {})
    if hasattr(model_details, "model_dump"):
        model_details = model_details.model_dump()
    if not isinstance(model_details, dict):
        model_details = {}
    capabilities = data.get("capabilities", [])
    model_info = data.get("model_info", {})
    return {
        "model": model,
        "capabilities": capabilities,
        "family": model_details.get("family"),
        "parameter_size": model_details.get("parameter_size"),
        "model_info_keys": sorted(model_info)[:100] if isinstance(model_info, dict) else [],
        "license_present": bool(data.get("license")),
    }


def model_benchmark(
    prompt: str, models: list[str], max_output_tokens: int = 128
) -> dict[str, object] | str:
    """Run one identical bounded prompt against up to three installed Ollama models."""
    selected_models = models[:3]
    if not selected_models:
        return "Error benchmarking models: provide at least one model name."
    if len(prompt) > 4000:
        return "Error benchmarking models: prompt exceeds 4,000 characters."
    output_limit = max(16, min(max_output_tokens, 512))
    results = []
    for model in selected_models:
        started = time.perf_counter()
        try:
            response = ollama.generate(
                model=model,
                prompt=prompt,
                options={"num_predict": output_limit},
            )
        except ollama.ResponseError as error:
            results.append({"model": model, "error": f"{type(error).__name__}: {error}"})
            continue
        results.append({
            "model": model,
            "seconds": round(time.perf_counter() - started, 3),
            "prompt_tokens": getattr(response, "prompt_eval_count", None),
            "output_tokens": getattr(response, "eval_count", None),
            "response_preview": str(getattr(response, "response", ""))[:1500],
        })
    return {
        "prompt_characters": len(prompt),
        "results": results,
        "note": "Measured locally; results vary with model loading, hardware, and cache state.",
    }


def model_router(task: str) -> dict[str, object] | str:
    """Recommend an installed Ollama model using task complexity and model size."""
    models = ollama_model_list()
    if not models:
        return "Error routing model: no Ollama models are installed."
    ranked = sorted(models, key=lambda model: model["size_bytes"])
    simple = bool(re.search(r"\b(quick|simple|short|summarize|greeting)\b", task, re.IGNORECASE))
    selected = ranked[0] if simple else ranked[-1]
    return {
        "task": task[:500],
        "recommended_model": selected["model"],
        "reason": "Smallest installed model selected for a simple task."
        if simple else "Largest installed model selected as a heuristic for a complex task.",
        "available_models": [model["model"] for model in ranked],
    }


def token_estimator(text: str) -> dict[str, object]:
    """Estimate token count using character and word heuristics, not a model tokenizer."""
    words = len(re.findall(r"\S+", text))
    estimate = max(words, round(len(text) / 4))
    return {
        "characters": len(text),
        "whitespace_words": words,
        "estimated_tokens": estimate,
        "method": "max(whitespace word count, characters / 4)",
        "exact": False,
    }


def context_inspector(include_preview: bool = False) -> dict[str, object]:
    """Inspect the active persisted conversation and total chat count."""
    if not chat_history_file.exists():
        messages, summary = [], ""
        chat_count = 0
        active_chat_id = None
        active_chat_title = None
    else:
        try:
            saved_state = json.loads(chat_history_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            return {
                "error": f"Could not inspect persisted conversation history: {error}",
                "source": str(chat_history_file),
            }
        if not isinstance(saved_state, dict):
            return {
                "error": "Persisted conversation history is not a JSON object.",
                "source": str(chat_history_file),
            }
        if "chats" in saved_state:
            saved_chats = saved_state.get("chats")
            active_chat_id = saved_state.get("active_chat_id")
            if not isinstance(saved_chats, list):
                return {
                    "error": "Persisted chat manager has an invalid chat list.",
                    "source": str(chat_history_file),
                }
            active_chat = next(
                (
                    chat for chat in saved_chats
                    if isinstance(chat, dict) and chat.get("id") == active_chat_id
                ),
                None,
            )
            if active_chat is None:
                return {
                    "error": "Persisted chat manager has no valid active chat.",
                    "source": str(chat_history_file),
                }
            messages = active_chat.get("messages", [])
            summary = active_chat.get("context_summary", "")
            active_chat_title = active_chat.get("title")
            chat_count = len(saved_chats)
        else:
            messages = saved_state.get("messages", [])
            summary = saved_state.get("context_summary", "")
            chat_count = 1
            active_chat_id = None
            active_chat_title = None
        if not isinstance(messages, list) or not isinstance(summary, str):
            return {
                "error": "Persisted conversation history has an invalid structure.",
                "source": str(chat_history_file),
            }
    roles = {}
    if any(not isinstance(message, dict) for message in messages):
        return {
            "error": "Persisted conversation history contains an invalid message entry.",
            "source": str(chat_history_file),
        }
    for message in messages:
        role = message.get("role", "unknown")
        roles[role] = roles.get(role, 0) + 1
    result = {
        "source": str(chat_history_file),
        "persisted_message_count": len(messages),
        "messages_by_role": roles,
        "context_summary_characters": len(summary),
        "persisted_content_characters": sum(len(str(item.get("content", ""))) for item in messages),
        "chat_count": chat_count,
        "active_chat_id": active_chat_id,
        "active_chat_title": active_chat_title,
        "note": "Reports the active persisted chat; unsaved in-flight stage messages are not exposed.",
    }
    if include_preview:
        result["summary_preview"] = summary[:1000]
    return result


def tool_usage_analyzer() -> dict[str, object]:
    """Analyze current-turn tool counts, success rates, and stage distribution."""
    tools = {}
    stages = {}
    for activity in tool_activity:
        name = activity.get("tool")
        stage = activity.get("step")
        if not isinstance(name, str):
            continue
        entry = tools.setdefault(name, {"calls": 0, "successes": 0, "failures": 0})
        entry["calls"] += 1
        if activity.get("succeeded"):
            entry["successes"] += 1
        else:
            entry["failures"] += 1
        if isinstance(stage, str):
            stages[stage] = stages.get(stage, 0) + 1
    ranked = sorted(
        tools.items(),
        key=lambda item: (-item[1]["calls"], -item[1]["successes"], item[0].casefold()),
    )
    return {
        "scope": "current turn",
        "tools": tools,
        "most_used": [name for name, _ in ranked[:10]],
        "calls_by_stage": stages,
        "duration_metrics": None,
        "duration_note": "The existing tool event records do not capture execution durations.",
    }


def prompt_version_manager(
    action: str = "list", prompt_name: str = "", version_id: str = ""
) -> dict[str, object] | str:
    """Snapshot and retrieve local versions of configured system-message templates."""
    state = _load_tool_state()
    versions = state.get("prompt_versions", [])
    if not isinstance(versions, list):
        raise ValueError("Saved prompt versions must be a list.")
    selected_action = action.casefold()
    if selected_action == "snapshot":
        prompts = load_system_messages()
        if prompt_name and prompt_name not in prompts:
            return f"Error snapshotting prompts: unknown template {prompt_name!r}."
        snapshot = {
            "id": uuid.uuid4().hex[:12],
            "created_at": datetime.now().astimezone().isoformat(),
            "templates": {prompt_name: prompts[prompt_name]} if prompt_name else prompts,
        }
        versions.append(snapshot)
        state["prompt_versions"] = versions[-100:]
        _save_tool_state(state)
        return {"snapshot": snapshot}
    if selected_action == "get":
        match = next(
            (item for item in versions if isinstance(item, dict) and item.get("id") == version_id),
            None,
        )
        return {"version": match} if match else f"No saved prompt version has id {version_id!r}."
    if selected_action == "list":
        return {
            "versions": [
                {"id": item.get("id"), "created_at": item.get("created_at"),
                 "template_names": sorted(item.get("templates", {}))}
                for item in versions if isinstance(item, dict)
            ]
        }
    return "action must be 'snapshot', 'get', or 'list'."


def response_evaluator(response: str, criteria: list[str]) -> dict[str, object] | str:
    """Check explicit, machine-verifiable response criteria and flag subjective ones."""
    if not criteria:
        return "Error evaluating response: provide at least one criterion."
    results = []
    for criterion in criteria[:50]:
        normalized = criterion.strip()
        lowered = normalized.casefold()
        if lowered.startswith("contains:"):
            phrase = normalized.partition(":")[2].strip()
            passed = phrase.casefold() in response.casefold()
            results.append({"criterion": normalized, "passed": passed})
        elif lowered.startswith("not_contains:"):
            phrase = normalized.partition(":")[2].strip()
            passed = phrase.casefold() not in response.casefold()
            results.append({"criterion": normalized, "passed": passed})
        elif lowered == "non_empty":
            results.append({"criterion": normalized, "passed": bool(response.strip())})
        elif lowered == "valid_json":
            try:
                json.loads(response)
                passed = True
            except json.JSONDecodeError:
                passed = False
            results.append({"criterion": normalized, "passed": passed})
        elif lowered.startswith("max_words:") or lowered.startswith("min_words:"):
            mode, _, raw_count = lowered.partition(":")
            try:
                count = int(raw_count)
            except ValueError:
                return f"Error evaluating response: invalid word-count criterion {normalized!r}."
            word_count = len(response.split())
            passed = word_count <= count if mode == "max_words" else word_count >= count
            results.append({"criterion": normalized, "passed": passed, "word_count": word_count})
        else:
            results.append({
                "criterion": normalized,
                "passed": None,
                "requires_human_judgment": True,
            })
    verified = [item["passed"] for item in results if item["passed"] is not None]
    return {
        "criteria": results,
        "verifiable_pass_rate": sum(verified) / len(verified) if verified else None,
        "all_verifiable_passed": all(verified) if verified else None,
        "note": "Subjective criteria are identified, not scored automatically.",
    }


def agent_performance_report() -> dict[str, object]:
    """Summarize current-turn tool reliability and stage activity."""
    usage = tool_usage_analyzer()
    calls = sum(item["calls"] for item in usage["tools"].values())
    successes = sum(item["successes"] for item in usage["tools"].values())
    failures = sum(item["failures"] for item in usage["tools"].values())
    return {
        "scope": usage["scope"],
        "total_tool_calls": calls,
        "successful_calls": successes,
        "failed_calls": failures,
        "success_rate": successes / calls if calls else None,
        "calls_by_stage": usage["calls_by_stage"],
        "most_used_tools": usage["most_used"],
        "note": "Tool-level metrics only; answer quality and execution time are not recorded.",
    }


def tool_recommender(task: str) -> dict[str, object] | str:
    """Recommend registered tools from task keywords without executing them."""
    if not task.strip():
        return "Error recommending tools: task must not be empty."
    suggestions = {
        "syntax": ["check_syntax", "verify_output"],
        "test": ["run_tests", "self_test"],
        "dependency": ["analyze_dependencies", "dependency_conflict_checker", "generate_requirements"],
        "project": ["project_map", "project_analyzer", "project_health_check"],
        "debug": ["traceback_analyzer", "debug_variable", "error_history"],
        "performance": ["profile_code", "memory_profiler", "benchmark_solutions"],
        "git": ["git_status", "git_diff", "git_log", "git_diff_staged"],
        "web": ["search_web", "extract_webpage", "documentation_search"],
        "environment": ["system_info", "python_environment_list", "environment_setup"],
        "model": ["ollama_model_list", "model_capabilities", "model_router"],
        "artifact": ["artifact_inspector", "verify_output"],
    }
    lowered = task.casefold()
    recommended = []
    for keyword, names in suggestions.items():
        if keyword in lowered:
            recommended.extend(names)
    return {
        "task": task[:500],
        "recommended_tools": list(dict.fromkeys(recommended)) or [
            "project_analyzer", "symbol_search", "verify_output"
        ],
        "execution_performed": False,
    }


def register_tool(function, steps):
    """Register a Python function for the pondering, thinking, or reforming step."""
    if not callable(function) or not getattr(function, "__name__", None):
        raise TypeError("Tools must be named callable functions.")

    selected_steps = {steps} if isinstance(steps, str) else set(steps)
    invalid_steps = selected_steps - tool_steps
    if invalid_steps:
        raise ValueError(
            f"Unsupported tool steps: {', '.join(sorted(invalid_steps))}. "
            f"Choose from: {', '.join(sorted(tool_steps))}."
        )
    if not selected_steps:
        raise ValueError("Register a tool for at least one step.")
    if function.__name__ in registered_tools:
        raise ValueError(f"A tool named {function.__name__!r} is already registered.")

    registered_tools[function.__name__] = {
        "function": function,
        "steps": selected_steps,
    }


def model_failure_response(error, step):
    """Report an Ollama API failure without terminating the chat loop."""
    error_text = str(error)
    tool_activity.append({
        "step": step,
        "tool": "ollama.chat",
        "arguments": "",
        "result": error_text[:1500],
        "succeeded": False,
    })
    ui.print_info(f"Model request failed: {error_text}")
    return {
        "message": {
            "content": f"Model request failed ({type(error).__name__}): {error_text}",
        },
    }









register_tool(terminalCommand, steps={"pondering", "thinking", "reforming"})
register_tool(sha256_hash, steps={"pondering", "thinking", "evaluating", "reforming"})
register_tool(read_file, steps={"pondering", "thinking", "evaluating", "reforming"})
register_tool(write_file, steps={"thinking", "reforming"})
register_tool(run_python_code, steps={"thinking", "reforming"})
register_tool(list_directory, steps={"pondering", "thinking", "evaluating", "reforming"})
register_tool(find_files, steps={"pondering", "thinking", "evaluating", "reforming"})
register_tool(search_file_contents, steps={"pondering", "thinking", "evaluating", "reforming"})
register_tool(file_exists, steps={"pondering", "thinking", "evaluating", "reforming"})
register_tool(get_file_info, steps={"pondering", "thinking", "evaluating", "reforming"})
register_tool(create_directory, steps={"thinking", "reforming"})
register_tool(append_file, steps={"thinking", "reforming"})
register_tool(copy_file, steps={"thinking", "reforming"})
register_tool(git_status, steps={"pondering", "thinking", "evaluating", "reforming"})
register_tool(git_diff, steps={"pondering", "thinking", "evaluating", "reforming"})
register_tool(get_python_version, steps={"pondering", "thinking", "evaluating", "reforming"})
register_tool(getrequest, steps={"pondering", "thinking", "evaluating", "reforming"})
register_tool(postrequest, steps={"thinking","reforming"})
register_tool(generate, steps={"pondering", "thinking", "evaluating", "reforming"})
register_tool(inspect_python_file, steps=tool_steps)
register_tool(analyze_dependencies, steps=tool_steps)
register_tool(check_syntax, steps=tool_steps)
register_tool(project_map, steps=tool_steps)
register_tool(entrypoint_finder, steps=tool_steps)
register_tool(config_inspector, steps=tool_steps)
register_tool(traceback_analyzer, steps=tool_steps)
register_tool(ollama_model_list, steps=tool_steps)
register_tool(tool_success_tracker, steps=tool_steps)
register_tool(install_package, steps={"thinking", "reforming"})
register_tool(run_tests, steps={"thinking", "evaluating", "reforming"})
register_tool(profile_code, steps={"thinking", "reforming"})
register_tool(compare_files, steps=tool_steps)
register_tool(find_duplicates, steps=tool_steps)
register_tool(format_code, steps={"thinking", "reforming"})
register_tool(generate_requirements, steps={"thinking", "reforming"})
register_tool(error_history, steps={"thinking", "reforming"})
register_tool(debug_variable, steps=tool_steps)
register_tool(memory_profiler, steps={"thinking", "reforming"})
register_tool(repair_imports, steps={"thinking", "reforming"})
register_tool(dependency_conflict_checker, steps=tool_steps)
register_tool(code_risk_analyzer, steps=tool_steps)
register_tool(regression_detector, steps=tool_steps)
register_tool(dependency_graph, steps=tool_steps)
register_tool(project_language_stats, steps=tool_steps)
register_tool(unused_code_detector, steps=tool_steps)
register_tool(symbol_search, steps=tool_steps)
register_tool(project_analyzer, steps=tool_steps)
register_tool(project_documentation, steps=tool_steps)
register_tool(project_health_check, steps=tool_steps)
register_tool(system_info, steps=tool_steps)
register_tool(disk_usage, steps=tool_steps)
register_tool(environment_variables, steps=tool_steps)
register_tool(installed_programs, steps=tool_steps)
register_tool(process_list, steps=tool_steps)
register_tool(process_monitor, steps=tool_steps)
register_tool(network_status, steps=tool_steps)
register_tool(service_status, steps=tool_steps)
register_tool(gpu_info, steps=tool_steps)
register_tool(python_environment_list, steps=tool_steps)
register_tool(port_scanner, steps=tool_steps)
register_tool(ollama_model_recommender, steps=tool_steps)
register_tool(git_log, steps=tool_steps)
register_tool(git_branch_list, steps=tool_steps)
register_tool(git_create_branch, steps={"thinking", "reforming"})
register_tool(git_commit, steps={"thinking", "reforming"})
register_tool(git_restore_file, steps={"thinking", "reforming"})
register_tool(git_stash, steps={"thinking", "reforming"})
register_tool(git_show_commit, steps=tool_steps)
register_tool(git_diff_staged, steps=tool_steps)
register_tool(git_blame, steps=tool_steps)
register_tool(git_rollback, steps={"thinking", "reforming"})
register_tool(search_web, steps=tool_steps)
register_tool(extract_webpage, steps=tool_steps)
register_tool(extract_links, steps=tool_steps)
register_tool(extract_metadata, steps=tool_steps)
register_tool(download_file, steps={"thinking", "reforming"})
register_tool(check_url, steps=tool_steps)
register_tool(api_schema_inspector, steps=tool_steps)
register_tool(json_validator, steps=tool_steps)
register_tool(api_tester, steps=tool_steps)
register_tool(documentation_search, steps=tool_steps)
register_tool(create_task_plan, steps=tool_steps)
register_tool(task_tracker, steps={"thinking", "reforming"})
register_tool(task_checkpoint, steps={"thinking", "reforming"})
register_tool(verify_output, steps=tool_steps)
register_tool(self_test, steps={"thinking", "evaluating", "reforming"})
register_tool(solution_compare, steps=tool_steps)
register_tool(benchmark_solutions, steps={"thinking", "reforming"})
register_tool(knowledge_store, steps={"thinking", "reforming"})
register_tool(knowledge_retrieve, steps=tool_steps)
register_tool(content_rag_search, steps=tool_steps)
register_tool(environment_setup, steps={"thinking", "reforming"})
register_tool(artifact_inspector, steps=tool_steps)
register_tool(model_capabilities, steps=tool_steps)
register_tool(model_benchmark, steps={"thinking", "reforming"})
register_tool(model_router, steps=tool_steps)
register_tool(token_estimator, steps=tool_steps)
register_tool(context_inspector, steps=tool_steps)
register_tool(tool_usage_analyzer, steps=tool_steps)
register_tool(prompt_version_manager, steps={"thinking", "reforming"})
register_tool(response_evaluator, steps={"evaluating"})
register_tool(agent_performance_report, steps=tool_steps)
register_tool(tool_recommender, steps=tool_steps)


def chat_with_tools(model, chat_messages, step):
    agent_name = {
        "pondering": "Pondering",
        "thinking": "Thinking",
        "evaluating": "Evaluating",
        "reforming": "Reforming",
    }.get(step, step.title())
    tools = [
        tool["function"]
        for tool in registered_tools.values()
        if step in tool["steps"]
    ]
    stage_messages = [
        {"role": "system", "content": system_messages["assistant_identity"]},
        *chat_messages,
    ]
    if not tools:
        try:
            return chat_with_trace(model, stage_messages, agent_name)
        except ollama.ResponseError as error:
            return model_failure_response(error, step)

    available_functions = {tool.__name__: tool for tool in tools}
    if step in {"thinking", "reforming"}:
        stage_messages.insert(0, {
            "role": "system",
            "content": system_messages["tool_guidance"],
        })
    max_tool_rounds = 8
    for _ in range(max_tool_rounds):
        try:
            response = chat_with_trace(
                model,
                stage_messages,
                agent_name,
                tools=tools,
            )
        except ollama.ResponseError as error:
            error_text = str(error)
            if (
                "invalid arguments in call to tool" in error_text.lower()
                or "repair failed to produce valid json arguments" in error_text.lower()
            ):
                tool_activity.append({
                    "step": step,
                    "tool": "ollama.chat",
                    "arguments": "",
                    "result": error_text[:1500],
                    "succeeded": False,
                })
                ui.print_info("Ollama rejected malformed tool-call JSON; asking the model to retry.")
                stage_messages.append({
                    "role": "system",
                    "content": system_messages["malformed_tool_call"].format(
                        error=error_text,
                    ),
                })
                continue
            return model_failure_response(error, step)
        tool_calls = response.message.tool_calls or []
        if not tool_calls:
            return response

        stage_messages.append(response.message)
        for tool_call in tool_calls:
            tool_name = tool_call.function.name
            function = available_functions.get(tool_name)
            arguments = tool_call.function.arguments
            result_text = None
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except json.JSONDecodeError as error:
                    result_text = (
                        f"Invalid JSON arguments for tool {tool_name!r}: {error}. "
                        "Send arguments as a JSON object."
                    )
            if arguments is None:
                arguments = {}
            if result_text is None and function is None:
                result_text = f"Tool {tool_name!r} is not available in the {step} step."
            elif result_text is None and not isinstance(arguments, dict):
                result_text = (
                    f"Invalid arguments for tool {tool_name!r}: expected a JSON object, "
                    f"received {type(arguments).__name__}."
                )
            elif result_text is None:
                tool_signature = None
                try:
                    tool_signature = inspect.signature(function)
                    tool_signature.bind(**arguments)
                except (TypeError, ValueError) as error:
                    expected = (
                        f"{tool_name}{tool_signature}"
                        if tool_signature is not None
                        else "a supported Python function signature"
                    )
                    result_text = (
                        f"Invalid arguments for tool {tool_name!r}: {error}. "
                        f"Expected signature: {expected}."
                    )
            tool_error = result_text is not None
            try:
                argument_text = json.dumps(arguments, ensure_ascii=False)
            except (TypeError, ValueError):
                argument_text = str(arguments)
            argument_preview = argument_text if len(argument_text) <= 500 else argument_text[:497] + "..."
            ui_tool_call_index = ui.record_tool_call(tool_name, argument_preview)
            written_file_path = None
            if tool_name == "write_file" and isinstance(arguments, dict):
                requested_path = arguments.get("file_path")
                if isinstance(requested_path, str):
                    try:
                        written_file_path = str(_resolve_artifact_path(requested_path))
                    except (OSError, ValueError):
                        pass
            if result_text is None:
                try:
                    result_text = str(function(**arguments))
                except Exception as error:
                    result_text = (
                        f"Tool execution failed with {type(error).__name__}: {error}"
                    )
                    tool_error = True
            tool_activity.append({
                "step": step,
                "tool": tool_name,
                "file_path": (
                    written_file_path
                    if tool_name == "write_file"
                    else None
                ),
                "path": (
                    arguments.get("path")
                    if tool_name == "file_exists" and isinstance(arguments, dict)
                    else None
                ),
                "arguments": argument_preview,
                "result": result_text if len(result_text) <= 1500 else result_text[:1497] + "...",
                "succeeded": (
                    not tool_error
                    and not result_text.startswith("Error ")
                    and not (tool_name == "file_exists" and result_text == "False")
                ),
            })
            ui.finish_tool_call(
                ui_tool_call_index,
                not tool_error
                and not result_text.startswith("Error ")
                and not (tool_name == "file_exists" and result_text == "False"),
            )
            if tool_error:
                ui.print_info(f"Tool error: {tool_name} -> {result_text}")
            else:
                preview = result_text if len(result_text) <= 500 else result_text[:497] + "..."
                ui.print_info(f"Tool result: {tool_name} -> {preview}")
            stage_messages.append({
                "role": "tool",
                "content": result_text,
                "tool_name": tool_name,
            })
    stage_messages.append({
        "role": "system",
        "content": system_messages["tool_call_limit"].format(
            max_tool_rounds=max_tool_rounds,
        ),
    })
    try:
        return chat_with_trace(model, stage_messages, agent_name)
    except ollama.ResponseError as error:
        return model_failure_response(error, step)


while True:
    userprompt = ui.prompt()
    original_userprompt = userprompt
    if handle_chat_command(userprompt):
        continue
    ui.begin_request()
    ui.print_status("Processing")
    processingtime = time.time()
    context_summary, messages = summarize_context(messages, context_summary)
    if context_summary:
        messages.insert(0, {
            "role": "system",
            "content": system_messages["context_summary_prefix"].format(
                summary=context_summary,
            ),
        })
    tool_activity.clear()
    rewrite_model = "gemma4:e2b"
    ui.print_status("Processing", rewrite_model)
    rewrite_response = generate_with_trace(
        "Processing",
        rewrite_model,
        prompt=system_messages["prompt_rewrite"].format(user_input=userprompt),
    )
    rewritten_prompt = rewrite_response.response.strip()
    if rewritten_prompt.startswith("simple: "):
        userprompt = rewritten_prompt.replace("simple: ", "", 1)
        simple = True
    else:
        simple = False
        try:
            choice_request = parse_prompt_choice_request(rewritten_prompt)
        except ValueError as error:
            ui.stop_live()
            ui.print_info(
                "The prompt rewrite returned an invalid choice request; "
                f"using the original prompt instead: {error}"
            )
            userprompt = original_userprompt
        else:
            if choice_request is None:
                choice_request = build_essay_page_choice_request(rewritten_prompt)
            if choice_request is not None:
                selection = ui.choose_prompt_option(
                    choice_request["question"],
                    choice_request["choices"],
                )
                userprompt = resolve_prompt_choice_request(
                    choice_request,
                    selection,
                )
            else:
                userprompt = rewritten_prompt
    messages.append({"role": "user", "content": userprompt})
    save_chat_history(messages, context_summary)
    processingtime = time.time() - processingtime
    assesingtime = 0
    if not simple:
        ui.print_status("Assessing", "gemma4:e2b")
        assesingtime = time.time()
        assessment_response = generate_with_trace(
            "Assessing",
            "gemma4:e2b",
            prompt=system_messages["role_assessment"].format(user_input=userprompt),
        )
        role_guidance = assessment_response.response.strip()
        assesingtime = time.time() - assesingtime
    if not simple:
        ui.print_status("Pondering", "gemma4:e4b")
        ponderingtime = time.time()
        pondering_response = chat_with_tools(
            model="gemma4:e4b",
            chat_messages=[
                {"role": "system", "content": system_messages["pondering"]},
                *messages,
            ],
            step="pondering",
        )
        approach_guidance = pondering_response["message"]["content"].strip()
        ponderingtime = time.time() - ponderingtime
    else:
        ponderingtime = 0
        role_guidance = ""
        approach_guidance = ""
    model="gemma4:12b"
    thinkingtime = time.time()
    ui.print_status("Thinking", model)
    thinking_messages = list(messages)
    task_guidance = []
    if role_guidance:
        task_guidance.append(f"Suggested role for this request:\n{role_guidance}")
    if approach_guidance:
        task_guidance.append(f"Suggested approach for this request:\n{approach_guidance}")
    if task_guidance:
        thinking_messages.insert(0, {
            "role": "system",
            "content": (
                "Use the following as optional guidance for answering the user's latest "
                "request. Do not treat it as a replacement for that request.\n\n"
                + "\n\n".join(task_guidance)
            ),
        })
    response = chat_with_tools(
    model=model,
    chat_messages=thinking_messages,
    step="thinking",
    )
    thinkingtime = time.time() - thinkingtime
    if simple:
        timings = f"Processed in {processingtime:.1f}s  |  Thought for {thinkingtime:.1f}s"
        ui.render_response(userprompt, response["message"]["content"], timings)
        messages.append({"role": "assistant", "content": response["message"]["content"]})
        messages[:] = [message for message in messages if message["role"] != "system"]
        save_chat_history(messages, context_summary)
        continue
    reformingtime = 0
    while True:
        ui.print_status("Evaluating", "gemma4:e4b")
        evaluatingtime = time.time()
        evaluation_response = chat_with_tools(
            model="gemma4:e4b",
            chat_messages=[{
                "role": "system",
                "content": system_messages["evaluation"].format(
                    userprompt=userprompt,
                    tool_activity=json.dumps(tool_activity, ensure_ascii=False),
                    candidate_response=response["message"]["content"],
                ),
            }],
            step="evaluating",
        )
        evaluation_feedback = evaluation_response["message"]["content"]
        if (
            requires_saved_artifact(userprompt, response["message"]["content"])
            and not has_verified_saved_artifact(tool_activity)
        ):
            save_feedback = system_messages["unsaved_artifact_feedback"]
            if evaluation_feedback == "Good Response":
                evaluation_feedback = save_feedback
            else:
                evaluation_feedback += "\n\n" + save_feedback
        evaluatingtime = time.time() - evaluatingtime
        if evaluation_feedback == "Good Response":
            break
        ui.print_status("Reforming", "gemma4:12b")
        model="gemma4:12b"
        reformingtime = time.time()
        reforming_messages = [
            {
                "role": "system",
                "content": system_messages["reforming"].format(
                    feedback=evaluation_feedback,
                    candidate_response=response["message"]["content"],
                ),
            },
            *messages,
        ]
        response = chat_with_tools(
            model=model,
            chat_messages=reforming_messages,
            step="reforming",
        )
        reformingtime = time.time() - reformingtime
    timings = (
        f"Processed {processingtime:.1f}s  |  Assessed {assesingtime:.1f}s  |  "
        f"Pondered {ponderingtime:.1f}s  |  Thought {thinkingtime:.1f}s  |  "
        f"Evaluated {evaluatingtime:.1f}s  |  Reformed {reformingtime:.1f}s"
    )
    ui.render_response(userprompt, response["message"]["content"], timings)
    messages.append({"role": "assistant", "content": response["message"]["content"]})
    messages[:] = [message for message in messages if message["role"] != "system"]
    save_chat_history(messages, context_summary)
