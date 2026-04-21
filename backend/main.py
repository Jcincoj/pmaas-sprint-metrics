"""
PMaaS - Sprint Metrics — FastAPI backend
Receives Jira credentials, calls Jira Cloud, returns dashboard-ready metrics.
"""
from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
import requests

from jira_service import build_dashboard_data, AuthenticationError

app = FastAPI(title="PMaaS - Sprint Metrics API", version="1.0.0")

# Path to the frontend directory (sibling of backend/)
FRONTEND_DIR = Path(__file__).parent.parent / "frontend"

# CORS — allow the frontend to call us from any origin (OK for a demo)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


class JiraCredentials(BaseModel):
    base_url: str = Field(..., description="e.g. https://yourcompany.atlassian.net")
    email: str = Field(..., description="Jira account email")
    api_token: str = Field(..., description="Jira API token")
    project_key: str = Field(..., description="e.g. SWO")


@app.get("/health")
def health():
    return {"status": "healthy"}


# Serve the frontend index.html at /
@app.get("/")
def serve_frontend():
    index_path = FRONTEND_DIR / "index.html"
    if index_path.exists():
        return FileResponse(index_path)
    return {"status": "ok", "service": "PMaaS - Sprint Metrics API"}


@app.post("/api/dashboard")
def get_dashboard(creds: JiraCredentials):
    """Fetch metrics from Jira and return dashboard-ready data."""
    try:
        data = build_dashboard_data(
            base_url=creds.base_url,
            email=creds.email,
            api_token=creds.api_token,
            project_key=creds.project_key,
        )
        return {"success": True, "data": data}
    except AuthenticationError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except requests.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        if status == 401:
            raise HTTPException(status_code=401, detail="Invalid Jira credentials. Check email and API token.")
        if status == 404:
            raise HTTPException(status_code=404, detail=f"Project '{creds.project_key}' not found or no permission.")
        raise HTTPException(status_code=status, detail=f"Jira API error: {str(e)}")
    except requests.ConnectionError:
        raise HTTPException(status_code=502, detail="Could not connect to Jira. Verify the URL.")
    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        print("=" * 60)
        print("UNEXPECTED ERROR in /api/dashboard")
        print(tb)
        print("=" * 60)
        raise HTTPException(status_code=500, detail=f"Unexpected error: {type(e).__name__}: {str(e)}")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
