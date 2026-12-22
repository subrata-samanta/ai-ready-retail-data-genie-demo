# 2. How it gets the SQL right

Text-to-SQL goes wrong in a few familiar ways: the wrong table, a misspelled value, a metric rebuilt with the wrong formula, a
period read differently from how the business means it. Each step below exists to stop one of these.

## Start from governed definitions

The largest gain does not come from the model. FreshCart defines net sales, margin and stock once, in metric views. The agent writes
`MEASURE(gross_margin_pct)` and cannot get the formula wrong, because it never writes the formula. The rules in the prompt say: a trusted
function first, then a metric view, then plain tables. The guard enforces the parts that can be checked, such as never using a
measure without `MEASURE()`.

## Show the whole schema when it fits

Many systems first pick the tables and columns that seem relevant. That step loses information: when it drops a needed column, no later step can
recover. Maamari and others found that recent models do better with the whole schema when it fits in the context
([The Death of Schema Linking?](https://arxiv.org/abs/2408.07702), 2024).

So the agent adds up the size of the schema. Up to `GENIE_SCHEMA_BUDGET` (60,000 characters, roughly 15,000 tokens) everything goes in, and
the provider can cache it. FreshCart fits several times over. Above that size, tables are picked in this order until the budget is full:

1. what the three most similar verified examples use
2. the 12 best metric views and functions
3. the 40 best tables
4. tables that hold a value matched in the question

Search is by keyword (BM25). With `GENIE_EMBED_MODEL` set it also searches by meaning, and the two rankings are merged by reciprocal rank.

## Match names to stored values

"boston seaprt" is in no table. A filter on it returns nothing, and an empty result looks like an answer. The index holds the
distinct values of every column marked for entity matching in the space file, split into three-letter pieces, so a typo only breaks a
few of them. Candidates are then scored by similarity. [CHESS](https://arxiv.org/abs/2405.16755) (2024) showed how much value
retrieval matters; it uses locality-sensitive hashing for the same job.

Columns with 15 values or fewer are listed in full in the schema.

## Write several queries and compare results

One query from one prompt hides its own doubt. The agent writes queries in up to four ways:

| Name | Instruction | When |
|---|---|---|
| direct | Write the simplest query | Always |
| plan | List object, measures, filters and period first, then write | Always |
| decompose | Split into sub-questions, then combine | Only when the first two disagree |
| challenge | Name the likely misreadings, pick the right one, then write | Only when the first two disagree |

Results are compared, not SQL text. Row order, column order, column names and rounding noise do not count as differences. Two queries that reach the same
rows by different routes are good evidence. Two that differ show exactly where the question is ambiguous.

[CHASE-SQL](https://arxiv.org/abs/2410.01943) (ICLR 2025) generates candidates in several ways and picks between them pairwise.
[Agentar-Scale-SQL](https://arxiv.org/abs/2509.24403) (2025) builds on the same idea with more compute per question, and Google describes grouping
candidates by result in its [BIRD entry](https://cloud.google.com/blog/products/databases/how-to-get-gemini-to-deeply-understand-your-database).
Those systems spend many more calls on every question. Stopping when two queries agree keeps the usual cost at four calls.

Within a group of equal results, a verified query wins, then the one with the fewest extra columns.

On FreshCart's 17 benchmark questions this step did not raise the score ([results](06-measure-accuracy.md#results-so-far)). The questions are clear and the metric
views leave little room for error. It should matter more on raw tables and vague questions, which is where the papers measured it. Check it on yours.

## Check before running, repair after

The guard parses each query and checks it without a model:

- one read-only statement, and no function that reads files, calls a URL, reveals a secret or calls a model
- only tables and columns of this space, with the closest names suggested when one is wrong
- metric view rules: `MEASURE()` around measures, no direct joins, no `SELECT *`
- filter values that are not stored, with the closest stored ones

What it finds goes back to the model as a list of problems, and so do errors from the warehouse and empty results. Most mistakes are fixed here
without spending a warehouse query. The model may repeat its query when a warning does not apply.

## Judge only when votes do not settle it

When four queries still give no majority, the model sees one query for each distinct result, with its rows, and picks one. It is asked
twice, the second time in reverse order, because models favor what they read first. Only a choice made both times counts.

## Say how sure it is

| Label | Meaning |
|---|---|
| Trusted | The SQL equals a verified example (with its parameters filled in), or shows columns of a trusted function without changing them. Decided by comparing the parsed queries, never by the model |
| High | At least two independently written queries gave this result, and no other result had as many |
| Medium | One query was written and passed every check, or the judge made the same choice twice |
| Low | The queries disagreed and nothing settled it, or a warning remains |

Agreement is evidence and not proof. Two queries can share the same misreading. The benchmark reports how often high-confidence
answers are right, so you can see how much the label is worth with your model.

## Keep the summary honest

Every number in the summary is looked up in the result, allowing for rounding, percent and thousands. A total that the model added up itself is not in the result, so
the summary is written again. If it happens twice, the text is replaced by the row count. The rows are shown either way.

A number can be in the result and still be used wrongly. In a table of 34 weeks, a small model named the wrong week as the lowest. So the program works out the lowest and highest of
each measure, with the row they are in, and puts them in the prompt. On two such results this gave the right extremes in six summaries out of six. Without it, three of
four had one wrong. What the check cannot catch is a claim without a number, so the prompt asks for plain statements and no judgements.

## Learn from corrections

When an editor corrects a query and verifies it, it becomes an example for the next question. This is the part that improves with use, and
no model has to be trained. See [Use the app](04-use-the-app.md#monitoring).

## How this relates to published scores

On the BIRD test set the papers above report 71.10% (CHESS), 73.0% (CHASE-SQL) and 81.67% (Agentar-Scale-SQL). BIRD gives human performance as 92.96%.
These are their numbers on their benchmark. This agent borrows their techniques and has not been run on BIRD, so it has no score there.

Be careful with small differences between such scores. A [2026 study](https://arxiv.org/abs/2601.08778) found annotation errors in 52.8% of BIRD Mini-Dev and
62.8% of Spider 2.0-Snow. Your own benchmark questions, with answers your team agrees on, tell you more. [Measure accuracy](06-measure-accuracy.md) shows how.

## Left out on purpose

- Fine-tuning. The strongest BIRD systems train their own generators and selectors. That needs labelled questions and hardware, and it has to be
  repeated for each new model.
- Reusing answers to similar questions. "Last week" and "last month" are close in meaning and have different answers. Only identical questions
  are reused.
- Letting the model browse the database with tools. It helps on undocumented schemas. Here the schema is documented, and a fixed
  sequence is easier to test and cheaper to run.
