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
| Correct among answers marked high confidence | Whether the label can be trusted |
| The first query alone would have been right | What you would get without comparing several |
| At least one of the queries was right | The best that a perfect choice between them could reach |
| Median time, model calls per question | What it costs |

When the last-but-one number is much higher than the first, the choice between queries is the weak spot. When both are low, the model lacks knowledge: add a
comment, a synonym, an example or an instruction.

## Results so far

No complete run has been recorded yet, so there is no score to quote. Run the command above with your own model to get one.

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
