"""
Autograder for adk_agents/calendar_agent.py testing functions.


"""

from pathlib import Path
import os 
import sys
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
from google.adk import Event

try:

    from google.genai import types
    from google.genai import errors as genai_errors
except Exception:
    root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

    if root_dir not in sys.path:
        sys.path.insert(0, root_dir)


    from google.genai import types

from adk_agents.calendar_agent import (router_agent, router)
from google.adk.evaluation.agent_evaluator import AgentEvaluator
import pytest
from types import SimpleNamespace
from typing import Optional

#BASE TESTCLASS
class BaseTestClass():
    def setup_method(self):
        """
        Tests with both static and live tests the router_agent and router implementing gemini-decisions-1.
        
        @note Tests common cases like "schedule an appointment with Dr. Chong from 2:30 PM to 3:30 PM", 
        or "remind me about laundry by tommorow"
        """


        
        #Live test cases
        self.schedule_event_case = "schedule an appointment with Dr. Chong from 2:30 PM to 3:30 PM"
        self.update_event_case = "update the description for event `laundry night` to include a link from adobe photoshop "
        self.delete_event_case = "delete the event `Lock In (Study + Tutoring)"
        self.list_events_case = "list my events for today or my appointments"
        self.schedule_task_case = "schedule a reminder to clean up the garbage every Monday."
        self.update_task_case = "Update the description of the task involving cleaning garbage to also include bathroom cleaning."
        self.delete_task_case = "delete that task to review the 3.4 problem set."

        #MULTICLAUSE EXCEPTION
        self.multiclause_exception = """
            I need you to schedule a reminder to walk the dog and an event where I meet up 
            with Marin Kitagawa at The Sweet Corner.
        """

        # TASK THAT DOESNT EXIST
        self.task_that_dont_exist = """
            Help me with finding a task called `task67sigmaboy` in my Google Calendar.
        """

        # EVENT THAT DOESNT EXIST
        self.event_that_dont_exist = """
            Help me with finding an event called `event67sigmaboy` in my Google Calendar.
        """

        #STRUCTURED OUTPUT TEST CASES (GEMINI-DECISION-1)

        #well read data, clear and legible
        self.happy_test_case = {"answers": {
        "is_legible": {"type": "noul", "noul": 0.98, "confidence": 0.96},
        "category": {"type": "choice", "choice": "UPDATE_EVENT", "confidence": 0.91,
                    "probabilities": {"UPDATE_EVENT": 0.91, "SCHEDULE_EVENT": 0.05, "UNKNOWN": 0.04}}}}

        #murky, kind of legible but unclear grammar 
        self.boundary_test_case = {"answers": {
        "is_legible": {"type": "noul", "noul": 0.7, "confidence": 0.8},
        "category": {"type": "choice", "choice": "SCHEDULE_TASK", "confidence": 0.7}}}

        #gibberish, this should not have been routed
        self.low_legibility_test_case = {"answers": {
            "is_legible": {"type": "noul", "noul": 0.67, "confidence": 0.9},
            "category": {"type": "choice", "choice": "UNKNOWN", "confidence": 0.98}}}

        # 4. Legible but ambiguous (e.g. "do the thing tomorrow"): category confidence too low
        self.ambiguous_test_case = {"answers": {
                "is_legible": {"type": "noul", "noul": 0.95, "confidence": 0.9},
                "category": {"type": "choice", "choice": "SCHEDULE_EVENT", "confidence": 0.48,
                            "probabilities": {"SCHEDULE_EVENT": 0.48, "SCHEDULE_TASK": 0.44, "UNKNOWN": 0.08}}}}
            # -> route="UNKNOWN", output=user_input + suffix

            # 5. Model confidently picks UNKNOWN (e.g. "what's the weather?")
        self.unknown_test_case = {"answers": {
        "is_legible": {"type": "noul", "noul": 0.97, "confidence": 0.95},
        "category": {"type": "choice", "choice": "UNKNOWN", "confidence": 0.92}}}
        # -> route="UNKNOWN", output=user_input   (no suffix, because this goes through the success branch)
                    
        # TEST CASES FOR GEMINI-DECISIION-1
        self.gemini_decision_1_good_test_cases = [
        # SCHEDULE_EVENT
        ("Set up a meeting with Anna tomorrow at 2pm", "SCHEDULE_EVENT"),
        ("Add a weekly team standup every Monday at 9am", "SCHEDULE_EVENT"),
        ("幫我在星期五晚上七點安排跟家人的聚餐", "SCHEDULE_EVENT"),
        ("幫我 book 一個明天下午三點的 meeting", "SCHEDULE_EVENT"),

        # UPDATE_EVENT
        ("Move my 3pm meeting to 4pm", "UPDATE_EVENT"),
        ("Add Kevin to Thursday's budget meeting", "UPDATE_EVENT"),
        ("把明天的會議改到下午三點", "UPDATE_EVENT"),
        ("星期五聚餐的地點改成台北車站", "UPDATE_EVENT"),

        # DELETE_EVENT
        ("Cancel my dentist appointment on Friday", "DELETE_EVENT"),
        ("Remove all of my Monday standups from the calendar", "DELETE_EVENT"),
        ("取消明天下午的會議", "DELETE_EVENT"),
        ("把每週三的瑜伽課從行事曆刪掉", "DELETE_EVENT"),

        # LIST_EVENTS
        ("What's on my calendar this week?", "LIST_EVENTS"),
        ("Do I have any meetings tomorrow afternoon?", "LIST_EVENTS"),
        ("我明天有什麼行程？", "LIST_EVENTS"),
        ("列出我下個月所有的會議", "LIST_EVENTS"),

        # SCHEDULE_TASK
        ("Add 'buy milk' to my to-do list", "SCHEDULE_TASK"),
        ("Create a task to submit the report, due Friday", "SCHEDULE_TASK"),
        ("新增一個待辦事項：繳電費，星期五到期", "SCHEDULE_TASK"),
        ("幫我加一個 task：回覆客戶的 email", "SCHEDULE_TASK"),

        # UPDATE_TASK
        ("Change the due date of my report task to Monday", "UPDATE_TASK"),
        ("Rename the 'buy milk' task to 'buy groceries'", "UPDATE_TASK"),
        ("把繳電費的待辦事項延到下星期一", "UPDATE_TASK"),
        ("在買菜的待辦事項加上說明：記得買雞蛋", "UPDATE_TASK"),

        # DELETE_TASK
        ("Delete the 'buy milk' task", "DELETE_TASK"),
        ("Get rid of my entire shopping to-do list", "DELETE_TASK"),
        ("刪除繳電費的待辦事項", "DELETE_TASK"),
        ("把「回覆客戶」這個 task 刪掉", "DELETE_TASK"),

        # LIST_TASKS
        ("Show me my to-do list", "LIST_TASKS"),
        ("Which tasks are due this week?", "LIST_TASKS"),
        ("我還有哪些待辦事項？", "LIST_TASKS"),
        ("列出星期五到期的 tasks", "LIST_TASKS"),

        # UNKNOWN
        ("asdf qwer zzz", "UNKNOWN"),
        ("What's the capital of France?", "UNKNOWN"),
        ("你好，我們今天在工作測試程式", "UNKNOWN"),
        ("香蕉 跑步 藍色 七", "UNKNOWN"),
    ]


# ROUTER_TESTS

class TestRouter(BaseTestClass):
    def setup_method(self):
        """
        Tests with both static and live tests the router, taking in dummy input and dummy response.json simulating that from gemini-decision-1. \n
        Args: monkeypatch A pytest feature that swaps environment variables or other variables for fake ones.
        
        
        """
        super().setup_method()

        self.dummy_input = "你好， 我們今天在工作測試程式這裡" #dummy input
        self.router = router #the router function being tested
        self.fakectx = SimpleNamespace(
            state={"calendar_request": self.dummy_input}
        ) #simulated context
        #simulated context with instance of SimpleNamespace
        self.fakectx.state["calendar_request"] = self.dummy_input

    def _test_base_case_function(self, 
                                 test_case: dict, 
                                 route: str,
                                 ):
        """
        Basic workflow for conducting these unit tests.
        Args: self The instance of the class and its attributes (including monkeypatch)
              test_case dict type that simulates a response.json() from gemini-decision-1
              route str type that dictates the expected output
              
        """
        

        expected_route = route

        test_output = self.router(node_input=test_case, ctx=self.fakectx)

        test_route = test_output.actions.route

        assert test_route == expected_route
        assert test_output.output == self.dummy_input

    def test_happy_case(self):
        """
        Tests the ideal testing case, focusing on legible and clear output. \n
        Args: self The instance of the class and its attributes (including monkeypatch) \n
        
        """
        route = "UPDATE_EVENT"

        self._test_base_case_function(test_case=self.happy_test_case,
                                      route=route,
                                     
                                      )


    def test_boundary_test_case(self):
        """
        Tests the boundary testing case, focusing on slightly murky yet recognizable output.
        Args: self The instance of the class and its attributes (including keywords)

        """

        

        route = "SCHEDULE_TASK"

        self._test_base_case_function(
            test_case=self.boundary_test_case,
            route=route,
            
        )

    def test_low_legibility_test_case(self):
        """
        Tests the case with the lowest legibility, focusing on utter and complete gibberish.
        Args: self The instance of the class and its attributes (including keywords)

        """


        route = "UNKNOWN"


        self._test_base_case_function(
            test_case=self.low_legibility_test_case,
            route=route,
            
        )

    def test_ambiguous_test_case(self):
        """
        Tests the case with the most ambiguity; probabilities all over the damned place.
        Args: self The instance of the class and its attributes (including keywords)

        """

        

        route = "UNKNOWN"

        self._test_base_case_function(
                    test_case=self.ambiguous_test_case,
                    route=route,
        )

    def test_ambiguous_test_case(self):
        """
        Tests the case with the most ambiguity; probabilities all over the place.
        Args: self The instance of the class and its attributes (including keywords)
    
        """
    
        
        route = "UNKNOWN"
    
        self._test_base_case_function(
                        test_case=self.ambiguous_test_case,
                        route=route,
        )

    def test_unknown_test_case(self):
        """
        Tests a completely unknown case.
        Args: self The instance of the class and its attributes (including keywords)
    
        """

       
        route = "UNKNOWN"

        self._test_base_case_function(
            test_case = self.unknown_test_case,
            route=route,
            
        )
        

class TestGeminiDecision1(BaseTestClass):
    """
    Derived from BaseTestClass, this class tests the output of the gemini-decision-1 router to see if it classifies things correctly.
    """
    def setup_method(self):
        """
        Sets up the test cases + attributes from BaseTestClass

        Args: self
        """

        super().setup_method()
        self.router_agent = router_agent
        self.fakectx = SimpleNamespace(
            state={"calendar_request": ""}
        )
        self.sum_cases = 0
        self.total_correct = 0
        self.average_score = 0
        self.wrong = 0

    def test_gemini_decision1_cases(self):
        """
        Takes in a list of tuple test cases from BaseTestClass and then calculates an average correct score. \n
        This approach is much like how a basic neural net is tested.

        Args: self An instance of the class itself.

        """
        CASES = self.gemini_decision_1_good_test_cases

        for case in CASES:
            self.sum_cases += 1
            #seperates both node_input and expected
            node_input, expected = case
            response_json = self.router_agent(node_input=node_input, ctx=self.fakectx)

            legible = response_json["answers"]["is_legible"]["noul"]

            if legible > 0.7:
                output = response_json["answers"]["category"]["choice"]
                
            else:
                output = "UNKNOWN"

            if output == expected:
                self.total_correct += 1
            else:
                self.wrong += 1
                print(f"WRONG: {node_input} | expected {expected}, got {output}")

        self.average_score = self.total_correct / self.sum_cases

        assert self.average_score >= 0.90, f"Score was {self.average_score:.0%}"
