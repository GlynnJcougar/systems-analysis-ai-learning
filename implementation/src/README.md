# Beer tasting application

This Django application implements event management, ratings, leaderboards,
guest participation, and administrative operations using PostgreSQL and
Supabase Auth. The approved requirements and architecture remain the source
of truth. See the limitations below before using it.

## Local setup on Windows

Install Python 3.15 and PostgreSQL 15 or newer. From the repository root:

```powershell
Set-Location implementation
py -3.15 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e '.[dev]'
.\.venv\Scripts\python.exe -m playwright install chromium webkit
```

Calling the virtual environment's Python directly avoids needing to enable
PowerShell script execution. Python 3.12 through 3.14 are also supported
by the dependency configuration; the current full suite has not been
retested on those versions.

Create a PostgreSQL database and user separately. Configure the following
environment variables in the same PowerShell session, using your own values:

```powershell
$env:DJANGO_SECRET_KEY = '<private persistent secret key>'
$env:DATABASE_URL = 'postgresql://<user>:<password>@localhost:5432/<database>'
$env:SUPABASE_URL = 'https://<project>.supabase.co'
$env:SUPABASE_PUBLISHABLE_KEY = '<supabase publishable key>'
$env:DJANGO_DEBUG = 'true'
```

Never commit credentials. URL-encode special characters in database
credentials. Keep the Django secret key private and stable between restarts.
Environment variables set this way apply only to the current shell. Enable
TLS for remote database connections as required by the database provider.

Configure Supabase Auth for anonymous sign-in, email/password, Google and
Apple, as needed, and permit the application URLs as redirect URLs. Enable
manual identity linking for guest conversion. Email verification and password
recovery require working email delivery; guest password conversion requires
email verification. Use only a publishable key, never a service-role key, in
the application configuration. Supabase service settings, OAuth providers,
and callback URLs must be configured and tested in your own environment.

For browser-based first-run administrator setup, set a private, cryptographically
random setup token of at least 32 ASCII characters on the server. For example,
this generates one for the current PowerShell session without printing it:

```powershell
$env:DJANGO_INITIAL_ADMIN_TOKEN = .\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(32))"
```

Keep the token secret and available to the system operator. It is not sent to
other visitors. If the server is restarted before setup, retain or replace
the token securely. The operator can read it from the server's environment
privately; do not share it. Remove the variable after setup is complete.

## Initialize and run

```powershell
.\.venv\Scripts\python.exe src\manage.py migrate
.\.venv\Scripts\python.exe src\manage.py check
.\.venv\Scripts\python.exe src\manage.py runserver
```

Migrations create Django and application tables in the existing database;
they do not create the PostgreSQL database itself. On the first run, create
or sign in to a profile and use the initial administrator prompt to enter
the setup token and default time zone. The prompt disappears after setup.
Alternatively, create a profile and run:

```powershell
.\.venv\Scripts\python.exe src\manage.py setup_administrator
```

The command prompts for the existing profile name and an IANA time zone.
Use the same configured environment when running each command.

The development server and HTTP localhost exception are for local testing
only. For deployment use a production server and HTTPS, set `DJANGO_DEBUG`
to `false`, configure `DJANGO_ALLOWED_HOSTS`, and keep `DJANGO_MEDIA_ROOT`
on persistent storage. Only set `DJANGO_TRUST_PROXY_SSL=true` when a trusted
proxy strips incoming forwarding headers and sets `X-Forwarded-Proto` itself.
The default picture directory is `media` relative to the working directory.

## Build and test

```powershell
.\.venv\Scripts\python.exe -m build --wheel
.\.venv\Scripts\python.exe src\manage.py test tests
.\.venv\Scripts\python.exe src\manage.py makemigrations --check --dry-run
```

The wheel is written to `implementation\dist`. Tests create and remove a
separate PostgreSQL test database; use a development account with permission
to create databases. Do not run these tests against production. The browser
tests require Playwright's Chromium and WebKit installations and mock
Supabase sign-in; they do not verify a real provider or OAuth configuration.

## Known limitations

- Offline cookies and automatic retry cover ratings, whole-beer declines,
  profile edits, and event, beer, and criterion entry forms. They cannot
  preserve picture files, sign-in credentials, or every action. An internet
  connection is required; verify entries after reconnecting. Pending cookies
  can contain profile and event details, so use a trusted device.
- Real Supabase, Google, Apple, email delivery, and guest conversion/merge
  flows have not been verified against a configured provider.
- Browser tests approximate 200% scaling on desktop and emulated Android and
  iOS layouts. They are not verification on physical devices or every browser.
- Files and database transactions are separate: a failed transaction after
  an upload can leave an orphaned file. Persistent storage and backups are
  operational responsibilities.
