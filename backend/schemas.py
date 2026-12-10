"""The exact shape of what each LLM agent must answer, and of what the fixed steps pass along.

The provider is asked for these shapes (structured output) and every answer is checked again here before it is
used: once by the broker when it arrives, once by the step that uses it. An answer that does not fit is asked for
once more and then treated as an error, never patched up by guessing.
"""
from __future__ import annotations

LABELS = ["Meetings", "Requests", "Questions", "Finance", "Legal", "People and HR", "Updates (FYI)", "Newsletters",
          "Spam", "Other"]
NO_REPLY_LABELS = ("Newsletters", "Spam")

IDENTIFY = {
    "type": "object", "additionalProperties": False,
    "required": ["intent", "priority", "label", "needs_reply", "summary", "event"],
    "properties": {
        "intent": {"type": "string", "description": "What the sender wants, in a few words."},
        "priority": {"type": "string", "enum": ["high", "normal", "low"]},
        "label": {"type": "string", "enum": LABELS},
        "needs_reply": {"type": "boolean", "description": "False for FYI mail, newsletters and spam."},
        "summary": {"type": "string", "description": "One or two plain sentences."},
        "event": {"type": "object", "additionalProperties": False,
                  "description": "A meeting or event the email invites the reader to. found is false otherwise.",
                  "required": ["found", "title", "date", "start", "end", "location", "timezone_note", "online"],
                  "properties": {
                      "found": {"type": "boolean"},
                      "online": {"type": "boolean",
                                 "description": "True when it is a call or video meeting rather than in person."},
                      "title": {"type": "string", "description": "Short name of the meeting; empty if none."},
                      "date": {"type": "string", "description": "YYYY-MM-DD, or empty if the email gives no date."},
                      "start": {"type": "string", "description": "HH:MM (24 h), or empty if not stated."},
                      "end": {"type": "string", "description": "HH:MM (24 h), or empty if not stated."},
                      "location": {"type": "string", "description": "Place or call link as written; empty if none."},
                      "timezone_note": {"type": "string",
                                        "description": "Time zone if the email names one, else empty."}}},
    },
}

WRITE = {
    "type": "object", "additionalProperties": False,
    "required": ["action", "tool", "meeting_minutes", "subject", "body", "attachment_needed"],
    "properties": {
        "action": {"type": "string", "enum": ["draft", "use_tool"]},
        "tool": {"type": "string", "enum": ["none", "suggest_follow_up"]},
        "meeting_minutes": {"type": "integer", "description": "Length of the meeting to look for; 0 when no tool."},
        "subject": {"type": "string"},
        "body": {"type": "string", "description": "The full reply, ready to send. Empty when action is use_tool."},
        "attachment_needed": {"type": "object", "additionalProperties": False, "required": ["needed", "what"],
                              "description": "Whether the reply should carry a file a person must add.",
                              "properties": {"needed": {"type": "boolean"},
                                             "what": {"type": "string", "description": "Which file; empty if none."}}},
    },
}

BY_NAME = {"identify": IDENTIFY, "write": WRITE}

# What one run hands back to the app (broker.run). The app checks it before a person sees anything.
RESULT = {
    "type": "object",
    "required": ["intent", "priority", "label", "summary", "similar", "draft", "follow_up"],
    "properties": {
        "intent": {"type": "string"},
        "priority": {"type": "string", "enum": ["high", "normal", "low"]},
        "label": {"type": "string"},
        "summary": {"type": "string"},
        "similar": {"type": "array", "items": {                       # the nearest past emails that were used
            "type": "object", "required": ["subject", "score"],
            "properties": {"subject": {"type": "string"}, "score": {"type": "number"},
                           "reply_snippet": {"type": "string"}}}},
        "draft": {"type": ["object", "null"], "required": ["to", "subject", "body"],     # null: no reply needed
                  "properties": {"to": {"type": "string"}, "cc": {"type": "array", "items": {"type": "string"}},
                                 "subject": {"type": "string"}, "body": {"type": "string"}}},
        "cc_suggestions": {"type": "array", "items": {                # chosen by code, never by the LLM
            "type": "object", "required": ["addr", "reason", "prefill"],
            "properties": {"addr": {"type": "string"}, "name": {"type": "string"}, "reason": {"type": "string"},
                           "prefill": {"type": "boolean"}}}},
        "superseded": {"type": "array", "items": {"type": "string"}},
        "attachment_expected": {"type": "object", "required": ["needed", "why"],    # a warning on the Emails tab
                                "properties": {"needed": {"type": "boolean"}, "why": {"type": "string"},
                                               "what": {"type": "string"}}},  # older emails of the thread whose draft this replaces
        "event": {"type": ["object", "null"], "required": ["title", "date", "start", "end", "clash"],   # an invite
                  "properties": {"title": {"type": "string"}, "date": {"type": "string"},
                                 "start": {"type": "string"}, "end": {"type": "string"},
                                 "location": {"type": "string"}, "timezone_note": {"type": "string"},
                                 "time_known": {"type": "boolean"}, "checked": {"type": "boolean"},
                                 "time_suggested": {"type": "boolean"},     # no clear time: a free time filled in
                                 "clash": {"type": "array", "items": {"type": "object"}}, "mode": {"type": "string"},
                                 "online": {"type": "boolean"},             # a call or video meeting: offer a Meet link
                                 "attendees": {"type": "array", "items": {   # chosen by code, like cc_suggestions
                                     "type": "object", "required": ["addr", "prefill"],
                                     "properties": {"addr": {"type": "string"}, "name": {"type": "string"},
                                                    "reason": {"type": "string"}, "prefill": {"type": "boolean"}}}}}},
        "follow_up": {"type": ["object", "null"], "required": ["when", "note"],          # null: nothing suggested
                      "properties": {"when": {"type": "string"}, "note": {"type": "string"},
                                     "start": {"type": "string"}, "end": {"type": "string"},   # for Add to calendar
                                     "title": {"type": "string"}, "by_rule": {"type": "boolean"},
                                     "attendees": {"type": "array", "items": {"type": "object"}}}},
        "redaction": {"type": "object", "required": ["on"],           # what was hidden from the LLM provider
                      "properties": {"on": {"type": "boolean"}, "why": {"type": "string"}, "items": {"type": "number"},
                                     "kinds": {"type": "array", "items": {"type": "string"}}}},
        "broker": {"type": "array", "items": {                        # every call the sandbox asked for
            "type": "object", "required": ["kind", "target", "allowed"],
            "properties": {"kind": {"type": "string"}, "target": {"type": "string"}, "tool": {"type": "string"},
                           "agent": {"type": "string"}, "allowed": {"type": "boolean"},
                           "reason": {"type": "string"}}}},
        "usage": {"type": "object", "properties": {"agents": {"type": "array", "items": {
            "type": "object", "required": ["agent", "input_tokens", "output_tokens", "seconds"],
            "properties": {"agent": {"type": "string"}, "model": {"type": "string"},
                           "input_tokens": {"type": "number"}, "output_tokens": {"type": "number"},
                           "seconds": {"type": "number"}}}}}},
    },
}

_PY = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "object": dict, "array": list,
       "null": type(None)}


def problems(value, schema: dict, path: str = "answer") -> list[str]:
    """Everything wrong with `value` for `schema`; an empty list means it fits."""
    out: list[str] = []
    kinds = schema.get("type") or []
    kinds = kinds if isinstance(kinds, list) else [kinds]
    if kinds and not any(isinstance(value, _PY[k]) and not (k in ("integer", "number") and isinstance(value, bool))
                         for k in kinds):
        return [f"{path} should be a {' or '.join(kinds)}"]
    if "enum" in schema and value not in schema["enum"]:
        out.append(f"{path} should be one of {schema['enum']}")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        out += [f"{path}.{key} is missing" for key in schema.get("required", []) if key not in value]
        if schema.get("additionalProperties") is False:
            out += [f"{path}.{key} is not expected" for key in value if key not in props]
        for key, sub in props.items():
            if key in value:
                out += problems(value[key], sub, f"{path}.{key}")
    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            out += problems(item, schema["items"], f"{path}[{i}]")
    return out
