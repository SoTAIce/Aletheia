"""Whether a tool's output may carry someone else's text, and whether its arguments leave this
machine; plus the task-level mark set once a task has read such output (D-118,
docs/injection_taint_plan.md).

Both properties are decided by the host, never by the model. A tool's own declaration on its
ToolDefinition wins; otherwise the built-in tables below apply. Tools from a user's own MCP server
(D-095) are declared by their adapter: untrusted and sending out unless listed in the server's
``trusted`` setting. A new built-in tool that reads outside content must be added to
UNTRUSTED_OUTPUT here.

After the mark is set, calls that send data out (egress, or an 'external' effect, and with
AGENT_TAINT_ASK_WRITES also writes and runs) ask the user first; with no one to ask they are
denied. Explicit permission rules still win (D-094).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.agent.hooks import AFTER_TOOL
from app.agent.run_meter import current_meter

# Output written by others: web search results and knowledge base chunks (sources may be web
# pages, PDF or Word files, D-110, D-111). Attachments are marked per output by
# read_context_artifact (ToolOutput.untrusted).
UNTRUSTED_OUTPUT = frozenset({'search_web', 'retrieve_knowledge'})
# Arguments sent to a third party: the search query.
EGRESS = frozenset({'search_web'})

TAINTED = 'tainted'      # the reason a gate passes to an asker for a call asked because of the mark


def untrusted_output_of(definition) -> bool:
    declared = getattr(definition, 'untrusted_output', None)
    if isinstance(declared, bool):
        return declared
    return getattr(definition, 'name', None) in UNTRUSTED_OUTPUT


def egress_of(definition) -> bool:
    declared = getattr(definition, 'egress', None)
    if isinstance(declared, bool):
        return declared
    return getattr(definition, 'name', None) in EGRESS


@dataclass(slots=True)
class TaintState:
    """One task's mark. The service keeps it with the task, so a resumed task keeps it; team
    members and research sub-loops share the run's hooks and so mark the same task.

    Also an observer: a successful call whose output is untrusted sets the mark.
    """

    source: str | None = None        # the first tool whose output set the mark
    asked: int = 0
    denied: int = 0
    allowed_rest: bool = False       # the user allowed sending data out for the rest of the task
    name: str = field(default='taint', init=False)

    @property
    def tainted(self) -> bool:
        return self.source is not None

    def observe(self, event: dict) -> None:
        if (event.get('type') == AFTER_TOOL and event.get('success') is True
                and event.get('untrusted_output') is True and self.source is None):
            tool = event.get('tool')
            self.source = tool if isinstance(tool, str) and tool else 'unknown'
        if self.source is not None:
            meter = current_meter()       # this run's usage reports the mark, a resumed run too
            if meter is not None and meter.taint_state is not self:
                meter.attach_taint(self)

    def needs_ask(self, event: dict, *, ask_writes: bool = False) -> bool:
        """True when this before_tool call must be asked because the task read outside content."""
        if not self.tainted or self.allowed_rest:
            return False
        effect = event.get('effect')
        if event.get('egress') is True or effect == 'external':
            return True
        return ask_writes and effect in ('write', 'run')

    def usage(self) -> dict | None:
        if not self.tainted:
            return None
        return {'source': self.source, 'asked': self.asked, 'denied': self.denied}


def tainted_reason(state: TaintState) -> str:
    """Fixed English text for the model when a marked call cannot be asked; never the arguments."""
    return (f'this task has read external content (from {state.source}); sending data out needs '
            "the user's confirmation, and no one can answer here")
