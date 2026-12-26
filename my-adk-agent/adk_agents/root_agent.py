import os
import sys
from pathlib import Path
from typing import Any, Literal, Optional, Union

import httpx
from google.adk import Context, Event, Workflow
from google.adk.agents import LlmAgent
from google.adk.events import RequestInput
from google.adk.workflow import START, node
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel, Field

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from adk_agents.calendar_agent import calendar_agent
from adk_agents.consultant_agent import consultant_agent
from adk_agents.workspace_agent import workspace_agent


# Gemini Decisions API. google-genai only wraps it (client.decisions) from 3.x, and google-adk
# requires google-genai<3, so router_agent calls the REST endpoint the 3.x SDK uses.
DECISIONS_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
DECISION_MODEL = "models/gemini-decision-1"


def router_agent(node_input: types.Content, ctx: Context) -> dict:
    """
    Passes the user input and evaluates a category based on a probability score.
    Also saves the user input into context.

    Args: node_input Accepts a node_input as types.Content object.
    Return: result The CreateDecisionResponse JSON from gemini-decision-1:
        {"answers": {"is_legible": {"type": "noul", "noul": P(true), "confidence": ...},
                     "category": {"type": "choice", "choice": ..., "confidence": ..., "probabilities": {...}}}}
    """

    request_text = "\n".join([part.text for part in node_input.parts if part.text])

    ctx.state["user_request"] = request_text

    response = httpx.post(
    DECISIONS_URL,
    headers={"x-goog-api-key": os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""},
    timeout=60,
    json={
    "model": DECISION_MODEL,
    "input": request_text,
    "questions": {
        "is_legible": {
            "type": "noul",
            "instructions": "Does the provided input resemble a legible request or demand?",
            "criteria" : {
                "true_description": "The input contains recognizable words, phrases, or sentences with clear intent, including questions, commands, statements, or short phrases with minor typos.",
                "false_description": "The input has random garbage values, random characters, keyboard mash, corrupted encoding, or incoherent text with no meaning.",
            },
        },

        "category": {
            "type": "choice",
            "instructions": "Does the provided input resemble any of the following categories? (e.g SCHEDULING, CONSULTING, WORKSPACE, UNKNOWN)",
            "criteria" : {
                "SCHEDULING": """Scheduling, moving, canceling, and tracking tasks and events in Google Calendar."
                (such as work sessions, dates, meetings, community events, meetups, part-time jobs, appointments) """,
                "CONSULTING": (
                    "Requests for advice, strategy, recommendations, or multi-step plans ",
                    "(such as travel itineraries, study schedules, project roadmaps, or ",
                    "decision-making guidance). Excludes direct execution of specific ",
                    "workspace tool actions like sending emails or creating calendar events."
                ),
                "WORKSPACE": (
                    "Requests for creating, deleting, or moving documents (e.g. slides, docs, pdfs) or folders (e.g. Google Drive folders)."
                ),
                "UNKNOWN": (
                     "Incomprehensible, ambiguous, or off-topic inputs that do not clearly ",
                     "align with SCHEDULING, CONSULTING, or WORKSPACE (e.g., random gibberish, ",
                     "general chit-chat, or requests for unsupported external actions).",
                )
            },

        }
    },
    },
    )
    # Raises genai's APIError, so a 402 / 429 still gets the billing / quota reply in adk_service.
    genai_errors.APIError.raise_for_response(response)

    return response.json()


def router(node_input: dict, ctx: Context) -> Event:
    """
    Returns an Event detailing the category of the request and if it is legible.
    """

    user_input = ctx.state.get("user_request", "No request found.")

    answers = (node_input or {}).get("answers") or {}
    legible = answers.get("is_legible") or {}
    category = answers.get("category") or {}

    if  (legible.get("noul", 0) >= 0.7 and
        category.get("confidence", 0) >= 0.7):

        return Event(route=category.get("choice", "UNKNOWN"), output=user_input)
        
    
    return Event(route="UNKNOWN", output=user_input + "\n\nThe request was not legible or did not match any known category.")

def ask_for_deadline(node_input: str) -> RequestInput:
    """
    Asks for the deadline of an event before proceeding.

    Args: node_input what the user responds for the deadline...
    Returns: request passed into consultant_agent.
    """
    
    yield RequestInput(
        interrupt_id="DEADLINE",
        message=f'Do you have a deadline for this?\n\nYour request: "{node_input}"\n\n'
            'If yes, tell me when. If not, just reply "no".'
    )

def total_request(node_input: str | dict, ctx: Context) -> str:
    """
    Returns the complete request to the consulting agent.
    Args: node_input The user's request.
    Returns: request The request.
    """
    user_request = ctx.state.get("user_request", "No request found.")
    
    answer = node_input.get("value", "") if isinstance(node_input, dict) else node_input
    answer = str(answer).strip()

    NO_DEADLINE = {"no", "none", "n/a", "no deadline", "nope", "-"}
    if answer.lower() in NO_DEADLINE:
        result = f"Request: {user_request}\nDeadline: none — no time constraint."
        return result

    result = f"Request: {user_request}\nDeadline: {answer}"
    return result


def reply_unknown(node_input: Optional[str] = None) -> str:
    """UNKNOWN route: ends the turn with a reply."""
    return (
        "I'm sorry, I couldn't determine the category of your request. "
        "Please provide more details or clarify your request."
    )


def reply_cancelled(node_input: Optional[str] = None) -> str:
    """The user declined the plan: ends the turn with a reply."""
    return "I understand. If you have any other requests or need assistance with something else, please let me know."


# --- The user reviews consultant_agent's plan before anything is scheduled

class EscalationDecision(BaseModel):
    """The user's answer to the plan review. The Runner puts it in ctx.resume_inputs["REVIEW_DECISION"]."""
    action: Literal["SCHEDULE", "REVISE", "CREATE_DOCS", "CANCEL"] = Field(
        description=(
            "SCHEDULE: put the plan on the calendar as shown. REVISE: send it back to the consultant "
            "with the note. CREATE_DOCS: have workspace_agent create the documents first. CANCEL: stop."))
    note: str = Field(
        default="",
        description="Optional note from the user: changes they want, or why they declined.")


def _plan_from(node_input, ctx: Context) -> dict:
    """consultant_agent's ConsultantPlan, from the node input or (on resume) from state."""
    plan = node_input if node_input else ctx.state.get("consultant_plan")
    if isinstance(plan, BaseModel):
        plan = plan.model_dump()
    if isinstance(plan, str):
        plan = {"summary": plan, "intentions": "", "milestones": []}
    return plan or {}


def _format_plan(plan: dict) -> str:
    lines = [plan.get("summary", "")]
    if plan.get("intentions"):
        lines += ["", f"Intentions: {plan['intentions']}"]
    milestones = plan.get("milestones") or []
    if milestones:
        lines += ["", "Milestones:"]
        lines += [
            f"{i}. {m.get('title')} ({m.get('kind', 'event')}, {m.get('date')})"
            + (f" - {m['description']}" if m.get("description") else "")
            for i, m in enumerate(milestones, 1)
        ]
    return "\n".join(lines).strip()


@node(rerun_on_resume=True)
async def escalation_to_human(ctx: Context, node_input: Union[dict, str, None] = None):
    """
    Shows consultant_agent's plan (summary + intentions + milestones) to the user and
    pauses. The Runner fills ctx.resume_inputs["REVIEW_DECISION"] from the user's reply
    to this RequestInput, then reruns this node, which routes on the user's choice.
    """
    plan = _plan_from(node_input, ctx)
    answer = ctx.resume_inputs.get("REVIEW_DECISION")
    if answer is None:
        yield RequestInput(
            interrupt_id="REVIEW_DECISION",
            message=(
                f"{_format_plan(plan)}\n\n"
                + (f"Before scheduling: {plan['open_questions']}\n\n" if plan.get("open_questions") else "")
                + "Would you like me to schedule this plan on your calendar, revise it, "
                  "create the documents for it first, or cancel?"
            ),
            response_schema=EscalationDecision,
            payload=plan,
        )
        return

    decision = EscalationDecision.model_validate({k: v for k, v in dict(answer).items() if v is not None})
    ctx.state["review_decision"] = decision.model_dump()
    note = f"\n\nUser's note: {decision.note}" if decision.note else ""

    if decision.action == "SCHEDULE":
        yield Event(route="APPROVED", output=(
            "Schedule every milestone in this approved plan, one event or task per milestone, "
            "with its steps in the description.\n\n" + _format_plan(plan) + note))
    elif decision.action == "REVISE":
        yield Event(route="REVISE", output=(
            "Revise this plan based on the user's note.\n\n" + _format_plan(plan) + note))
    elif decision.action == "CREATE_DOCS":
        yield Event(route="CREATE_DOCS", output=(
            "Create the documents this plan needs (e.g. problem sets, study guides) and save them to "
            "the shared Drive folder.\n\n" + _format_plan(plan) + note))
    else:
        yield Event(route="DENIED", output=decision.note)


root_agent = Workflow(
    name="root_agent",
    description="Root agent that routes user requests to the appropriate sub-agent or router based on the request category.",
    edges=[
        (START, router_agent, router),

        (
            router,
            {
                "SCHEDULING": calendar_agent,
                "CONSULTING": ask_for_deadline,
                "WORKSPACE": workspace_agent,
                "UNKNOWN": reply_unknown,
            },
        ),

        # Chapter 10: ask for the exam date, then plan.
        (ask_for_deadline, total_request, consultant_agent),

        # Problem set / Document A: make or read the document, then plan.
        (workspace_agent, consultant_agent),

        # Every plan is reviewed by the user before anything is scheduled.
        (consultant_agent, escalation_to_human),

        (
            escalation_to_human,
            {
                "APPROVED": calendar_agent,
                "REVISE": consultant_agent,
                "CREATE_DOCS": workspace_agent,
                "DENIED": reply_cancelled,
            },
        ),
    ],
)
