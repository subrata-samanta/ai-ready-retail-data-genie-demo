# 6. Measure accuracy

You cannot tell from a demo whether an agent is right. The space file therefore holds 17 questions with a correct query for each, and one command scores
the agent on them:

```bash
python -m genie_clone bench                        # all questions
python -m genie_clone bench --only "north east"    # questions containing these words
python -m genie_clone bench --fast                 # one query per question instead of several
python -m genie_clone bench --out result.json      # every query, result and token count
```

## How an answer is scored

The correct query and the agent's query both run, and their rows are compared. Row order, column order, column names and rounding do not matter. An extra column
is allowed: someone who asked for sales by region and also got the margin was answered. A missing column, a missing row or another number is wrong.

During a benchmark nothing is taken from memory. Verified queries are not reused, so the model has to write each one.

The report has these lines:

| Line | Why it is there |
|---|---|
| Correct, questions the model has not seen | The number to quote |
| Correct, questions that are also example queries | Easier, because the prompt contains the answer |
| Counted as wrong only because columns are missing | The values were right, the answer was incomplete |
| Correct among answers marked high confidence | Whether the label can be trusted |
| The first query alone would have been right | What you would get without comparing several |
| At least one of the queries was right | The best that a perfect choice between them could reach |
| Median time, model calls per question | What it costs |

If at least one query was right far more often than the final answer, the choice between queries is the weak spot. If neither is good, the model lacks knowledge: add a
comment, a synonym, an example or an instruction.

## Results so far

One model has been measured: Qwen3 4B Instruct, a small open model, running on a CPU. It was the largest that was practical on the machine this was built on. No
large commercial model could be reached from there, so their score is unknown. Do not assume it; run the command.

| | Qwen3 4B Instruct, December 2026 |
|---|---:|
| Correct, all 17 questions | 14 (82%) |
| Correct, the 13 questions the model has not seen | 11 (85%) |
| Correct among answers marked high confidence | 14 of 17 |
| The first query alone would have been right | 15 |
| Model calls per question | 4.5 |

In all three misses the values shown were right, and columns that the expected query returns were missing:

- "What is our like-for-like growth by region this year?" The agent gave the growth, without the sales of both years and the number of stores.
- "Which stores opened in FY2025?" It gave the store name, without the opening date and the format.
- "What were net sales and margin by region last week?" It gave margin in percent, without the amount. One of its two queries was complete, but the vote kept the one with
  fewer columns. Since then a verified query wins such a tie. Applying the new rule to the recorded queries gives 15 of 17.

The full run was not repeated after that change, nor after later changes to the prompts that read the question and write the summary. The new reading prompt was tried on
all 17 questions and none changed its meaning. The prompt that writes SQL is the same as in the run.

These still count as wrong, because the space's owners decided what a complete answer is. The report now shows how many misses are of this kind.

Three things to take from this:

- The metric views carry a small model a long way. Every number it returned was right.
- Comparing several queries did not help here. The first query alone would have scored 15. These questions are clear and the definitions are strict, so there was little to
  disagree about. The published gains come from harder benchmarks. Run with and without `--fast` on your own questions, and switch it off if it earns nothing.
- All 17 answers were marked high confidence, so the label did not separate the good from the incomplete. Two queries can agree and leave out the same column.

One summary also said that the figures covered "comparable stores only", which was not true. The check on summaries covers numbers and not such
claims. The SQL tab shows what was really asked.

Seventeen questions are few. The difference between 14 and 15 is noise.

## Use it as a release gate

```bash
python -m genie_clone bench --min 0.9              # exit code 1 below 90%
```

Run it when the space file, a metric view, a prompt or the model changes. A model can answer differently from one run to the next, so with 17 questions a
difference of one or two says little. Add questions until a real difference shows: 50 to 100 from the questions people actually ask is a good
size.

Good benchmark questions come from the Monitoring page. Take real wording, typos included. Cover each metric, each way of naming a period, and the questions
that went wrong before. Do not copy benchmark questions into the example queries, or the first number stops meaning anything.

## Add a question

Benchmarks live in the space file, in the same format as in Genie, so they also work there:

```yaml
benchmarks:
  questions:
    - id: 0123456789abcdef0123456789abcdef        # any 32 hexadecimal characters
      question: ["What was turnover in the north east last week?"]
      answer:
        - format: SQL
          content:
            - "SELECT MEASURE(net_sales) AS net_sales FROM ..."
```
