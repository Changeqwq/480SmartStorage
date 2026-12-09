# Database configuration and migration

## Local development

SQLite remains the default for a quick local run. Its file is
`instance/smartstorage.sqlite`, which is ignored by Git. The database schema is
created automatically when the app starts.

## Hosted MariaDB

Install the project's Python dependencies, including MariaDB Connector/Python,
then set `DATABASE_URL` in the host's environment or secret settings:

```text
DATABASE_URL=mariadb://APP_USER:APP_PASSWORD@DB_HOST:3306/APP_DATABASE
```

The app creates the MariaDB tables on startup and seeds the six demonstration
items when the inventory table is empty. Keep this URL private; never put the real
password in Git or a shared `.env.example`. The database user should have access
only to this application's database.

SQLite stays in use whenever `DATABASE_URL` is blank. MariaDB is selected for
`mariadb://` URLs; `mysql://` URLs are also accepted by the connector for compatible
managed services. Both modes use the same application routes and templates.

The MariaDB adapter uses InnoDB transactions and row locks for cart checkout,
locker scans, manual handoffs, and cancellations. It keeps SQL parameters bound
through MariaDB Connector/Python. Hosted MariaDB must accept TLS connections when
the provider requires TLS; include its TLS options in the provider-issued URL or
connection settings. Verify the provider's certificate instructions before use.

## Moving the current SQLite data

Setting `DATABASE_URL` does not copy the existing SQLite users, passwords, roles,
orders, or inventory. It creates or opens the MariaDB schema instead. Treat this
as a fresh database unless the project team separately exports and imports its
data. Do not upload the local SQLite file or seed real student data into a public
demonstration deployment.

## Schema and reliability

The database tables are:

- `users`, `sessions`, `consumed_assertions`, and `login_attempts` for accounts
  and authentication state
- `items` for stock and catalog data
- `orders` for each cart submission
- `loans` for each item and quantity in an order
- `transactions` for item-level checkout, handoff, pickup, and return history

For a pilot, plan regular backups and confirm that a backup can be restored. A
free development database tier is not a substitute for a tested recovery plan.
