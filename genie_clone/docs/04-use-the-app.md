# 4. Use the app

```bash
streamlit run genie_clone/app.py
```

## Chat

Type a question, or click one of the suggested ones. While the agent works you see each step, and the rows appear before the summary. The input is locked until
the answer is there. To stop a question, click New chat or open another one. If you go to another page before the answer is there, the question
is asked again when you come back.

![Chat](img/chart.png)

An answer has up to three tabs. Chart appears when the result has a shape that suits one: a line for periods, bars for categories, number tiles
for a single row. With several measures you switch between them; two scales are never put in one chart. Table shows all rows
and sorts when you click a column. SQL shows the query that ran.

Below the tabs:

- The label (Trusted, High, Medium or Low confidence) opens to say why, and shows the other queries that were tried, the time and the tokens.
- Thumbs up or down is a quick rating. A thumbs down puts the question in the review queue.
- Ask for review sends the answer to an editor.
- CSV runs the query again with up to 100,000 rows.

Follow-ups work as in a conversation: after "Net sales by region last week", type "and margin?" or "only Canada". The agent looks at the last six
turns. Start a new chat for a new subject, since old context can pull a question the wrong way.

"Compare several queries" in the sidebar is on by default. Switched off, the agent writes one query. That takes three model calls instead of four or more, and the
label is never higher than Medium unless the query is trusted.

Your chats are listed in the sidebar and only you can see them there. Editors can see the questions and SQL of everyone on the Monitoring page.

## Data

Lists every table, metric view and function the agent may read, with descriptions, synonyms and which columns are matched to stored values. If a
question is about something that is not here, the agent says so.

## Instructions

Shows what the agent was taught: text, verified example queries, business terms. Editors can add text and examples here. A query can only be
verified after it passes the guard and has been run, so whoever verifies it has seen its rows.

Knowledge added here is used from the next question on, by every copy of the app. It lives in the app's database, on top of the space file. To move
it into version control:

```bash
python -m genie_clone export        # prints YAML for the space file
```

Add it to the space file through a pull request, deploy, then delete it in the app.

## Benchmarks

Shows the questions with known answers. With a model connected, editors can run them all and compare the agent's query with the expected one side by
side. The page runs one question at a time. For large sets use the [command line](06-measure-accuracy.md).

## Monitoring

For editors: how many questions, how many people, how many failed, ratings and the median time, with every question in a table.

The review queue comes first. It holds answers with a thumbs down and those sent for review. Open one, correct the SQL, run it, and press Verify.
From then on that question gets the verified query and the Trusted label, and similar questions get it as an example. A verified question is matched in every chat, so write it
out in full: "Weekly net sales of the Boston Seaport store this year", not "and only for Boston?". The form starts with the agent's own reading of the question.

![Monitoring](img/monitoring.png)
