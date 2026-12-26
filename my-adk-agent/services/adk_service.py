import streamlit as st
import asyncio
import json
import logging
import time
import os
import requests
import threading
from dataclasses import dataclass, field
from google.adk.sessions import InMemorySessionService
from google.adk.runners import Runner
from google.genai import errors as genai_errors
from google.genai import types as genai_types
from google.adk.apps import App
from google.adk.plugins.save_files_as_artifacts_plugin import SaveFilesAsArtifactsPlugin
from google.adk.artifacts import InMemoryArtifactService
from google import genai
import sys
from pathlib import Path

MODULE_DIR = Path(__file__).resolve().parent
APP_ROOT = MODULE_DIR.parent
PROJECT_ROOT = APP_ROOT.parent

for base in (str(PROJECT_ROOT), str(APP_ROOT)):
    if base not in sys.path:
        sys.path.insert(0, base)
    
from adk_agents.root_agent import root_agent
from config.settings import APP_NAME_FOR_ADK, INITIAL_STATE


# File types each add_col upload mode accepts, mapped to their official API MIME type.
# The chat UI passes these extension lists to its widgets, so the two always agree.
SCREENSHOT_MIME_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
# PDFs go to Gemini as bytes; text/* documents are decoded and sent as text.
DOCUMENT_MIME_TYPES = {
    ".pdf": "application/pdf",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".csv": "text/csv",
}
RECORDING_MIME_TYPES = {".wav": "audio/wav", ".mp3": "audio/mp3"}

# Google Docs, Sheets and Slides have no file of their own to download: Drive
# exports them to a format Gemini reads. Sheets export only the first sheet.
DRIVE_EXPORT_MIME_TYPES = {
    "application/vnd.google-apps.document": "application/pdf",
    "application/vnd.google-apps.presentation": "application/pdf",
    "application/vnd.google-apps.spreadsheet": "text/csv",
}
# Everything the Google Drive picker lets the user choose.
DRIVE_MIME_TYPES = sorted({
    *SCREENSHOT_MIME_TYPES.values(), *DOCUMENT_MIME_TYPES.values(), *DRIVE_EXPORT_MIME_TYPES,
})
DRIVE_API_URL = "https://www.googleapis.com/drive/v3/files"

# Gemini rejects requests whose inline data is larger than ~20 MB in total.
MAX_INLINE_BYTES = 20 * 1024 * 1024


genai_client = genai.Client()

def _read_attachment(attachment) -> tuple[str, bytes]:
    """
    Returns (file name, bytes) for one attachment. Accepts a Streamlit UploadedFile
    (from st.file_uploader / st.audio_input), a (name, bytes) tuple, or a file path.
    """
    if isinstance(attachment, tuple):
        name, data = attachment
        return name, data
    if hasattr(attachment, "getvalue"):
        return attachment.name, attachment.getvalue()
    path = Path(attachment)
    return path.name, path.read_bytes()


def _read_drive_file(file) -> tuple[str, str, bytes]:
    """
    Returns (file name, MIME type, bytes) for one file picked with
    streamlit_google_picker, downloading it with the picker's access token.
    """
    size = int(file.size or 0)
    if size > MAX_INLINE_BYTES:
        raise ValueError(
            f"{file.name} is {size / 1024 / 1024:.1f} MB; the limit is "
            f"{MAX_INLINE_BYTES // 1024 // 1024} MB per message."
        )

    export_mime_type = DRIVE_EXPORT_MIME_TYPES.get(file.type)
    if export_mime_type:
        mime_type = export_mime_type
        url, params = f"{DRIVE_API_URL}/{file.id}/export", {"mimeType": export_mime_type}
    else:
        # Drive sometimes reports text files as application/octet-stream, so
        # fall back to the extension, the same way uploaded files are checked.
        mime_type = file.type if file.type in DRIVE_MIME_TYPES else _mime_type_for(
            file.name, {**SCREENSHOT_MIME_TYPES, **DOCUMENT_MIME_TYPES}, "Google Drive file")
        url, params = f"{DRIVE_API_URL}/{file.id}", {"alt": "media"}

    try:
        response = requests.get(
            url, params=params, headers={"Authorization": f"Bearer {file.token}"}, timeout=60,
        )
        response.raise_for_status()
    except requests.RequestException:
        logging.exception("Failed to download Google Drive file %s", file.id)
        raise ValueError(f"{file.name}: couldn't download it from Google Drive. Pick it again and retry.")
    return file.name, mime_type, response.content


def _document_part(label: str, name: str, mime_type: str, data: bytes) -> genai_types.Part:
    """PDFs and images go to Gemini as bytes; text/* is decoded and labeled so the
    agent can tell it apart from the user's own prompt."""
    if mime_type.startswith("text/"):
        text = data.decode("utf-8", errors="replace")
        return genai_types.Part(text=f"[{label}: {name}]\n{text}")
    return genai_types.Part.from_bytes(data=data, mime_type=mime_type)


def _mime_type_for(name: str, allowed: dict[str, str], kind: str) -> str:
    ext = Path(name).suffix.lower()
    mime_type = allowed.get(ext)
    if mime_type is None:
        raise ValueError(f"{name}: unsupported {kind} format. Use {', '.join(sorted(allowed))}.")
    return mime_type


def content(prompt: str | None = None,
            speech_to_text: str | None = None,
            screenshots=None,
            documents=None,
            recording=None,
            google_drive: list | None = None) -> genai_types.Content:
    """
    Builds one user types.Content for run_adk_sync() from whichever inputs are given.

    Arguments (all optional; only the ones provided become Parts, in this order):
        prompt:         the typed chat text.
        speech_to_text: a transcript of something the user said.
        screenshots:    list of images (.jpg/.jpeg/.png/.webp).
        documents:      list of documents (.pdf as bytes; .txt/.md/.csv as text).
        recording:      one audio clip (.wav from st.audio_input, or .mp3).
        google_drive:   list of files picked with streamlit_google_picker (images,
                        documents, and Google Docs/Sheets/Slides, which are exported).
    Each uploaded file can be a Streamlit UploadedFile, a (name, bytes) tuple, or a file path.
    Raises ValueError with a user-readable message if a file is unsupported, the
    attachments are too large, or there is nothing to send.
    """
    parts = []

    # Text-based inputs. Skip empty/whitespace-only strings.
    if prompt and prompt.strip():
        parts.append(genai_types.Part(text=prompt))
    if speech_to_text and speech_to_text.strip():
        parts.append(genai_types.Part(text=speech_to_text))

    #you pass in a list of documents and then shove them into a types.Part in a types.Content
    for document in documents or []:
        name, data = _read_attachment(document)
        mime_type = _mime_type_for(name, DOCUMENT_MIME_TYPES, "document")
        parts.append(_document_part("Document", name, mime_type, data))

    for file in google_drive or []:
        parts.append(_document_part("Google Drive file", *_read_drive_file(file)))

    for screenshot in screenshots or []:
        name, data = _read_attachment(screenshot)
        mime_type = _mime_type_for(name, SCREENSHOT_MIME_TYPES, "screenshot")
        parts.append(genai_types.Part.from_bytes(data=data, mime_type=mime_type))

    if recording is not None:
        name, data = _read_attachment(recording)
        mime_type = _mime_type_for(name, RECORDING_MIME_TYPES, "recording")
        parts.append(genai_types.Part.from_bytes(data=data, mime_type=mime_type))

    if not parts:
        raise ValueError("Nothing to send: add a prompt, screenshot, document, recording, or Google Drive file.")

    inline_bytes = sum(len(part.inline_data.data) for part in parts if part.inline_data)
    if inline_bytes > MAX_INLINE_BYTES:
        raise ValueError(
            f"Attachments are {inline_bytes / 1024 / 1024:.1f} MB; the limit is "
            f"{MAX_INLINE_BYTES // 1024 // 1024} MB per message. Remove a file and try again."
        )

    return genai_types.Content(role="user", parts=parts)


@st.cache_resource
def initialize_adk() -> Runner:
    """
    The ADK Runner and its in-memory session service. st.cache_resource builds
    them once per server process and shares them with every browser session.
    Per-user state lives in the sessions inside it (see start_conversation),
    never in the cached object itself.
    """
    session_service = InMemorySessionService()
    artifact_service = InMemoryArtifactService()

    app = App(
        name='workflow_assistant_app',
        plugins=[SaveFilesAsArtifactsPlugin()],
        root_agent=root_agent
    )

    
    # ADK's default in-memory session service for storing session data.
    return Runner( # The ADK Runner orchestrates the agent's execution.
        app=app,
        app_name=APP_NAME_FOR_ADK,
        session_service=session_service,
        artifact_service=artifact_service,
        auto_create_session=True
    )


@dataclass
class Conversation:
    """One browser tab's chat: the ADK session holding the agent's context,
    the messages shown in the chat panel, and a counter bumped whenever the
    agent may have changed the calendar (it keys the calendar cache). tab_id
    is the browser tab it belongs to: a refresh keeps it, a new visit doesn't."""
    user_key: str
    tab_id: str
    session_id: str
    messages: list[dict] = field(default_factory=list)
    calendar_version: int = 0


async def _create_session(runner: Runner, conversation: Conversation):
    await runner.session_service.create_session(
        app_name=APP_NAME_FOR_ADK,
        user_id=conversation.user_key,
        session_id=conversation.session_id,
        state=INITIAL_STATE, # Initialize with predefined state.
    )


def start_conversation(runner: Runner, user_key: str, tab_id: str) -> Conversation:
    """
    A new, empty conversation. The user's earlier ADK sessions are deleted
    first: nothing from a previous visit is carried over, and their history
    (attachment bytes included) doesn't pile up in the server's memory.
    """
    conversation = Conversation(user_key=user_key, tab_id=tab_id, session_id=f"chat_{int(time.time())}_{os.urandom(4).hex()}")

    async def start():
        earlier = await runner.session_service.list_sessions(app_name=APP_NAME_FOR_ADK, user_id=user_key)
        for session in earlier.sessions:
            await runner.session_service.delete_session(
                app_name=APP_NAME_FOR_ADK, user_id=user_key, session_id=session.id,
            )
        await _create_session(runner, conversation)

    asyncio.run(start())
    return conversation


@st.cache_resource
def _conversation_store() -> tuple[dict[str, Conversation], threading.Lock]:
    """Each user's current Conversation, keyed by their Google account id.
    Cached like the runner, so it outlives a browser session (a refresh)."""
    return {}, threading.Lock()


def get_conversation(runner: Runner, user_key: str, tab_id: str) -> Conversation:
    """
    The user's conversation in this browser tab. A refresh keeps the tab_id,
    so it gets the same conversation back. A new tab or a later visit has a new
    tab_id and starts a clean one, which replaces the old: each user has at
    most one conversation in memory.
    """
    conversations, lock = _conversation_store()
    with lock:
        conversation = conversations.get(user_key)
        if conversation is None or conversation.tab_id != tab_id:
            conversation = start_conversation(runner, user_key, tab_id)
            conversations[user_key] = conversation
    return conversation


def ensure_session(runner: Runner, conversation: Conversation) -> None:
    """
    Recreates the conversation's ADK session if it is gone: another tab of the
    same user started a conversation (which deletes this one's session), or the
    server's cache was cleared. The agent then starts this tab's context afresh.
    """
    # get_session/create_session are async - they must be awaited (via
    # asyncio.run here); a bare coroutine object is always truthy.
    session = asyncio.run(runner.session_service.get_session(
        app_name=APP_NAME_FOR_ADK, user_id=conversation.user_key, session_id=conversation.session_id,
    ))
    if not session:
        asyncio.run(_create_session(runner, conversation))

# --- Questions the workflow pauses on ------------------------------------------------------
# root_agent is an ADK Workflow: some steps (the exam date, the plan review, where to save a
# document, deleting a folder) pause the run with a RequestInput. ADK sends that as an
# `adk_request_input` function call carrying the question and the JSON schema of the answer;
# the run resumes when the next message is a function_response with the same id.

REQUEST_INPUT = "adk_request_input"
ANSWER_MODEL = "gemini-2.5-flash"


def pending_question(session) -> tuple[str, dict] | None:
    """(interrupt id, args) of the question the session is paused on, or None.
    The same id can be asked more than once (e.g. a plan reviewed again after a
    revision), so a question is open while it has more calls than answers."""
    asked, answered, last_args = {}, {}, {}
    for event in session.events or []:
        if not event.content:
            continue
        for part in event.content.parts or []:
            call, reply = part.function_call, part.function_response
            if call and call.name == REQUEST_INPUT and call.id:
                asked[call.id] = asked.get(call.id, 0) + 1
                last_args[call.id] = dict(call.args or {})
            elif reply and reply.name == REQUEST_INPUT and reply.id:
                answered[reply.id] = answered.get(reply.id, 0) + 1
    open_ids = [i for i in asked if asked[i] > answered.get(i, 0)]
    return (open_ids[-1], last_args[open_ids[-1]]) if open_ids else None


def _text_of(content: genai_types.Content) -> str:
    return " ".join(p.text for p in content.parts or [] if getattr(p, "text", None)).strip()


def answer_from_reply(question: dict, reply: str) -> dict | None:
    """
    Turns the user's free-text reply into the answer the paused step expects
    (its response_schema), with one structured Gemini call. Returns None when
    the reply doesn't answer the question (the user moved on to something else).
    """
    from google import genai

    schema = question.get("response_schema") or {"type": "string"}
    wrapper = {
        "type": "object",
        "properties": {
            "answers_the_question": {"type": "boolean"},
            "answer": schema,
        },
        "required": ["answers_the_question", "answer"],
    }
    prompt = (
        "An assistant paused to ask the user a question, and the user replied.\n\n"
        f"Question:\n{question.get('message') or ''}\n\n"
        f"User's reply:\n{reply}\n\n"
        "Fill in `answer` from the reply. Use the schema's defaults for anything the reply doesn't say "
        "(e.g. 'yes' / 'sounds good' approve; 'no' / 'stop' cancel or decline). Set answers_the_question "
        "to false only if the reply is about something else entirely."
    )
    result = genai_client.models.generate_content(
        model=ANSWER_MODEL,
        contents=prompt,
        config=genai_types.GenerateContentConfig(
            temperature=0.0,
            response_mime_type="application/json",
            response_json_schema=wrapper,
        ),
    )
    parsed = result.parsed if isinstance(result.parsed, dict) else json.loads(result.text or "{}")
    if not parsed.get("answers_the_question"):
        return None
    answer = parsed.get("answer")
    return answer if isinstance(answer, dict) else {"value": answer}


def _reply_text(events: list) -> str:
    """What to show the user for one run: the question it paused on, else its last reply.
    Workflow steps reply either as model text or, for function steps, as a string output."""
    for event in reversed(events):
        for call in event.get_function_calls():
            if call.name == REQUEST_INPUT:
                return (call.args or {}).get("message") or "I need your input to continue."
    for event in reversed(events):
        if event.partial or getattr(event, "author", "") == "user":
            continue
        if event.content and event.content.parts:
            # With include_thoughts=True, Gemini can return its reasoning as a separate
            # Part with `thought=True` ahead of the answer - only join real answer text.
            text = "".join(p.text for p in event.content.parts
                           if getattr(p, "text", None) and not getattr(p, "thought", False))
            if text.strip():
                return text
            if event.get_function_calls() or event.get_function_responses():
                continue
        output = getattr(event, "output", None)
        if isinstance(output, str) and output.strip():
            return output
    return ""


GENERIC_ERROR_REPLY = "Sorry, I ran into an unexpected error handling that request. Please try again."
QUOTA_ERROR_REPLY = (
    "The AI service is unavailable right now: the Gemini API rejected the request "
    "for billing or quota reasons (out of credits or rate-limited). "
    "Nothing is wrong with your request; please try again later."
)


def _gemini_quota_error(exc: BaseException) -> genai_errors.APIError | None:
    """
    Finds a Gemini 402 (prepaid credits depleted) or 429 (rate limit) error behind exc.
    ADK wraps model errors (DynamicNodeFailError keeps the original on .error), so this
    follows .error, __cause__, __context__ and exception groups.
    """
    seen, stack = set(), [exc]
    while stack:
        err = stack.pop()
        if err is None or id(err) in seen:
            continue
        seen.add(id(err))
        if isinstance(err, genai_errors.APIError) and err.code in (402, 429):
            return err
        stack.extend([getattr(err, "error", None), err.__cause__, err.__context__])
        stack.extend(getattr(err, "exceptions", None) or [])
    return None


def _error_reply(exc: BaseException) -> str:
    return QUOTA_ERROR_REPLY if _gemini_quota_error(exc) else GENERIC_ERROR_REPLY


async def run_adk_async(runner: Runner, user_key: str, session_id: str, content: genai_types.Content | str):
    """
    Asynchronously runs a single turn of the ADK agent conversation.
    `content` is normally built by content(); a plain string is wrapped into a text-only Content.
    If the workflow is paused on a question, the message is taken as the answer to it.
    """
    if isinstance(content, str):
        content = genai_types.Content(role='user', parts=[genai_types.Part(text=content)]) if content.strip() else None
    if not content or not content.parts:
        return "I didn't receive any message to respond to."

    try:
        session = await runner.session_service.get_session(app_name=APP_NAME_FOR_ADK, user_id=user_key, session_id=session_id)
    except Exception:
        logging.exception("Failed to look up ADK session %s", session_id)
        return "Something went wrong loading your session. Please refresh and try again."

    if not session:
        return "Error: ADK session not found."

    question = pending_question(session)
    if question and _text_of(content):
        interrupt_id, args = question
        try:
            answer = await asyncio.to_thread(answer_from_reply, args, _text_of(content))
        except Exception:
            logging.exception("Could not read the answer to %s in session %s", interrupt_id, session_id)
            return "Sorry, I couldn't understand that answer. " + (args.get("message") or "")
        if answer is not None:
            content = genai_types.Content(role='user', parts=[genai_types.Part(
                function_response=genai_types.FunctionResponse(id=interrupt_id, name=REQUEST_INPUT, response=answer))])

    events = []
    try:
        # Let the runner finish (no `break`): abandoning its generator mid-stream makes
        # OpenTelemetry log "Failed to detach context" tracebacks when it is closed later.
        async for event in runner.run_async(user_id=user_key, session_id=session_id, new_message=content):
            events.append(event)
    except Exception as exc:
        # A tool call, model request, or anything else in the agent pipeline
        # can raise here - never let that crash the whole chat turn.
        logging.exception("ADK agent run failed for session %s", session_id)
        return _error_reply(exc)

    return _reply_text(events) or "[Agent returned an empty response]"

def run_adk_sync(runner: Runner, user_key: str, session_id: str, content: genai_types.Content | str):
    """
    Synchronous wrapper for running ADK, as Streamlit does not directly support async calls in the main thread.
    """
    try:
        # Runs the asynchronous function in a new event loop.
        return asyncio.run(run_adk_async(runner, user_key, session_id, content))
    except Exception as exc:
        logging.exception("run_adk_sync failed for session %s", session_id)
        return _error_reply(exc)

