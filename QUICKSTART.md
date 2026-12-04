# Quick start

## 1. Configure and run it

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
export SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"

python seed.py                     # creates queueflow.db with demo data
uvicorn app.main:app --reload      # http://127.0.0.1:8000
```

Set `SECRET_KEY` to a random value of at least 32 characters before starting the
app. Keep it private and reuse the same value across restarts. On Windows,
set it with `$env:SECRET_KEY = (python -c "import secrets; print(secrets.token_urlsafe(48))")`
in PowerShell.

## 2. Sign in

| Role | Email | Password |
|---|---|---|
| Customer | `amina@example.com` | `password123` |
| Organization (First Trust Bank) | `sonic.karachi@example.com` | `password123` |
| Administrator | `admin@queueflow.app` | `admin1234` |

Other customers: `ibrahim@example.com`, `grace@example.com`, `nura@example.com` (same password).

## 3. See the five-minute alert work

1. Open two browser windows. Sign in as the organization in one
   (`sonic.karachi@example.com`) and as `ibrahim@example.com` in the other.
2. As the customer, take a number at **First Trust Bank**. Watch the live
   position and countdown.
3. As the organization, press **Serve & call next →** a couple of times.
   The customer's page updates instantly; when their estimated wait drops to
   five minutes they get an alert (toast + in-app inbox), and the server log
   prints a simulated SMS.

## 4. Run the tests

```bash
python -m unittest test_app -v
```

## Requirements

Python 3.10 or newer. Everything else comes from `requirements.txt`
(FastAPI, SQLAlchemy, Jinja2, itsdangerous, python-multipart).

Full documentation, architecture notes and design decisions: **README.md**
