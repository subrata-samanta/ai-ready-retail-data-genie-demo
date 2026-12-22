# 5. Scaling

"Large" can mean four different things: many rows, many tables, many names, or many people. Each one is handled in a different place, and each was measured.

All numbers come from `python -m genie_clone scale ...` on one machine with 4 CPU cores and 15 GB of memory. The extra tables and names are made up. No
language model was involved, so these numbers say how fast and complete the machinery is and nothing about accuracy.

## Rows

The warehouse does the work, and only the answer leaves it. The app never loads a table. Results are cut at 5,000 rows, a query stops after 120
seconds, and the model sees at most 50 rows.

The FreshCart facts were repeated 100 and 700 times, and the 17 benchmark queries were each run once on DuckDB:

| Sales lines | Stock rows | File | Median | 95th percentile |
|---:|---:|---:|---:|---:|
| 14,586,600 | 5,205,200 | 547 MB | 33 ms | 239 ms |
| 102,106,200 | 36,436,400 | 3.9 GB | 181 ms | 1,692 ms |

The slowest query at 102 million lines is the like-for-like comparison of two years.

DuckDB on one machine is meant for development. For billions of rows use a Databricks SQL warehouse, which reads in parallel and scales out. The
agent sends it the same SQL. That path was not measured here.

What helps on the warehouse: cluster the fact tables on the date and the most used key, materialize the metric views that are asked most, and choose
a warehouse that can run several clusters for busy hours.

```bash
python -m genie_clone scale rows --size 100
```

## Tables

A schema up to about 60,000 characters goes into the prompt whole. Beyond that the agent searches.

FreshCart's 5 objects were hidden among 5,000 invented tables, of which 250 were metric views. The invented ones use retail words on purpose, such as
`sales_store_daily` and `promotion_product_forecast`. For each of the 17 benchmark questions the test asks whether every table that the correct query needs reached the model.

| | Needed tables found | Search time, median |
|---|---:|---:|
| Table descriptions only | 17 of 17 | 9 ms |
| With example queries (none of them a benchmark question) | 17 of 17 | 15 ms |

Read this with care. In an earlier version three questions failed, because `sales_metrics` was crowded out by hundreds of tables with "sales" or "promotion" in
the name. Ranking metric views and functions apart from raw tables fixed that, so the search was improved with these same questions in view. In your catalog,
check it with your own benchmark. The model also adds synonyms to the search in real use, and this test leaves that out.

Loading metadata takes two queries per schema on Databricks, whatever the number of tables.

```bash
python -m genie_clone scale catalog --size 5000
```

## Names

Value matching has to find "boston seaprt" among all stores, products and brands. Sixty made-up names were each misspelled by one letter and put in a
question ("What did ... sell last week?").

| Indexed names | Index size | Right name first | Among the 8 offered | Median time per question |
|---:|---:|---:|---:|---:|
| 100,000 | 24 MB | 60 of 60 | 60 of 60 | 323 ms |
| 1,000,000 | 238 MB | 57 of 60 | 59 of 60 | 571 ms |

The time is for all word groups of the question together. When the model has already picked out the name, one lookup is enough. At a million names, building the index took
7 seconds.

A column is indexed up to `GENIE_MAX_VALUES` values, 100,000 by default, most frequent first.

```bash
python -m genie_clone scale values --size 1000000
```

## People

The app keeps chats, feedback and knowledge in a database and nothing important in memory. You can run as many copies as you need behind a load
balancer that keeps a browser session on one copy (Streamlit needs that). With more than one copy, use Postgres for `GENIE_STORE_URL`.

To see what the app itself adds, people asked three questions each while the model was replaced by a stand-in that waits two seconds and returns the known
query. One process on 4 cores:

| People at once | Model calls allowed at once | Questions a minute | Median time per question |
|---:|---:|---:|---:|
| 50 | 32 (default) | 223 | 12.0 s |
| 50 | 400 | 450 | 6.5 s |
| 100 | 400 | 827 | 6.9 s |

Three model calls in a row take 6 seconds, so with enough calls allowed the app adds under a second. With the default of 32 the queue for model calls is the
limit. Raise `GENIE_MAX_LLM_CALLS` to what your model quota allows. Real numbers depend on the speed and rate limit of your model, and
on how many queries your warehouse runs at once.

```bash
GENIE_MAX_LLM_CALLS=400 python -m genie_clone scale users --size 50
```

## Cost per question

The usual question takes four model calls with nearly the same prompt. The schema, instructions and examples come first and do not change, so providers that cache prompts charge
less for repeats. For FreshCart that prefix is about 4,000 tokens. The label under each answer shows the tokens used, and how many came from
the cache.

Ways to spend less, with the cheapest in accuracy first:

- Verify the questions that are asked most. They need one model call, for the summary.
- Use a smaller `GENIE_FAST_MODEL`.
- Switch off "Compare several queries" for simple use.
