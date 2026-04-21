# PMaaS - Sprint Metrics

AI-powered Jira Sprint Analytics Dashboard. Users connect their own Jira project and see sprint metrics, velocity trends, cycle times, bottlenecks, and team performance — all populated dynamically.

## Stack

- **Backend:** FastAPI (Python) — connects to Jira Cloud REST API
- **Frontend:** Static HTML + Chart.js
- **Deploy:** Single service on Render.com (free tier)

## Local development

```bash
# Backend
cd backend
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
python main.py  # Runs on :8000

# Frontend (separate terminal)
cd frontend
npx serve -p 3000
```

Open http://localhost:3000

## Production deploy

Single-service on Render — backend serves both API and static frontend. See `render.yaml`.
