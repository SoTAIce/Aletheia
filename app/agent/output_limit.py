"""Going on after a reply that hit the output limit (D-135, docs/output_limit_plan.md).

A cut reply used to end the whole task. Now the loop asks again, MAX_REPAIRS times in a
row and MAX_RUN_REPAIRS times per run; a successful tool call other than a read starts the row anew (D-146):
- an answer is continued where it stopped, without tools, and the host joins the parts;
- a cut tool call never runs (some providers close its JSON, so it can look complete): the model is
  told to split the content over several calls;
- a reply with nothing visible is asked for again, shorter.

An answer still cut after that is handed over as it is, flagged 'unfinished'. A joined answer is flagged
'joined': the model may stop early in a continuation without saying so.
"""

from __future__ import annotations

from app.agent.step_models import ModelTurn, SystemMessage
from app.agent.tool_calling_model import (ModelContextOverflowError, ModelOutputLimitError, ModelResponseError,
                                          ModelSubstitutedError)

MAX_REPAIRS = 2                          # in a row, without progress in between
MAX_RUN_REPAIRS = 6                      # in the whole run, never reset, so progress cannot buy endless retries
MIN_OVERLAP, MAX_OVERLAP = 20, 2000      # characters repeated at a seam that are dropped

CONTINUE = ('HOST: your previous reply reached the output limit and was cut off. Continue it exactly where it '
            'stopped, up to its real end: your next characters are appended directly to it. Do not repeat '
            'anything, and add no preface or code fence.')
_CUT = 'HOST: your response reached the output limit{limit} before it was complete, so nothing from it was executed. '


def join(first: str, second: str) -> str:
    """The two parts, without a passage the model repeated at the seam. Only an exact repeat counts, and
    only one found nowhere earlier: text that repeats by itself (table rows) is kept."""
    for size in range(min(len(first), len(second), MAX_OVERLAP), MIN_OVERLAP - 1, -1):
        if first.endswith(second[:size]):
            repeated = first.find(second[:size]) == len(first) - size
            return first + second[size:] if repeated else first + second
    return first + second


def _split_note(error: ModelOutputLimitError, names, withheld: bool) -> str:
    note = _CUT.format(limit=f' of {error.output_token_limit} tokens' if error.output_token_limit else '')
    if withheld or not error.had_calls:
        return note + 'Reply again with the answer itself, and keep it shorter.'
    if error.tool_name == 'write_file' and {'write_file', 'edit_file'} <= set(names):
        return note + ('Do it in smaller parts: create the file with a short first part using write_file, then add '
                       'each next part with its own edit_file call.')
    return note + 'Call the tool again with much shorter arguments, splitting the work over several calls.'


class OutputLimitRepair:
    """The cut replies of one AgentLoopRunner.run call."""

    def __init__(self) -> None:
        self.row = 0                         # repairs since the last progress
        self.used = 0                        # repairs of the whole run
        self.text = ''                       # the answer so far, while it is being continued
        self._mark = 0                       # where its parts start in the loop's messages
        self._flags: dict[str, str] = {}     # answer text -> 'joined' or 'unfinished'

    def progressed(self) -> None:
        """A tool call that is not a read succeeded: the work moved on, so the row starts anew."""
        self.row = 0

    def ends(self, error) -> bool:
        """Whether this error only stops the continuation, so the text so far can still be delivered."""
        from app.services.request_fitter import ContextBudgetError
        return bool(self.text) and not isinstance(error, ModelSubstitutedError) and isinstance(
            error, (ModelResponseError, ContextBudgetError, ModelContextOverflowError))

    def retry(self, error, messages: list, names, withheld: bool) -> bool:
        """Take a cut reply and ask the model to go on; False when the repairs are used up."""
        if error.partial_text is not None:
            if not self.text:
                self._mark = len(messages)
            self.text = join(self.text, error.partial_text)
        if self.row >= MAX_REPAIRS or self.used >= MAX_RUN_REPAIRS:
            return False
        self.row += 1
        self.used += 1
        if error.partial_text is not None:
            messages.append(ModelTurn(error.partial_text).to_assistant_message())
            messages.append(SystemMessage(CONTINUE))
        elif self.text:
            messages.append(SystemMessage(CONTINUE))
        else:
            messages.append(SystemMessage(_split_note(error, names, withheld)))
        return True

    def whole(self, content: str | None, messages: list) -> ModelTurn:
        """The finished answer in one piece; the messages used for continuing it are removed."""
        return self._close(join(self.text, content or ''), 'joined', messages)

    def unfinished(self, messages: list) -> ModelTurn:
        return self._close(self.text, 'unfinished', messages)

    def _close(self, text: str, flag: str, messages: list) -> ModelTurn:
        del messages[self._mark:]
        self.text = ''
        self._flags[text.strip()] = flag
        return ModelTurn(text)

    def carry(self, before: str, after: str) -> None:
        """The host cut something off an answer (D-148): what is left keeps the answer's flag."""
        flag = self.flag(before)
        if flag is not None:
            self._flags[after.strip()] = flag

    def flag(self, answer: str) -> str | None:
        """'joined', 'unfinished' or None for the accepted answer."""
        return self._flags.get(answer.strip())
