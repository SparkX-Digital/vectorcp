# Private database administration

The **Databases** workspace serves owners, delegated resellers and customers.
An isolated website still has one generated MariaDB database and its protected
application user. MariaDB listens on the customer's Unix socket, without TCP.
These tools do not provide a server-wide SQL console or a separate admin login.

- Inspect up to 200 tables and estimated table/index storage. Estimates come from
  MariaDB's information schema and need not equal exact filesystem use or row counts.
- Browse 25 rows at a time, up to 64 columns, 512 bytes per displayed cell and an
  offset of 10,000. NULL remains distinguishable. Display is read-only, escapes
  HTML, and replaces invalid UTF-8. Concurrent application writes can change row order.
- **0.4.9 draft candidate:** choose **Structure** beside a table to inspect column
  types, nullability, native defaults, extra attributes and collations; ordered
  index parts, uniqueness and prefixes; and foreign-key parts with update/delete
  rules inside this database. Views expose column metadata, without their SQL
  definition. This reader uses the selected website's application credentials,
  accepts no SQL and changes no schema or records. It can start the existing
  private database service, like the other database tools.
  The view refuses more than 200 columns, 256 index parts or 128 foreign-key
  parts, so a composite key is never silently cut off. Types and defaults show
  their first 512 characters with an explicit truncation label. Defaults retain
  MariaDB's representation: quoted literals, expressions and unreported defaults
  are not evaluated or rewritten. Independent metadata queries are not a schema
  snapshot; application changes between reads may affect results. Other-schema
  references, comments, view bodies, triggers and check expressions are omitted.
  The dialog discards late responses after it closes or the workspace changes.
  **Real MariaDB acceptance passed on the marked AlmaLinux 9.9 guest on
  7 December 2026; the candidate is not a deployed release.**
- Create up to eight additional local users per website with generated logins,
  a descriptive label and individually selected database permissions. There are
  no global, FILE, SUPER, user-management or grant-option privileges. Existing
  database connections are disconnected after edits, rotation or removal.
- Passwords are shown once on creation/rotation and never stored in the control
  database or audit messages. The existing application credential remains in its
  private root-managed file; additional-user controls cannot alter that identity.
- Export a SQL file up to 1 MB, with a verified download hash. Full backups support
  database dumps up to 64 MB. Export rejects larger output rather than truncating it.
- Import a nonempty SQL file up to 1 MB after typing the destination database name.
  PHP is paused and the previous database is dumped first. SQL runs as that site's
  application identity, with client shell commands and LOCAL file loading disabled.
  A failed import restores the previous dump. The protected application password
  is reasserted and its outstanding connections are closed before PHP resumes.
  Queries have process/time/output bounds; this is not an arbitrary root SQL endpoint.

Database GRANT names escape wildcard characters. SQL import verifies the protected
application user has the expected grants and narrows a legacy unescaped schema
grant before executing customer SQL. Unexpected global/foreign grants require
administrator review. The existing password and application identity are retained.

SQL must target the selected schema. Dumps with server configuration, CREATE USER,
foreign definers or cross-database names may fail. This does not translate arbitrary
application configuration or make vendor-specific dumps portable. Server crashes,
failed rollback, full customer disks and all possible SQL workloads still need a
broader recovery audit. Keep an independent full backup before importing.

Every operation authenticates in the privileged agent and checks account hierarchy,
site ownership, the database plan feature and isolation allocation. Writes require
CSRF. Busy customer jobs block conflicting work. Import is a durable serialized job;
its result appears in Background jobs, including failure after a restart.

Tests: `tests/test_databases.py` covers boundary/failure contracts;
`tests/test_database_structure.py` and `tests/test_database_structure.js` cover
the candidate metadata scope, limits, escaping and dialog lifecycle;
`tests/acceptance_data_linux.py` exercises actual MariaDB grants, SQL import,
rollback, export and table browsing in a marked disposable AlmaLinux guest.
Its structure group passed on 7 December 2026, covering defaults, composite
index/foreign-key parts, views and unchanged existing records.

Implementation references: [MariaDB GRANT](https://mariadb.com/docs/server/reference/sql-statements/account-management-sql-statements/grant) and [MariaDB client binary mode](https://mariadb.com/docs/server/clients-and-utilities/mariadb-client/mariadb-command-line-client).
