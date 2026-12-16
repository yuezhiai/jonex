"""Map user-facing query modes to agent reasoning effort."""
from jonex_wiki.kernel.errors import ValidationError


def agent_effort(mode: str) -> str:
    values = {"fast": "off", "low": "low", "standard": "high", "deep": "max"}
    if mode not in values:
        raise ValidationError("thinking_mode must be fast, low, standard, or deep")
    return values[mode]


def reasoning_options(effort: str, *, followup: bool = False):
    """Auto lets the evidence reader spend extra reasoning only after requesting more material."""
    if effort == "auto":
        effort = "low" if followup else "off"
    if effort == "off":
        return {"thinking": {"type": "disabled"}}
    return {"thinking": {"type": "enabled"}, "reasoning_effort": "max" if effort == "xhigh" else effort}
