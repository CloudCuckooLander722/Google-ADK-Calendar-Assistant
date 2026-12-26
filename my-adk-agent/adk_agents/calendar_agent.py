import os
import sys
from pathlib import Path
from typing import Literal, Optional, Union

from google.adk import Context, Event, Workflow
from google.adk.agents import LlmAgent
from google.adk.workflow import START
from pydantic import BaseModel, Field
import httpx



PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

try:

    from google.genai import types
    from google.genai import errors as genai_errors
except Exception:
    root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

    if root_dir not in sys.path:
        sys.path.insert(0, root_dir)


    from google.genai import types

from tools.calendar_tools import (
    parse_natural_language_datetime,
    parse_recurrence,
)

from tools.maps_tools import resolve_address
from adk_agents.tool_errors import report_tool_error

from google.adk.tools.mcp_tool import McpToolset
from google.adk.tools.mcp_tool.mcp_session_manager import StreamableHTTPConnectionParams

from services.api_services import check_creds

def auth_header_provider() -> dict[str, str]:
    creds = check_creds()
    return {"Authorization": f"Bearer {creds.token}"} if creds else {}


# NEW UPDATE: Use McpToolset for Calendar and Tasks APIs with auth header provider. To replace earlier custom integration with Google APIs.

def calendar_mcp(tool_list: list) -> McpToolset:
    """
    Returns a McpToolset for Google Calendar API with authentication headers.
    Args:
        tool1, tool2, tool3: Placeholder arguments for potential future use.
    Returns:
        McpToolset: An instance of McpToolset configured for Google Calendar API.
    """
    if tool_list is None:
        tool_list = []
    

    return McpToolset(
        connection_params=StreamableHTTPConnectionParams(
            url="https://www.googleapis.com/calendar/v3",
        ),
        header_provider=auth_header_provider,
        tool_filter=tool_list
    )

def tasks_mcp(tool_list: list) -> McpToolset:
    """
    Returns a McpToolset for Google Tasks API with authentication headers.
    Args:
        tool_tuple: A tuple of tools to include in the toolset.
    Returns:
        McpToolset: An instance of McpToolset configured for Google Tasks API.
    """
   

    return McpToolset(
        connection_params=StreamableHTTPConnectionParams(
            url="https://www.googleapis.com/tasks/v1",
        ),
        header_provider=auth_header_provider,
        tool_filter=tool_list
    )

# AGENTS.md 1.21: every incoming request is sorted into one of these categories.


#DECISION MODEL INFORMATION + ROUTING
DECISIONS_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
DECISION_MODEL = "models/gemini-decision-1"

def router_agent(node_input: str, ctx: Context) -> dict:
    """
    Passes the user input and evaluates a category based on a probability score.

    Args: node_input Accepts a node_input as type str.
            ctx Accepts a Context object for the current workflow execution.
    Return: result The CreateDecisionResponse JSON from gemini-decision-1:
        {"answers": {"is_legible": {"type": "noul", "noul": P(true), "confidence": ...},
                     "category": {"type": "choice", "choice": ..., "confidence": ..., "probabilities": {...}}}}
    """

    request_text = node_input

    ctx.state["calendar_request"] = request_text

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
            "instructions": "Does the provided input resemble a legible request or demand to modify events or tasks in Google Calendar?",
            "criteria" : {
                "true_description": "The input contains recognizable words, phrases, or sentences with clear intent, including questions, commands, statements to create, delete, search or move tasks or scheduled events, or short phrases with minor typos.",
                "false_description": "The input has random garbage values, random characters, keyboard mash, corrupted encoding, or incoherent text that does not relate to scheduling in any way.",
            },
        },

        "category": {
            "type": "choice",
            "instructions": "Does the provided input resemble any of the following categories? (e.g SCHEDULE_EVENT, UPDATE_EVENT, DELETE_EVENT, LIST_EVENTS)",
            "criteria" : {
                "SCHEDULE_EVENT": "Creating events in Google Calendar, including setting titles, times, dates, locations, attendees, and recurrence rules.",
                "UPDATE_EVENT": (
                    "Modifying existing events in Google Calendar, including changing titles, times, dates, locations, attendees, and recurrence rules."
                ),
                "DELETE_EVENT": (
                    "Requests for removing or canceling events in Google Calendar, including deleting single occurrences or entire series of recurring events."
                ),
                "LIST_EVENTS": (
                     "Requests for retrieving or displaying events in Google Calendar, including listing events for a specific day, week, month, or custom date range."
                ),
                "SCHEDULE_TASK": (
                    "Creating tasks in Google Tasks, including setting titles, due dates, descriptions, and labels."
                ),
                "UPDATE_TASK": (
                    "Modifying existing tasks in Google Tasks, including changing titles, due dates, descriptions, and labels."
                ),
                "DELETE_TASK": (
                    "Requests for removing or canceling tasks in Google Tasks, including deleting single tasks or entire lists of tasks."
                ),
                "LIST_TASKS": (
                    "Requests for retrieving or displaying tasks in Google Tasks, including listing tasks for a specific list, due date, or custom criteria."
                ), 
                "UNKNOWN": (
                    "The input does not match any of the known categories for scheduling, updating, deleting, or listing events and tasks in Google Calendar or Google Tasks."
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
    Args: node_input Accepts a node_input as type dict.
          ctx Accepts a Context object for the current workflow execution.
    Return: Event(route=category, output=user_input)
    """

    user_input = ctx.state.get("calendar_request") or ""

    answers = (node_input or {}).get("answers") or {}
    legible = answers.get("is_legible") or {}
    category = answers.get("category") or {}

    if  (legible.get("noul", 0) >= 0.7 and
        category.get("confidence", 0) >= 0.7):

        return Event(route=category.get("choice", "UNKNOWN"), output=user_input)
        
    
    return Event(route="UNKNOWN", output=user_input)



#GOOGLE MCP AGENTS


MODEL = "gemini-2.5-flash"

def _executor(name: str, MODEL: str, instruction: str, tools: list) -> LlmAgent:
    """
    Returns an instance of LlmAgent that seperately handles various scheduling based tasks.

    Args: name type str used to designate the role of the sub-agent.
          MODEL name of specific Gemini model of type str. \n
          instruction: instruction for Gemini agent of type str \n
          tools: the toolset of the specific LlmAgent

    Returns: LlmAgent instance of agent that uses Calendar MCP to do various scheduling based tasks.
    """
    return LlmAgent(
        name=name,
        model=MODEL,
        instruction=instruction,
        tools=tools,
        generate_content_config=types.GenerateContentConfig(
        temperature=0,           # least random, most repeatable
        top_p=0.9,
        seed=42,                 # helps repeatability
        stop_sequences=["END"],
        safety_settings=[
            types.SafetySetting(
                category=types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
                threshold=types.HarmBlockThreshold.BLOCK_ONLY_HIGH,
            )
        ],
    ),
    )

schedule_event_agent = _executor(
name="schedule_event_agent",
MODEL=MODEL, 
instruction="""You are an agent that schedules events in Google Calendar. 
1. You will use the tool `list_specific_calendars` to list each calendar in the user's Google Calendar. \n
2. If there is any date or time in the user request,  parse it using `parse_natural_language_datetime` in ISO format \n
3. in local datetime zone. Use `list_events` to check if there exists an event that matches with the request. \n
4. Then if there is not, create the event in Google Calendar using `create_event` Otherwise, inform the user that the event already exists. \n
""", 

tools=[parse_natural_language_datetime, calendar_mcp((["list_specific_calendars", "list_events", "create_event"]))]
)


update_event_agent = _executor(
name="update_event_agent",
MODEL=MODEL, 
instruction="""You will receive a user request to update an event.\n
1. You must parse the request, then using `get_event` to extract the event ID and the updated details, and then modify the event in Google Calendar. \n
2. If any information is missing or unclear, ask the user for clarification. Then use `update_event` to update the calendar. \n
3. Once the event is successfully updated, provide a confirmation message with the updated event details. \n""",
tools=[parse_natural_language_datetime, calendar_mcp(["list_specific_calendars", "get_event", "update_event"])])

delete_event_agent = _executor(
name="delete_event_agent",
MODEL=MODEL,
instruction="""You will receive a user request to delete an event. 
1. You must parse the request, extract the event ID using `get_event`, and then use `delete_event` to remove the event from Google Calendar. \n
2. If any information is missing or unclear, ask the user for clarification. Once the event is successfully deleted, provide a confirmation message.""",
tools=[calendar_mcp(["get_event", "delete_event"])])

list_events_agent = _executor(
name="list_events_agent",
MODEL=MODEL, 
instruction="""You are an agent that lists events in Google Calendar. When prompted, use `list_events` to display events in Google Calendar. If there is no events, please notify the user appropriately. \n
You will receive a user request to list events. You must parse the request and retrieve the relevant events from Google Calendar. \n
If any information is missing or unclear, ask the user for clarification. Once the events are retrieved, provide a list of the events with their details.""",
tools=[calendar_mcp(("list_events"))])

schedule_task_agent = _executor(
name="schedule_task_agent",
MODEL=MODEL, 
instruction="""You are an agent that schedules tasks in Google Tasks. 
1. You will use `list_tasks` to verify if a task like the request sent exists.\n 
2. If so, send the user a message indicating the specific task mentioned exists. 
3. If not, use `create_task` to create the specific task.
 """,
tools=[tasks_mcp(["list_tasks", "create_task"])])

update_task_agent = _executor(
name="update_task_agent",
MODEL=MODEL,
instruction="""You are an agent that schedules tasks in Google Tasks. 
1. You will use `list_tasks` to retrieve and verify if the task mentioned in the request exists. \n
2. If the task mentioned in the request exists, use `updated_task` to update the task. """,
tools=[tasks_mcp(["list_tasks", "update_task"])])

delete_task_agent = _executor(
name="delete_task_agent",
MODEL=MODEL, 
instruction="""1. You are an agent that deletes tasks from Google Tasks. Use `list_task_lists` to verify the ID of the task the request asks for deletion. \n
2. If the ID of the task exists, use `delete_task` to delete the task from Google Calendar.\n
3. Otherwise, please send a message informing that the task does not exist. """,
tools=[tasks_mcp(["list_task_lists", "delete_task"])]
)

list_tasks_agent = _executor(
name="list_tasks_agent",
MODEL=MODEL, 
instruction="You are an agent that lists tasks in Google Tasks. You will use `list_tasks_lists` to list out the tasks the user has currently.",
tools=[tasks_mcp(["list_task_lists"])]
)

def reply_unknown(node_input: Optional[str] = None) -> str:
    """UNKNOWN route: ends the turn with a reply."""
    return (
        f"I sincerely apologize for not being able to understand your request {node_input} when it comes to scheduling or managing your calendar."
    )

calendar_agent = Workflow(
    name="calendar_agent",
    description="An agent that can schedule, update, delete, and list events and tasks in Google Calendar and Google Tasks.",
    edges=[
        (START, router_agent, router),
        (
            router, {
                "SCHEDULE_EVENT": schedule_event_agent,
                "UPDATE_EVENT": update_event_agent,
                "DELETE_EVENT": delete_event_agent,
                "LIST_EVENTS": list_events_agent,
                "SCHEDULE_TASK": schedule_task_agent,
                "UPDATE_TASK": update_task_agent,
                "DELETE_TASK": delete_task_agent,
                "LIST_TASKS": list_tasks_agent,
                "UNKNOWN": reply_unknown,
            }
        )
    ]
    
)