"""The finish checks of the single loop, in order (D-127, docs/finish_pipeline_plan.md).

When the model replies without tool calls, AgentLoopRunner hands the reply to FinishPipeline.check,
without the copy of the task context it may start with (D-148, answer_repairs.cut_leading_echo).
The reply passes these checks in order; each either lets it through (possibly changed), asks the
model to try again once (Retry), accepts it (Accept) or fails the step by raising:

1 echo and empty replies (D-119): the task context sent back counts as an empty reply
2 a reply that looks like a tool's arguments (D-107); a format repair
3 a JSON envelope around the answer (D-115, D-125); the empty object always, the rest a format repair
4 the finish gate: the team's acceptance and the run's before_finish hooks
5 the reminder to run the tests after a change (D-087)
6 citations (D-098)
7 the output contract (D-093)

FinishState holds what the checks remember between replies of one run. deliver_flagged is the one
way out of an interrupted citation repair: the previous answer, flagged, through the contract only.
Format repairs run only when the model's profile turns them on (D-128, app/agent/answer_repairs.py);
off, a JSON reply is kept as it is and flagged. The behavior is recorded in tests/fixtures/finish_golden/
(tests/test_finish_pipeline.py).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.agent.answer_repairs import (ECHO_REMINDER, EMPTY_REMINDER, ENVELOPE_REMINDER, HOLLOW_REMINDER,
                                     answer_envelope, context_echo, expects_json, format_repairs_on,
                                     tool_args_match, tool_args_reminder)
from app.agent.step_models import SystemMessage, ToolsShownOnly
from app.agent.step_runner import StepContractError, StepFinishRejectedError, StepFormatError


@dataclass(slots=True)
class FinishState:
    """What the finish checks remember across the replies of one run."""

    empty_replies: int = 0              # empty, echoed and hollow replies share the bound
    tool_args_reminded: bool = False
    envelope_reminded: bool = False
    finish_rejected: bool = False
    reminded: bool = False              # the reminder to run the tests was sent
    citation_repaired: bool = False
    citation_pending: bool = False      # the model is answering the citation repair
    previous_citation_answer: str | None = None
    contract_repaired: bool = False     # the model is answering the contract repair


@dataclass(frozen=True, slots=True)
class Retry:
    """Ask the model again: these host messages, after its own reply when keep_reply is set."""

    messages: tuple
    keep_reply: bool = True


@dataclass(frozen=True, slots=True)
class Accept:
    """The final answer."""

    text: str
    output: object = None
    citations: tuple = ()
    problems: tuple = ()


@dataclass(slots=True)
class _Answer:
    text: str
    echoed: bool = False
    output: object = None
    citations: tuple = field(default_factory=tuple)
    problems: tuple = field(default_factory=tuple)


class FinishPipeline:
    """The finish checks of one AgentLoopRunner.run call."""

    def __init__(self, runner, context, options):
        self._runner, self._context, self._options = runner, context, options
        self.state = FinishState()
        self._format_repairs = format_repairs_on(getattr(runner, '_model', None))

    def _repair(self):
        self._runner.format_repair_count += 1

    async def check(self, turn, *, refs, request_tools, tools, results, spent):
        """Run a reply without tool calls through the checks; returns Retry or Accept, or raises."""
        answer = _Answer((turn.content or '').strip())
        for stage in (self._empty, self._tool_args, self._envelope, self._gate, self._remind,
                      self._citations, self._contract):
            verdict = await stage(answer, refs=refs, request_tools=request_tools, tools=tools,
                                  results=results, spent=spent)
            if verdict is not None:
                return verdict
        return Accept(answer.text, answer.output, answer.citations, answer.problems)

    # ---- 1 echo and empty replies ----

    async def _empty(self, answer, *, refs, **_):
        from app.agent.agent_loop import _REPAIRS
        runner, state = self._runner, self.state
        answer.echoed = bool(answer.text) and context_echo(answer.text, self._context)
        if answer.echoed:
            # The task context sent back counts as an empty reply (D-119), in every state.
            runner._envelope_event('echo')
            answer.text = ''
        if answer.text:
            return None
        if state.contract_repaired:
            runner._contract_event('fail', 1)
            raise StepContractError('Model returned no answer during output contract repair', tuple(refs))
        if state.citation_pending and state.previous_citation_answer is not None:
            return self.deliver_flagged()
        if state.empty_replies >= _REPAIRS:
            raise StepFormatError('The model returned no answer', tuple(refs))
        state.empty_replies += 1
        self._repair()
        return Retry((SystemMessage(ECHO_REMINDER if answer.echoed else EMPTY_REMINDER),), keep_reply=False)

    # ---- 2 a reply that looks like tool arguments ----

    async def _tool_args(self, answer, *, request_tools, tools, **_):
        from app.agent.agent_loop import CONTROL_TOOLS
        if (not self._format_repairs or self.state.tool_args_reminded
                or isinstance(request_tools, ToolsShownOnly)):
            return None
        matched_tool = tool_args_match(answer.text, tools, CONTROL_TOOLS)
        if matched_tool is None:
            return None
        self.state.tool_args_reminded = True
        return Retry((SystemMessage(tool_args_reminder(matched_tool)),))

    # ---- 3 JSON envelope ----

    async def _envelope(self, answer, *, refs, **_):
        from app.agent.agent_loop import _REPAIRS
        runner, state = self._runner, self.state
        runner.json_answer = False
        if runner._output_contract is not None or expects_json(self._context):
            return None
        kind, inner = answer_envelope(answer.text)
        if kind == 'hollow':
            runner._envelope_event('hollow')
            if state.empty_replies >= _REPAIRS:
                raise StepFormatError('The model returned no answer', tuple(refs))
            state.empty_replies += 1
            self._repair()
            return Retry((SystemMessage(HOLLOW_REMINDER),))
        if kind == 'plain':
            return None
        if not self._format_repairs:
            # Format repairs off (D-128): any JSON object is kept as it is, and flagged (D-125).
            runner._envelope_event('kept')
            runner.json_answer = True
            return None
        if kind == 'single':
            runner._envelope_event('unwrapped')
            answer.text = inner
        elif kind == 'other' and not state.envelope_reminded:
            state.envelope_reminded = True
            runner._envelope_event('reminded')
            self._repair()
            return Retry((SystemMessage(ENVELOPE_REMINDER),))
        elif kind == 'other':
            # Still a JSON object after the reminder: kept as it is, and flagged (D-125).
            runner._envelope_event('kept')
            runner.json_answer = True
        return None

    # ---- 4 finish gate ----

    async def gate(self):
        """The finish gate for any final answer: None when allowed, else the host's message to the
        model; a second rejection in one run fails it."""
        decision = await self._runner._before_finish(self._context)
        if decision.allow:
            return None
        if self.state.finish_rejected:
            raise StepFinishRejectedError('the finish gate rejected the answer twice')
        self.state.finish_rejected = True
        return SystemMessage('HOST: ' + decision.reason)

    async def _gate(self, answer, **_):
        message = await self.gate()
        return None if message is None else Retry((message,))

    # ---- 5 remind to run ----

    async def _remind(self, answer, *, results, spent, **_):
        from app.agent.agent_loop import REMIND_TO_RUN, _changed_without_passing_run
        state = self.state
        if not (self._options.remind_to_run and _changed_without_passing_run(results)):
            return None
        if not state.reminded and not spent and not state.contract_repaired and not state.citation_pending:
            # Once: the second answer finishes, marked unverified (D-087).
            state.reminded = True
            return Retry((SystemMessage(REMIND_TO_RUN),))
        self._runner.unverified = True
        return None

    # ---- 6 citations ----

    async def _citations(self, answer, **_):
        runner, state = self._runner, self.state
        if not runner._check_citations:
            return None
        from app.agent.citations import citation_repair_instruction, cited_refs
        cited = cited_refs(answer.text)
        if not (cited or state.citation_pending):
            return None
        answer.citations, answer.problems = runner._resolve_citations(answer.text)
        if not answer.problems:
            state.citation_pending = False
            runner._citation_event('pass', len(cited), 0)
            return None
        if not state.citation_repaired and not state.contract_repaired:
            state.citation_repaired = True
            state.citation_pending = True
            state.previous_citation_answer = answer.text
            self._repair()
            runner._citation_event('repair', len(cited), len(answer.problems))
            ledger = runner._ledger()
            valid_refs = ledger.valid() if ledger is not None else set()
            return Retry((SystemMessage(citation_repair_instruction(answer.problems, valid_refs)),))
        state.citation_pending = False
        runner._citation_event('flagged', len(cited), len(answer.problems))
        return None

    # ---- 7 output contract ----

    async def _contract(self, answer, *, refs, **_):
        runner, state = self._runner, self.state
        contract = runner._output_contract
        if contract is None:
            return None
        checked = contract.check(answer.text)
        if checked.ok:
            runner._contract_event('pass', 0)
            answer.text, answer.output = checked.text, checked.value
            return None
        if not state.contract_repaired:
            state.contract_repaired = True
            self._repair()
            runner._contract_event('repair', len(checked.errors))
            return Retry((SystemMessage(contract.repair_instruction(checked.errors)),))
        runner._contract_event('fail', len(checked.errors))
        raise StepContractError('Final answer did not conform to the output schema', tuple(refs))

    # ---- an interrupted citation repair ----

    def deliver_flagged(self):
        """The citation repair was interrupted (empty reply, malformed or real tool call): the previous
        answer is delivered with its invalid refs flagged (D-098), through the output contract only."""
        runner, state = self._runner, self.state
        state.citation_pending = False
        text = state.previous_citation_answer
        citations, problems = runner._resolve_citations(text)
        runner._citation_event('flagged', len(citations) + len(problems), len(problems))
        contract = runner._output_contract
        if contract is None:
            return Accept(text, None, citations, problems)
        checked = contract.check(text)
        if checked.ok:
            runner._contract_event('pass', 0)
            return Accept(checked.text, checked.value, citations, problems)
        state.contract_repaired = True
        self._repair()
        runner._contract_event('repair', len(checked.errors))
        return Retry((SystemMessage(contract.repair_instruction(checked.errors)),), keep_reply=False)
