# Importing legacy users and posts

`flask import-legacy` loads users and posts from a CSV file exported from the old system. It adds rows and never changes or deletes one that is already there.

```
flask import-legacy PATH [--dry-run] [--verbose]
```

`docs/legacy-import.sample.csv` is a small file that imports cleanly into an empty database. Copy it as a starting point.

## Columns

One header row, then one row per user or post. Every column must be in the header; a row leaves the cells it does not use empty.

| Column | Used by | Meaning |
| --- | --- | --- |
| `kind` | both | `user` or `post`, in any case. |
| `username` | user | Up to 64 characters. |
| `email` | user | Up to 120 characters, and it must look like an address. |
| `about_me` | user | Optional, up to 140 characters. |
| `author_username` | post | The user who wrote it. |
| `body` | post | The text, up to 140 characters. |
| `timestamp` | post | ISO-8601, for example `2023-04-02T08:15:00Z` or `2023-04-11T21:30:00+02:00`. A time with an offset or `Z` is converted to UTC. A time with neither is taken as UTC. |

Header names are matched by name, not position, ignoring case and surrounding spaces. Extra columns are ignored. The file is read as UTF-8, a leading byte order mark is accepted, every cell is trimmed, and blank lines are skipped. Quote a cell that holds a comma, a quote or a line break.

## Rules

Each row ends as one of three things:

- **created**: it will be written.
- **skipped**: it is already there, so it is left alone.
- **rejected**: it breaks a rule. The row is listed with its reason and the rest of the file carries on.

Users are decided before posts, so a post may come before its author's row.

A user row is:

- rejected when the username or email is blank, too long, or the email is not valid, or when `about_me` is too long;
- skipped when a user with the same username and the same email already exists, in the database or on an earlier line;
- rejected when the username is taken by a different email, or the email by a different username.

Usernames and emails are compared ignoring case and surrounding spaces, so `Alice@Example.com` is the same address as `alice@example.com`.

A post row is:

- rejected when the author is blank, is not a known user, or was itself rejected, or when the body is blank or too long, or the timestamp is missing or not ISO-8601;
- skipped when the same author already has a post with the same body at the same instant, in the database or on an earlier line;
- otherwise created.

The author may be a user from the same file or one already in the database.

A row whose `kind` is blank or is neither `user` nor `post` is rejected and listed, but it is not counted under `users` or `posts`, so those counts can add up to fewer than the rows in the file.

Imported users are never admins, and their posts are not hidden. A real run writes everything in one transaction, so a database error leaves the database as it was.

Line numbers in the report are physical lines of the file, where line 1 is the header.

## Procedure

Run it twice: first as a dry run, then for real. Both classify the file the same way, so the counts match.

```
flask import-legacy legacy.csv --dry-run
flask import-legacy legacy.csv
```

A dry run only reads. It prints:

```
legacy import — DRY RUN, nothing written
users: 2 created, 1 skipped, 1 rejected
posts: 1 created, 0 skipped, 2 rejected
line 5  user  rejected  username already used by another email
line 9  post  rejected  unknown author 'zed'
```

Read the rejected lines. Fix the file and dry-run it again until what is left is what you expect, then run it without `--dry-run`. The real run prints `legacy import — APPLIED` in place of the first line and the same counts after it.

Skipped and rejected rows are always listed, each with its line and reason. `--verbose` lists the created rows as well.

Running the same file again is safe: every row that was created the first time is now skipped.

| Exit code | Meaning |
| --- | --- |
| 0 | The run completed. Rejected rows are allowed, so check the counts. |
| 1 | A database error stopped the run. It was rolled back and nothing was written. |
| 2 | The file could not be read, or the header lacks a column. Nothing was written. |

## The first admin

The first user to register in an empty database becomes the admin, because `claim_first_admin` only promotes a user when no other user exists. Importing into an empty database creates users without making any of them admin, and once users exist nobody registering later will be promoted.

So before you import into an empty database, register or seed the admin you want, or promote an imported user afterwards with `make_admin`. `make_admin` is the admin-only "Make admin" action on a user's page, so an admin has to exist before it can be used.

## Signing in

Imported users have an unusable password: the file carries no passwords and none is set. They can sign in only after a password reset. Reset email is never delivered without SMTP, so configure `MAIL_SERVER` before telling imported users to sign in, or they will wait for a message that never arrives.
