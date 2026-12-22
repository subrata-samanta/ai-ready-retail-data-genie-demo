# 8. Security

A language model can be talked into writing almost anything. The design therefore assumes that any query may be hostile, and puts the limits outside the
model.

## What stops a bad query

1. The guard (`guard.py`) parses each query and lets through exactly one `SELECT`. It refuses writes, several statements, tables outside the space,
   files, and session changes.
2. Functions the parser does not know are refused unless they are on a list of safe ones. That keeps out `read_files`, `http_request`, `secret`, `java_method` and
   `ai_query`, and whatever Databricks adds next. Functions the parser knows by name are allowed, except those that call a model or reach files.
3. The database has the last word. On Databricks each query runs with the rights of the person who asked. On DuckDB the file is opened read-only, access to
   files and the network is off, and a query cannot change those settings.
4. Limits on rows, time and questions per minute keep one person from using up everything.

The guard depends on how the SQL parser names functions, so `requirements.txt` keeps sqlglot within one major version. Run the tests before you raise it.

Text in the data is a risk too. A product name could contain instructions to the model. The worst it can reach is a wrong query, which still has to
pass the guard, or a wrong summary next to the real rows. Links and images in a summary are shown as plain text, so the browser never loads an address that a
hostile value made the model write.

## Who sees what

On Databricks Apps, the app takes the person's email and access token from the request. If either is missing it shows an error and answers nothing. It
does not fall back to its own, wider rights. The token is read on every request and never stored.

- Results in memory are kept for five minutes per person. The key contains a hash of the person's token, so nobody gets rows that another person fetched.
- The query cache shared between people holds SQL only. Everybody runs it with their own rights.
- Chats are filtered by owner in every read.
- Editors see all questions, the SQL and the ratings, but not the rows. Tell your users.

`GENIE_USER_AUTH=off` turns this around: all queries run as the app, and everybody sees what the app may see. Use it only when everyone may see everything in the space.

Locally there is no sign-in. The app uses your computer's user name, and everybody who can open the page is that user. Do not expose a local app to a network.

## Stored values

To correct "boston seaprt", the app keeps the distinct values of columns marked for entity matching. The app's own identity reads them, so row filters of the
person asking do not apply, and any user may see such a value as a suggestion. Mark store, product and brand names. Do not mark names of customers,
email addresses, or anything whose existence is confidential.

## What leaves your environment

The model provider receives the question, the schema with its comments, the instructions and examples, matched values, and up to 50 rows of each result. For a
judged question it also gets up to 12 rows from each candidate. If that is not acceptable for your data, use Databricks Model Serving or a model you host yourself.

## What is stored

Chats are stored with their questions, SQL, summaries and up to 1,000 rows per answer. Rows stay readable to their owner even if that person later loses
access to the table. Deleting a chat deletes its rows. There is no automatic expiry, so plan one if your rules require it. In Postgres:

```sql
DELETE FROM messages WHERE asked < extract(epoch FROM now() - interval '90 days');
```

Keys are read from environment variables or the Databricks sign-in. They are never logged, stored or shown.
