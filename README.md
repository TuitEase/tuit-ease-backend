# TuitEase Backend

The backend is a Django and Django REST Framework API for host accounts, classes, bookings, payments, reminders, and dashboard data. It also includes Celery tasks for scheduled reminders and host summaries.

## Requirements

- Python
- Dependencies listed in `requirements.txt`
- Redis for background task processing

## Install and run locally

From the repository root, create and activate a virtual environment, then install the backend dependencies:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r backend\requirements.txt
```

Create the local environment file and edit it as needed:

```powershell
Copy-Item backend\.env.example backend\.env
```

Then start Django from the backend directory:

```powershell
Set-Location backend
python manage.py migrate
python manage.py runserver
```

The API is available at `http://127.0.0.1:8000/`. In local development, the frontend's Vite server proxies `/api` requests to this address.

## Configuration

`backend/.env.example` documents the available settings. Common local and deployment settings include:

- `DJANGO_SECRET_KEY`, `DJANGO_DEBUG`, `DJANGO_ALLOWED_HOSTS`: Django security and host configuration.
- `POSTGRES_DB`: Leave empty to use the local SQLite database; configure it to use PostgreSQL.
- `REDIS_URL`: Redis broker and result backend for Celery.
- `FRONTEND_URL`, `PAYSTACK_CALLBACK_URL`: Frontend and payment return URLs.
- `PAYSTACK_SECRET_KEY`, `PLATFORM_FEE_PERCENT`: Payment provider and platform fee configuration.
- `GOOGLE_CLIENT_ID`: Google OAuth web client ID; it must match the frontend configuration.
- `WHATSAPP_*`, `SMS_*`: Messaging provider settings. The console providers are intended for local development.
- `EMAIL_*`, `DEFAULT_FROM_EMAIL`: Password-reset email configuration.

Keep credentials in the untracked `.env` file or your deployment's secret manager. Never commit production secrets.

## Tests and background tasks

Run the backend test suite from this directory:

```powershell
python -m pytest
```

Run the Celery worker and scheduler in separate terminals with the virtual environment activated and the working directory set to `backend/`:

```powershell
celery -A config worker -l info
celery -A config beat -l info
```

Both processes use the configured Redis service. Django's default local email backend prints password-reset messages in the server terminal.

## Application structure

- `hosts/`: host registration, authentication, and profile endpoints
- `classes/`: class and session management, public class details
- `bookings/`: bookings, attendance, and host dashboard data
- `payments/`: payment initialization, verification, reconciliation, and reports
- `reminders/`: messaging, scheduled reminders, and host summaries
- `admin/`: application administration endpoints
- `config/`: Django settings, URLs, and Celery configuration
- `tests/`: API and workflow tests

See the repository [README](../README.md) for API route summaries and product behavior, and the [frontend README](../frontend/README.md) for frontend setup.
