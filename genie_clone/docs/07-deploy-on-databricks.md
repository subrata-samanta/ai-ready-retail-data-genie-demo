# 7. Deploy on Databricks

Databricks Apps hosts the Streamlit app inside your workspace, signs people in, and passes on who they are.

These steps follow the Databricks documentation as of December 2026. They have not been run against a real workspace. The staged folder below was
started locally, and it refused to answer without a forwarded sign-in, as it should.

## Before you start

- The gold tables and metric views exist in Unity Catalog. [Run it on Databricks](../../docs/09-run-on-databricks.md) creates them for FreshCart.
- You have a SQL warehouse and a model serving endpoint for chat.
- The Databricks CLI is signed in: `databricks auth login`.
- User authorization for Databricks Apps is switched on in the workspace.

## 1. Try it from your laptop first

```bash
export GENIE_WAREHOUSE=databricks DATABRICKS_WAREHOUSE_ID=<id> GENIE_LLM=databricks GENIE_MODEL=<endpoint>
python -m genie_clone ask "What were total sales last week?"
python -m genie_clone bench --min 0.9
```

This runs as you. If the benchmark is not good enough here, it will not be better in the app.

## 2. Put the files together

Databricks Apps reads `app.yaml` and `requirements.txt` from the top of the source folder, so copy what is needed into a folder of its own:

```bash
mkdir -p build/app/genie_bundle
cp -r genie_clone freshcart semantic build/app/
cp -r genie_bundle/resources build/app/genie_bundle/
cp genie_clone/app.yaml genie_clone/requirements.txt build/app/
rm -rf build/app/genie_clone/var
```

Edit `build/app/app.yaml`: set `GENIE_CATALOG`, and put the emails of the people who may add knowledge in `GENIE_EDITORS`.

## 3. Create the app

```bash
databricks apps create genie-clone
```

In the app's settings:

1. Add a SQL warehouse resource with the key `sql-warehouse` and permission Can use.
2. Add a serving endpoint resource with the key `serving-endpoint` and permission Can query.
3. Under user authorization, add the scope `sql`.

Then upload and deploy:

```bash
databricks sync build/app /Workspace/Users/<you>/genie-clone
databricks apps deploy genie-clone --source-code-path /Workspace/Users/<you>/genie-clone
```

## 4. Grant access

Two identities read data, and they need different rights.

People run their own queries, so each of them needs `USE CATALOG`, `USE SCHEMA` and `SELECT` on the tables and metric views, and Can use on the warehouse.
Row filters and column masks apply to them as anywhere else.

The app's service principal reads table descriptions at start and the values of columns marked for entity matching. It needs `USE CATALOG`,
`USE SCHEMA`, and `SELECT` on the tables that have such columns:

```sql
GRANT USE CATALOG ON CATALOG freshcart TO `<app service principal>`;
GRANT USE SCHEMA, SELECT ON SCHEMA freshcart.gold TO `<app service principal>`;
GRANT USE SCHEMA, SELECT, EXECUTE ON SCHEMA freshcart.semantic TO `<app service principal>`;
```

Those values are visible to everyone who uses the app. Read [Security](08-security.md#stored-values) before you mark a column.

## 5. Keep the chat history

The local disk of an app is emptied when it restarts. For anything beyond a trial, keep chats and knowledge in Lakebase, the Postgres service of Databricks:

1. Add a Lakebase database resource with the key `postgres`. Databricks creates a Postgres role for the app and sets `PGHOST`, `PGUSER` and `PGDATABASE`.
2. In `app.yaml`, set `GENIE_STORE_URL` to `postgresql+psycopg://` and `ENDPOINT_NAME` to the endpoint's resource name
   (`projects/<id>/branches/<id>/endpoints/<id>`).
3. In `requirements.txt`, uncomment `psycopg`.

The empty address is intended: the Postgres driver takes the rest from the `PG...` variables. Sign-in tokens for Lakebase last one hour, so the app asks for
a new one with every new connection.

The store was tested on a normal Postgres 16 with a stand-in for the token service. Check the value that the `postgres` resource key gives you for
`ENDPOINT_NAME`; if it is not the endpoint's resource name, write the name in directly.

## 6. Keep it healthy

- Run `python -m genie_clone bench --min 0.9` in CI whenever the space file, the metric views or the model change.
- Restart the app after changing tables, or to pick up new store and product names. The index is rebuilt at start.
- Look at the Monitoring page weekly and work through the review queue.

## If something goes wrong

| What you see | Likely reason |
|---|---|
| "Your sign-in was not forwarded" | User authorization is off, or the `sql` scope is missing. People may need to reload and consent again |
| "Set GENIE_MODEL to use the databricks provider" | The serving endpoint resource is missing or has another key |
| "table ... does not exist or the app cannot see it" | The service principal lacks a grant from step 4 |
| "The model server returned an error (400)" | The endpoint does not support JSON schema output. Try another model |
| "The model server is busy" | The endpoint's rate limit. Raise it, or lower `GENIE_MAX_LLM_CALLS` |
| A query fails only for some people | They lack a grant. The app uses their rights, not its own |

## Sources

[App runtime and app.yaml](https://docs.databricks.com/aws/en/dev-tools/databricks-apps/app-runtime),
[environment variables](https://docs.databricks.com/aws/en/dev-tools/databricks-apps/environment-variables),
[user authorization](https://docs.databricks.com/aws/en/dev-tools/databricks-apps/auth),
[Lakebase with a custom app](https://docs.databricks.com/aws/en/oltp/projects/tutorial-databricks-apps-autoscaling),
[Lakebase authentication](https://docs.databricks.com/aws/en/oltp/projects/authentication).
