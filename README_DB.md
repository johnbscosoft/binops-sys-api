# Connect to the remote WasteOps database

## 1. Sign in to the server

Skip this step if you already have a terminal open on the remote server. Otherwise, replace the SSH username and hostname with your own.

```bash
ssh username@server.example.com
```

## 2. Open PostgreSQL in the container

Run this on the remote server. Replace `admin` if your server uses a different PostgreSQL role.

```bash
docker exec -it binops-sys-db psql -U admin -d postgres
```

## 3. List databases and select WasteOps

Run these commands inside `psql`. They list databases, switch to `wasteops_db`, confirm the connection, and list the tables in the current search path.

```text
\l
\c wasteops_db
\conninfo
\dt
```

## 4. Run a query

This query lists the WasteOps user accounts and their status.

```sql
SELECT username, email, is_active, deleted_at
FROM public.users
ORDER BY username;
```

End each SQL statement with a semicolon. Commands that start with a backslash run when you press Enter. To inspect a table's columns, use `\d public.users`.

## 5. Exit

Run `\q` to leave `psql`. Then run `exit` to close the SSH session.
