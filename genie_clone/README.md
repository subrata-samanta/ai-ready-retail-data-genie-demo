# Genie clone: ask your data in plain language

This folder holds a text-to-SQL agent with a chat app, built after Databricks Genie. You ask a question, it writes
Databricks SQL, runs it, and shows the rows, a chart, the SQL and how sure it is.

It reads the same file that deploys this repository's Genie space
([`freshcart_assistant.space.yml`](../genie_bundle/resources/freshcart_assistant.space.yml)) and the same metric views
([`semantic/`](../semantic/)). Nothing has to be described twice. On a laptop it runs on DuckDB. On Databricks it runs on a
SQL warehouse, with each person's own permissions.

![An answer in the chat app](docs/img/answer.png)

## Quick start

From the repository root, with Python 3.10 or newer:

```bash
pip install -r requirements.txt -r genie_clone/requirements.txt
streamlit run genie_clone/app.py
```

The first start builds the FreshCart demo data (about 20 seconds). Without a language model the app answers only the
verified example questions, word for word. To ask anything you like, connect a model first. For Claude:

```bash
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
export GENIE_LLM=anthropic
python -m genie_clone models              # lists the model ids you can use
export GENIE_MODEL=<one of them>
streamlit run genie_clone/app.py
```

Databricks Model Serving and any OpenAI-compatible server also work. [Configure](docs/03-configure.md) has the settings.

The same agent runs from the command line:

```bash
python -m genie_clone ask "Sales for the boston seaprt store this year"
python -m genie_clone bench               # score the 17 benchmark questions with your model
```

## Documentation

| Doc | What it covers |
|---|---|
| [1. Architecture](docs/01-architecture.md) | The parts, what happens to one question, which file does what |
| [2. How it gets the SQL right](docs/02-how-it-works.md) | Each accuracy technique, the research behind it, what was left out |
| [3. Configure](docs/03-configure.md) | Models, every setting, your own tables instead of FreshCart |
| [4. Use the app](docs/04-use-the-app.md) | The five pages, for people who ask and people who maintain |
| [5. Scaling](docs/05-scaling.md) | Measured limits for rows, tables, names and users |
| [6. Measure accuracy](docs/06-measure-accuracy.md) | The benchmark, its results so far, how to use it as a release gate |
| [7. Deploy on Databricks](docs/07-deploy-on-databricks.md) | Databricks Apps, permissions, chat history in Lakebase |
| [8. Security](docs/08-security.md) | What stops a bad query, who sees what |

## Compared with Genie

| | Databricks Genie | This clone |
|---|---|---|
| Tables in a space | Up to 50 | No fixed limit; measured with 5,005 |
| Questions a minute | 20 per workspace in the UI | Set by your model quota and warehouse; 20 per person by default |
| Data | Unity Catalog | Unity Catalog, or DuckDB locally |
| Language model | Chosen by Databricks | You choose, and you pay for its tokens |
| How sure it is | Trusted label for verified answers | Trusted label, plus high, medium or low confidence with the reason |
| Several queries compared per question | Not documented | Yes, can be switched off |
| Knowledge | Instructions, examples, functions, SQL expressions, joins | The same, read from the same file |
| Benchmarks, monitoring, review requests | Yes | Yes |
| API, embedding, research mode, file uploads, alerts | Yes, depending on the workspace | No |
| Support | Databricks | You |

The Genie limits come from the [Databricks documentation](https://learn.microsoft.com/en-us/azure/databricks/genie-agents/set-up),
read in December 2026.

If Genie is available to you and its limits fit, use Genie: it is run and supported for you. This clone makes sense when you
need more tables than a space allows, your own choice of model, a look inside every step, or development without a workspace.

## What has been checked, and what has not

Checked here: the DuckDB engine returns the same rows as this repository's reference engine for all 23 benchmark and example
queries. The guard, the search, the voting, the app and the store have tests ([`tests/test_genie_clone.py`](../tests/test_genie_clone.py)),
and the store was also run on a real Postgres 16. The scaling numbers were measured with a script you can run yourself.

Not checked here:

- Accuracy with a large commercial model. No such model could be reached from the machine this was built on. A small open model (Qwen3 4B) got
  14 of the 17 benchmark questions right, and its three misses had the right values but too few columns. [Measure accuracy](docs/06-measure-accuracy.md) has the
  details and the command to score your model.
- The Databricks path. Queries, sign-in and permissions follow the documentation and are tested against stand-ins, never against
  a real workspace.
