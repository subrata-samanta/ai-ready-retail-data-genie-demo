"""The chat app. Run it from the repository root:

    streamlit run genie_clone/app.py
"""
from __future__ import annotations

import getpass
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:                         # streamlit puts this folder on the path, not the repository
    sys.path.insert(0, str(ROOT))

import pandas as pd                                    # noqa: E402
import streamlit as st                                 # noqa: E402

from genie_clone import bench, charts                  # noqa: E402
from genie_clone.agent import Agent, Preview, Step     # noqa: E402
from genie_clone.guard import check                    # noqa: E402
from genie_clone.llm import LLMError, open_llm         # noqa: E402
from genie_clone.settings import Settings              # noqa: E402
from genie_clone.store import Store                    # noqa: E402
from genie_clone.warehouse import QueryError, open_warehouse     # noqa: E402

CSS = """<style>
[data-testid="stBottomBlockContainer"] {max-width: 960px;}
.block-container {padding-top: 3.6rem; padding-bottom: 7rem; max-width: 960px;}
h1 {font-size: 1.7rem !important; font-weight: 600 !important; letter-spacing: -0.01em;}
h3 {font-size: 1.05rem !important; font-weight: 600 !important;}
[data-testid="stSidebar"] button[kind="tertiary"] {justify-content: flex-start; width: 100%; padding: .35rem .5rem; border-radius: 6px;}
[data-testid="stSidebar"] button[kind="tertiary"] p {white-space: nowrap; overflow: hidden; text-overflow: ellipsis; font-size: .88rem;}
[data-testid="stSidebar"] button[kind="tertiary"]:hover {background: rgba(34,114,180,.08);}
[data-testid="stMetricValue"] {font-size: 1.9rem; font-weight: 600;}
</style>"""


# ---- shared across sessions -------------------------------------------------------------------------
@st.cache_resource
def shared():
    settings = Settings()
    if settings.warehouse == "duckdb" and not Path(settings.duckdb_path).exists():
        from genie_clone.local_build import build
        build(settings.duckdb_path)
    return settings, open_warehouse(settings), open_llm(settings), Store(settings.store_url)


@st.cache_resource(max_entries=2, show_spinner="Loading the space")
def agent_for(stamp: str) -> Agent:
    """One agent for each version of the added knowledge. Questions already running keep the version they started with."""
    settings, warehouse, llm, store = shared()
    return Agent(settings, warehouse, llm, store)


def who() -> tuple[str, str | None]:
    """(user, access token). Databricks Apps signs people in and forwards who they are; on a laptop it is you."""
    if os.environ.get("DATABRICKS_APP_NAME"):
        h = st.context.headers
        user, token = h.get("X-Forwarded-Email"), h.get("X-Forwarded-Access-Token")
        if not user or (not token and os.environ.get("GENIE_USER_AUTH", "on") != "off"):
            st.error("This app runs every query with your own permissions, but your sign-in was not forwarded. "
                     "Ask the app's owner to turn on user authorization with the sql scope.")
            st.stop()
        return user, token
    return getpass.getuser(), None


def dark() -> bool:
    return getattr(st.context.theme, "type", "light") == "dark"


# ---- chat -------------------------------------------------------------------------------------------
def busy() -> bool:
    """A question waits in the session until its answer is saved. Until then, controls that would start the page again are off."""
    return "pending" in st.session_state


def open_chat(conversation: str | None):
    st.session_state.conversation = conversation
    st.session_state.pop("pending", None)
    st.rerun()


def chat():
    asked = st.session_state.get("pending")
    too_many = asked and STORE.asked_since(USER, 60) >= SETTINGS.questions_per_minute
    if too_many:
        del st.session_state.pending
    with st.sidebar:
        if st.button("New chat", icon=":material/add:", width="stretch"):
            open_chat(None)
        thorough = st.toggle("Compare several queries", value=True, disabled=not AGENT.llm.ready or busy(),
                             help="Writes the SQL in independent ways and checks that the results agree. Off is faster and less certain.")
        past = STORE.conversations(USER)
        if past:
            st.caption("Your chats")
        for c in past:
            row = st.columns([6, 1], gap=None, vertical_alignment="center")
            current = c["id"] == st.session_state.get("conversation")
            if row[0].button(f"**{charts.escape(c['title'])}**" if current else charts.escape(c["title"]), key=f"open-{c['id']}", type="tertiary"):
                open_chat(c["id"])
            if row[1].button("", icon=":material/delete:", key=f"del-{c['id']}", type="tertiary", help="Delete this chat"):
                STORE.delete(c["id"], USER)
                if current:
                    open_chat(None)
                st.rerun()

    conversation = st.session_state.get("conversation")
    turns = STORE.messages(conversation, USER) if conversation else []
    hello = st.empty()
    if not turns and not asked:
        with hello.container():
            welcome()
    for i, m in enumerate(turns):
        with st.chat_message("user", avatar=":material/person:"):
            st.write(charts.escape(m["question"]))
        with st.chat_message("assistant", avatar=":material/auto_awesome:"):
            show_answer(m["answer"], m["id"], last=i == len(turns) - 1, message=m)

    typed = st.chat_input("Ask a question about your data", key="ask", disabled=busy())
    if typed:
        st.session_state.pending = typed
        st.rerun()
    if asked:
        with st.chat_message("user", avatar=":material/person:"):
            st.write(charts.escape(asked))
        with st.chat_message("assistant", avatar=":material/auto_awesome:"):
            if too_many:
                st.warning(f"You have asked {SETTINGS.questions_per_minute} questions in the last minute. Wait a moment and try again.")
            else:
                run_question(asked, turns, thorough)


def welcome():
    st.title(AGENT.space.title)
    st.write("Ask a question in plain language. Every answer shows the rows and the SQL behind it.")
    if not AGENT.llm.ready:
        st.info("No language model is connected, so only the verified questions below can be answered. "
                "See `genie_clone/docs/03-configure.md` to connect one.", icon=":material/info:")
    questions = [q for q in AGENT.space.sample_questions] if AGENT.llm.ready else [e.question for e in AGENT.space.examples if not e.params]
    cols = st.columns(2)
    for i, q in enumerate(questions[:6]):
        if cols[i % 2].button(q, key=f"sample-{i}", width="stretch"):
            st.session_state.pending = q
            st.rerun()


def run_question(question: str, turns: list[dict], thorough: bool):
    history = [{"question": m["question"], "sql": m["answer"]["sql"], "summary": m["answer"]["text"]} for m in turns]
    status, early = st.status("Thinking", expanded=True), st.empty()
    try:
        for event in AGENT.ask(question, history, TOKEN, thorough=thorough):
            if isinstance(event, Step):
                status.update(label=charts.escape(event.text), expanded=True)     # an update that leaves this out closes the box
                status.write(charts.escape(event.text))
            elif isinstance(event, Preview):          # rows first, words later
                status.update(label="Writing the summary", expanded=True)
                df = pd.DataFrame(event.result.plain(200), columns=unique(event.result.columns))
                early.dataframe(df, hide_index=True, column_config=column_config(df, charts.formats(event.sql, list(df.columns), df, AGENT.space)))
        st.session_state.conversation, _ = STORE.save(USER, st.session_state.get("conversation"), question, event.to_dict())
    except Exception:
        del st.session_state.pending                  # do not ask it again and again
        raise
    del st.session_state.pending
    st.rerun()


def show_answer(a: dict, key: str, last: bool, message: dict):
    if a["kind"] == "error":
        st.error(charts.escape(a["text"]), icon=":material/error:")
    else:
        st.markdown(charts.escape(a["text"]))
    if a["kind"] == "data" and a["columns"]:
        show_result(a, key)
    elif a["sql"]:
        with st.expander("The last query that was tried"):
            st.code(a["sql"], language="sql")
    if a["kind"] == "data":
        actions(a, key, message)
    if last and a["follow_ups"]:
        box = st.container(gap=None)
        for i, q in enumerate(a["follow_ups"]):
            if box.button(charts.escape(q), key=f"next-{key}-{i}", icon=":material/subdirectory_arrow_right:", type="tertiary", disabled=busy()):
                st.session_state.pending = q
                st.rerun()


def show_result(a: dict, key: str):
    df = pd.DataFrame(a["rows"], columns=unique(a["columns"]))
    fmt = charts.formats(a["sql"], list(df.columns), df, AGENT.space)
    spec = charts.pick(df)
    names = (["Chart"] if spec.form in ("line", "bar") else []) + ["Table", "SQL"]
    if spec.form == "tiles":
        for col, m in zip(st.columns(max(3, len(spec.measures))), spec.measures):
            col.metric(charts.label(m), charts.show(df[m].iloc[0], fmt.get(m, ""), compact=True))
    tabs = dict(zip(names, st.tabs(names)))
    if "Chart" in tabs:
        with tabs["Chart"]:
            measure = spec.measures[0]
            if len(spec.measures) > 1:
                measure = st.segmented_control("Measure", spec.measures, default=measure, format_func=charts.label, key=f"m-{key}",
                                               label_visibility="collapsed", disabled=busy()) or measure
            else:
                st.caption(charts.label(measure))
            st.altair_chart(charts.draw(df, spec, measure, fmt.get(measure, ""), dark()), width="stretch", theme=None, key=f"c-{key}-{measure}")
            if spec.form == "bar" and len(df) > charts.MAX_BARS:
                st.caption(f"First {charts.MAX_BARS} of {len(df)} rows. The table has all of them.")
    with tabs["Table"]:
        st.dataframe(df, hide_index=True, column_config=column_config(df, fmt), key=f"t-{key}")
        if a["truncated"]:
            st.caption(f"The first {len(df):,} rows. The full result has more.")
    with tabs["SQL"]:
        st.code(a["sql"], language="sql")


def column_config(df: pd.DataFrame, fmt: dict[str, str]) -> dict:
    return {c: st.column_config.NumberColumn(charts.label(c), format={"currency": "dollar", "percentage": "percent"}.get(fmt.get(c), "localized"
                                             if not charts.TIME.search(c.lower()) else "%d")) if c in fmt else st.column_config.Column(charts.label(c)) for c in df}


def actions(a: dict, key: str, message: dict):
    row = st.columns([2.4, 1.2, 1.6, 1.4, 3], vertical_alignment="center", gap="small")
    with row[0].popover(":blue[Trusted]" if a["trusted"] else f"{a['confidence'].capitalize()} confidence",
                        icon=":material/verified:" if a["trusted"] else {"high": ":material/check_circle:", "medium": ":material/help:"}.get(
                            a["confidence"], ":material/warning:"), type="tertiary"):
        st.write(charts.escape(a["why"]))
        for t in a["attempts"]:
            st.caption(f"**{t['strategy']}**{' (used)' if t['chosen'] else ''}: "
                       + (f"{t['rows']} rows" if t["ran"] else "did not run") + (f", {t['repairs']} repairs" if t["repairs"] else "")
                       + ("; " + charts.escape("; ".join(t["problems"])) if t["problems"] else ""))
            if not t["chosen"]:
                st.code(t["sql"], language="sql")
        u = a["usage"]
        st.caption(f"{a['seconds']:.1f} s, {u.get('calls', 0)} model calls, {u.get('input', 0):,} tokens in ({u.get('cached', 0):,} cached), {u.get('output', 0):,} out")
    with row[1]:
        given = {1: 1, -1: 0}.get(message["rating"])
        rating = st.feedback("thumbs", key=f"r-{key}", default=given, disabled=busy())
        if rating is not None and rating != given:
            STORE.feedback(key, USER, rating=1 if rating else -1)
    if message["review"]:
        row[2].caption("Review requested" if message["review"] == "requested" else "Reviewed")
    elif row[2].button("Ask for review", key=f"v-{key}", icon=":material/rate_review:", type="tertiary", disabled=busy()):
        STORE.feedback(key, USER, review="requested")
        st.rerun()
    row[3].download_button("CSV", data=lambda: full_csv(a["sql"]), file_name="answer.csv", mime="text/csv", key=f"d-{key}",
                           icon=":material/download:", type="tertiary", on_click="ignore", help="Runs the query again, with up to 100,000 rows")


def full_csv(sql: str) -> bytes:
    r = AGENT.warehouse.run(sql, limit=100_000, token=TOKEN)
    return pd.DataFrame(r.rows, columns=r.columns).to_csv(index=False).encode()


def unique(names: list[str]) -> list[str]:
    seen: dict[str, int] = {}
    out = []
    for n in names:
        seen[n] = seen.get(n, 0) + 1
        out.append(n if seen[n] == 1 else f"{n}_{seen[n]}")
    return out


# ---- data and instructions --------------------------------------------------------------------------
def data():
    st.title("Data")
    st.write("The agent can read these objects and nothing else.")
    kinds = {"table": "Table", "metric_view": "Metric view", "function": "Trusted function"}
    for o in sorted(AGENT.space.objects.values(), key=lambda o: (list(kinds)[::-1].index(o.kind), o.name)):
        with st.expander(f"**{o.name}**  ·  {kinds[o.kind]}  ·  {len(o.columns)} columns"):
            st.write(o.comment)
            df = pd.DataFrame([{"Name": c.name, "Role": c.kind, "Type": c.type.lower(), "Description": c.comment,
                                "Also called": ", ".join(c.synonyms), "Values matched": c.match} for c in o.columns])
            st.dataframe(df if df["Type"].any() else df.drop(columns="Type"), hide_index=True)      # metric views do not state types


def instructions():
    st.title("Instructions")
    st.write(f"What the owners of this data taught the agent. The base is `{Path(SETTINGS.space_file).name}`; knowledge added here comes on top.")
    text, examples, terms = st.tabs(["Text", "Example queries", "Business terms"])
    added = STORE.knowledge()
    with text:
        st.markdown(AGENT.space.instructions.replace("$", "\\$").replace("## ", "#### "))
        if EDITOR:
            with st.form("add-text", clear_on_submit=True):
                body = st.text_area("Add an instruction", placeholder="When users say 'peak weeks' they mean fiscal weeks 42 to 48.")
                if st.form_submit_button("Add") and body.strip():
                    STORE.add_knowledge("instruction", "", body.strip(), USER)
                    st.rerun()
    with examples:
        if EDITOR:
            with st.expander("Add a verified query", icon=":material/add:"):
                add_example("", "", "new")
        for e in AGENT.space.examples:
            with st.expander(e.question + ("  ·  added in the app" if e.source == "app" else "")):
                st.code(e.sql, language="sql")
                for p in e.params:
                    st.caption(f":{p['name']} = {p['description']}")
    with terms:
        st.dataframe(pd.DataFrame([{"Term": s["name"], "Also called": ", ".join(s["synonyms"]), "SQL": s["sql"], "When": s["instruction"]}
                                   for s in AGENT.space.snippets]), hide_index=True)
    if added and EDITOR:
        st.subheader("Added in the app")
        for k in added:
            row = st.columns([8, 1])
            row[0].write((k["question"] or k["body"]) + f"  \n:gray[{k['kind']}, by {k['author']}]")
            if row[1].button("", icon=":material/delete:", key=f"k-{k['id']}", type="tertiary"):
                STORE.remove_knowledge(k["id"])
                st.rerun()


def add_example(question: str, sql: str, key: str, message: str | None = None):
    """A query becomes verified only after it passes the guard, runs, and a person has seen its rows."""
    q = st.text_input("Question, complete enough to make sense outside its chat", question, key=f"aq-{key}")
    s = st.text_area("SQL", sql, height=200, key=f"as-{key}")
    checked = check(s, AGENT.space, AGENT.index) if s.strip() else None
    if checked and not checked.ok:
        st.error(" ".join(checked.errors))
    ready = bool(q.strip() and checked and checked.ok)
    row = st.columns([1, 1, 4])
    if row[0].button("Run", key=f"ar-{key}", disabled=not ready):
        try:
            r = AGENT.warehouse.run(checked.sql, limit=100, token=TOKEN)
            st.session_state[f"seen-{key}"] = checked.sql
            st.dataframe(pd.DataFrame(r.plain(), columns=unique(r.columns)), hide_index=True)
        except QueryError as e:
            st.error(str(e))
    if row[1].button("Verify", key=f"av-{key}", type="primary", disabled=not ready or st.session_state.get(f"seen-{key}") != checked.sql,
                     help="Run it first"):
        STORE.add_knowledge("example", q.strip(), checked.sql, USER)
        for name in ("aq", "as", "seen"):
            st.session_state.pop(f"{name}-{key}", None)      # an empty form for the next one
        if message:
            STORE.close_review(message)
        st.rerun()


# ---- quality ----------------------------------------------------------------------------------------
def benchmarks():
    st.title("Benchmarks")
    st.write("Questions with a known answer. A run asks each one from scratch and compares the rows with the expected rows.")
    results = st.session_state.get("bench")
    if EDITOR and AGENT.llm.ready and st.button("Run benchmarks", type="primary", icon=":material/play_arrow:"):
        items, bar, results = AGENT.space.benchmarks, st.progress(0.0, "Starting"), []
        for i, b in enumerate(items):
            bar.progress(i / len(items), b["question"])
            results.append(bench.grade(AGENT, b))
        bar.empty()
        st.session_state.bench = results
    elif not AGENT.llm.ready:
        st.info("Connect a language model to run the benchmarks.", icon=":material/info:")
    if results:
        st.text(bench.report(results))
    by_question = {r["question"]: r for r in results or []}
    for b in AGENT.space.benchmarks:
        r = by_question.get(b["question"])
        icon = None if not r else ":material/check_circle:" if r["correct"] else ":material/cancel:"
        with st.expander(b["question"], icon=icon):
            left, right = st.columns(2)
            left.caption("Expected")
            left.code(b["sql"], language="sql")
            if r:
                left.text(r["expected"])
                right.caption(f"Agent: {'correct' if r['correct'] else 'wrong'}, {r['confidence'] or r['kind']}")
                right.code(r["sql"] or r["text"], language="sql")
                right.text(r["got"])


def monitoring():
    st.title("Monitoring")
    if not EDITOR:
        st.info("Only editors of this space can see everyone's questions.")
        return
    days = st.segmented_control("Period", [1, 7, 30, 90], default=7, format_func=lambda d: "Today" if d == 1 else f"{d} days") or 7
    log = [m for m in STORE.recent(5000) if m["asked"] > time.time() - days * 86400]
    if not log:
        st.write("No questions in this period.")
        return
    df = pd.DataFrame(log)
    answered, rated = df[df.kind == "data"], df[df.rating != 0]
    tiles = st.columns(5)
    tiles[0].metric("Questions", f"{len(df):,}")
    tiles[1].metric("People", f"{df.owner.nunique():,}")
    tiles[2].metric("Failed", f"{(df.kind == 'error').mean():.0%}")
    tiles[3].metric("Rated good", f"{(rated.rating > 0).mean():.0%}" if len(rated) else "–", help=f"{len(rated)} ratings")
    tiles[4].metric("Median time", f"{answered.seconds.median():.1f} s" if len(answered) else "–")
    queue = df[(df.review == "requested") | ((df.rating < 0) & (df.review != "done"))]
    st.subheader(f"To review ({len(queue)})")
    st.write("Questions people doubted. Correct the SQL, run it, and verify it: the agent then uses it for this question and learns from it for similar ones.")
    for m in queue.head(20).to_dict("records"):
        with st.expander(f"{charts.escape(m['question'])}  ·  {'asked for review' if m['review'] == 'requested' else 'rated bad'}"):
            add_example(m["understood"], m["sql"], m["id"], m["id"])
            if st.button("Close without a change", key=f"close-{m['id']}", type="tertiary"):
                STORE.close_review(m["id"])
                st.rerun()
    st.subheader("All questions")
    df["asked"] = pd.to_datetime(df.asked, unit="s")
    shown = {"asked": "Asked (UTC)", "owner": "Person", "question": "Question", "kind": "Outcome", "confidence": "Confidence",
             "seconds": "Seconds", "rating": "Rating", "trusted": "Trusted by", "sql": "SQL"}
    st.dataframe(df[list(shown)].rename(columns=shown), hide_index=True)


# ---- page -------------------------------------------------------------------------------------------
st.set_page_config(page_title=Settings().title, page_icon=":material/auto_awesome:", layout="centered")
st.html(CSS)
try:
    SETTINGS, _, _, STORE = shared()
    USER, TOKEN = who()
    AGENT = agent_for(STORE.knowledge_stamp())
except (LLMError, QueryError) as error:
    st.error(str(error))
    st.stop()
EDITOR = SETTINGS.can_edit(USER)
page = st.navigation([st.Page(chat, title="Chat", icon=":material/forum:", default=True), st.Page(data, title="Data", icon=":material/database:"),
                      st.Page(instructions, title="Instructions", icon=":material/menu_book:"),
                      st.Page(benchmarks, title="Benchmarks", icon=":material/fact_check:"),
                      st.Page(monitoring, title="Monitoring", icon=":material/monitoring:")], position="top")
page.run()
