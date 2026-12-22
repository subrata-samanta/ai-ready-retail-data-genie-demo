"""Every prompt the agent uses.

`system` is identical for every question on a space and comes first, so model providers can cache it. What
changes per question (matched values, similar examples, history, the question) goes in the user message.
"""
from __future__ import annotations

from .space import Example, Object, Space

STATIC_EXAMPLES = 20                                  # up to this many verified examples are always shown

RULES = """You are the data analyst behind "{title}". You answer business questions by writing Databricks SQL on the governed data below.

Rules for every query:
- Use only the objects listed here, by their full three-part name. Never invent a table, column or value.
- Prefer a trusted function when one answers the question, then a metric view, then plain tables.
- On a metric view, write each measure as MEASURE(name) and end with GROUP BY ALL when you also select fields. Never SUM or AVG a measure, and never rebuild one from parts.
- A metric view cannot be joined and does not allow SELECT *. Aggregate it in a CTE first, then join the CTE.
- Filter with the exact stored values. The lists below and the matches given with a question show how values are spelled.
- Boolean flags such as is_fiscal_ytd are filters: WHERE is_fiscal_ytd. Prefer them to date arithmetic.
- Return the columns the question asks for and no others. Name them in plain snake_case.
- Add ORDER BY when the answer is a ranking or a time series. Add LIMIT only when the question asks for a number of rows.
- When an example below matches the question, reuse its query and change only what the question changes."""

STRATEGIES = {
    "direct": "Write the simplest query that answers the question. Reply with the query in one ```sql block and nothing else.",
    "plan": ("First write a short plan: the object, the measures, the fields to group by, each filter with its exact stored value, "
             "the period, the order. Check each item against the schema. Then give the query in one ```sql block."),
    "decompose": ("Break the question into the smallest sub-questions. Say in one line how each is answered, then combine them, with "
                  "one CTE per sub-question only where one SELECT cannot do it. Give the final query in one ```sql block."),
    "challenge": ("First name the two most likely ways to misread this question, and say which reading the instructions, synonyms and "
                  "examples support. Then write the query for that reading in one ```sql block."),
}


def system(space: Space, objects: list[Object], values: dict, all_objects: bool) -> str:
    parts = [RULES.format(title=space.title)]
    parts.append("# Data\n" + "\n".join(o.prompt(values) for o in objects))
    if not all_objects:
        parts.append("This is the part of a larger catalog that fits the question. If it cannot answer the question, say so.")
    if space.joins:
        parts.append("# How tables join\n" + "\n".join(f"- {j}" for j in space.joins))
    if space.snippets:
        lines = []
        for s in space.snippets:
            also = f" (also called: {', '.join(s['synonyms'])})" if s["synonyms"] else ""
            lines.append(f"- {s['name']}{also}, {s['kind'][:-1]}: {s['sql']}" + (f" -- {s['instruction']}" if s["instruction"] else ""))
        parts.append("# Business terms\n" + "\n".join(lines))
    if space.instructions:
        parts.append("# Instructions from the owners of this data\n" + space.instructions)
    if len(space.examples) <= STATIC_EXAMPLES:
        parts.append(examples(space.examples))
    return "\n\n".join(p for p in parts if p)


def examples(items: list[Example]) -> str:
    if not items:
        return ""
    blocks = []
    for e in items:
        params = "".join(f"\n-- :{p['name']} = {p['description']}" for p in e.params)
        blocks.append(f"Question: {e.question}\n```sql\n{e.sql}{params}\n```")
    return ("# Verified example queries\nReplace a :parameter with a literal value; keep the rest as it is.\n" + "\n\n".join(blocks))


UNDERSTAND = """{context}

Decide how to handle the last question. Do not write SQL.
- intent "data": the data above can answer it. This is the usual case. Misspelled or partial names are fine: the matched values settle them, so never ask about spelling.
- intent "clarify": only when the owners' instructions name this exact situation as one to ask about, or the question has no measure and none is implied. Never ask twice in a row.
- intent "unavailable": the question is about something this data does not hold. Say what is missing and what you can answer instead.
- intent "chat": a greeting, thanks, or a question about what you can do.
Fill in:
- question: the last question, complete enough for someone who has not seen the conversation. If it leans on an earlier turn, add the measure, period and filters it takes from there. What the last question names replaces what it named before: after "Units sold by brand in Paris in May", "only Rome" becomes "Units sold by brand in Rome in May". If it is complete already, repeat it unchanged. Do not add details that nobody mentioned.
- reply: what to say to the user for "clarify", "unavailable" and "chat"; empty for "data".
- entities: names of stores, products, places, brands or categories in the question, as the user typed them.
- search_terms: business words that describe the data needed, with common synonyms."""

UNDERSTAND_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["intent", "question", "reply", "entities", "search_terms"],
    "properties": {"intent": {"type": "string", "enum": ["data", "clarify", "unavailable", "chat"]},
                   "question": {"type": "string"}, "reply": {"type": "string"},
                   "entities": {"type": "array", "items": {"type": "string"}},
                   "search_terms": {"type": "array", "items": {"type": "string"}}}}


def matched(values: list[dict]) -> str:
    if not values:
        return ""
    return "Stored values that look like words in the question (use one only if it is what the user means):\n" + "\n".join(
        f"- '{v['asked']}' -> {v['where']} = '{v['value']}'" for v in values)


def conversation(history: list[dict], question: str, today: str, values: list[dict]) -> str:
    """The recent turns. Older turns are dropped: a follow-up refers to what was just said."""
    lines = [f"Today is {today}."]
    if history:
        lines.append("Conversation so far:")
        for h in history[-6:]:
            lines.append(f"User: {h['question']}")
            if h.get("sql"):
                lines.append(f"Assistant ran:\n{h['sql']}")
            if h.get("summary"):
                lines.append(f"Assistant said: {h['summary'][:600]}")
    if values:
        lines.append(matched(values))
    lines.append(f"Last question: {question}")
    return "\n".join(lines)


def generate(context: str, strategy: str) -> str:
    return f"{context}\n\n{STRATEGIES[strategy]}"


def question_context(question: str, original: str, today: str, values: list[dict], similar: str, previous_sql: str) -> str:
    parts = [f"Today is {today}."]
    if similar:
        parts.append(similar)
    if values:
        parts.append(matched(values))
    if previous_sql:
        parts.append(f"The previous query in this conversation, for follow-up questions:\n```sql\n{previous_sql}\n```")
    if original.strip().lower() != question.strip().lower():
        parts.append(f"The user typed: {original}")
    parts.append(f"Question: {question}")
    return "\n\n".join(parts)


def repair(context: str, sql: str, problems: list[str]) -> str:
    return (f"{context}\n\nThis query was tried:\n```sql\n{sql}\n```\nProblems:\n" + "\n".join(f"- {p}" for p in problems)
            + "\n\nFix the cause. If a problem does not apply, keep the query as it is. Reply with the corrected query in one ```sql block and nothing else.")


JUDGE_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["reason", "choice"],
                "properties": {"reason": {"type": "string"}, "choice": {"type": "string"}}}


def judge(context: str, candidates: list[tuple[str, str]]) -> str:
    """candidates: (sql, result preview), shown as A, B, C ..."""
    shown = "\n\n".join(f"## {chr(65 + i)}\n```sql\n{sql}\n```\nResult:\n{preview}" for i, (sql, preview) in enumerate(candidates))
    return (f"{context}\n\nThese queries were written for the question and return different results.\n\n{shown}\n\n"
            "Compare them on: the measure asked for, the period, the filters and their values, the level of detail, and the rules "
            "above. First say in one or two sentences where they differ and which reading is right. Then choose the letter of the best one.")


RESPOND_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["summary", "follow_ups"],
                  "properties": {"summary": {"type": "string"}, "follow_ups": {"type": "array", "items": {"type": "string"}}}}


def respond(question: str, sql: str, table: str, note: str, extremes: str = "") -> str:
    if extremes:
        table += f"\n\nLowest and highest over all rows. Use these when you describe a range, a peak or a low:\n{extremes}"
    return (f"Question: {question}\n\nThis query ran:\n```sql\n{sql}\n```\n\nResult{note}:\n{table}\n\n"
            "Write the answer for a business user.\n"
            "- summary: one to three sentences. Lead with the answer. Follow the owners' instructions for summaries. Quote numbers only from "
            "the result, rounded; do not calculate new ones. Say what the numbers show without judging them: no \"strong\", \"steady\" or "
            "\"consistent\", and no reasons the data does not give. Do not mention SQL, tables or column names. Markdown bold is fine for the "
            "main number.\n"
            "- follow_ups: three short questions this user might ask next, that this data can answer.")
