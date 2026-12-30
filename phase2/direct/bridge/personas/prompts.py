"""The persona tool's prompts: prompts.yaml, by "<mode>.<name>". Only this file needs PyYAML, and only when a prompt is used."""
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict

FILE = Path(__file__).resolve().parent / "prompts.yaml"
FIELD = re.compile(r"\{([a-z_]+)\}")       # the JSON examples have a quote, a space or a line break after their brace
FIELDS = {                                 # every prompt the code uses, with the names it fills in
    "failures.system": "", "failures.inputs": "thread failures", "failures.output_format": "handles",
    "failures.output_format_repair": "handles", "failures.refused": "draft reasons",
    "agree.roster_system": "author_rule", "agree.author_left_out": "author", "agree.author_included": "author",
    "agree.roster_user": "thread", "agree.persona_system": "", "agree.persona_inputs": "thread handle texts",
    "agree.persona_history": "handle texts", "agree.persona_others": "others", "agree.persona_rejected": "error handle",
    "replay.comment": "agent", "replay.repair": "agents", "replay.repair_replay": "number thread failures",
    "replay.repair_comparison": "comparison", "replay.ping_system": "", "replay.ping_user": "",
    "replay.ping_json_system": "", "replay.ping_json_user": "",
}


@lru_cache(maxsize=None)
def _load(file: Path) -> Dict[str, str]:
    """All prompts, checked together, so that a mistake in the file shows before the first paid call."""
    import yaml
    try:
        data = yaml.safe_load(file.read_text(encoding="utf-8"))
        out = {f"{mode}.{name}": text for mode, entries in data.items() for name, text in entries.items()}
    except (yaml.YAMLError, AttributeError) as exc:
        raise ValueError(f"cannot read {file}: {exc}") from exc
    for name, fields in FIELDS.items():
        if not isinstance(out.get(name), str) or not out[name].strip():
            raise ValueError(f"{file} has no text for {name}")
        found = set(FIELD.findall(out[name]))
        if found != set(fields.split()):
            raise ValueError(f"{file}: {name} must have the fields {{{fields.replace(' ', '}, {')}}}, "
                             f"it has {sorted(found) or 'none'}")
    return out


def prompt(name: str, **values: Any) -> str:
    """The prompt with its {fields} filled in, in one pass: braces inside a value stay as they are."""
    return FIELD.sub(lambda m: str(values[m[1]]), _load(FILE)[name])
