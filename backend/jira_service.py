"""
Jira service — connects to Jira Cloud and computes sprint metrics
for the PMaaS Sprint Metrics dashboard.
"""
from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from datetime import datetime
from typing import Any

import requests


# ── Status normalization (supports English + Spanish locales) ──
STATUS_MAP = {
    "to do": "To Do",
    "por hacer": "To Do",
    "tareas por hacer": "To Do",
    "backlog": "To Do",
    "open": "To Do",
    "in progress": "In Progress",
    "en curso": "In Progress",
    "in review": "QA",
    "qa": "QA",
    "testing": "QA",
    "done": "Done",
    "listo": "Done",
    "closed": "Done",
    "resolved": "Done",
}

TYPE_MAP = {
    "epic": "Epic",
    "story": "Story",
    "historia": "Story",
    "task": "Task",
    "tarea": "Task",
    "subtask": "Task",
    "subtarea": "Task",
    "bug": "Bug",
    "error": "Bug",
}


def normalize_status(raw: str) -> str:
    return STATUS_MAP.get((raw or "").lower(), raw or "Unknown")


def normalize_type(raw: str) -> str:
    return TYPE_MAP.get((raw or "").lower(), raw or "Task")


class AuthenticationError(Exception):
    """Raised when Jira auth fails (HTML login page returned)."""
    pass


class JiraClient:
    def __init__(self, base_url: str, email: str, api_token: str):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.auth = (email, api_token)
        self.session.headers.update({
            "Accept": "application/json",
            "Content-Type": "application/json",
        })

    def _check_html_response(self, r, path: str, method: str):
        """Raise a clear error if Jira returned HTML (login page) instead of JSON."""
        ctype = r.headers.get("Content-Type", "")
        body_start = r.text[:100].lstrip().lower() if r.text else ""
        if "text/html" in ctype or body_start.startswith("<!doctype") or body_start.startswith("<html"):
            raise AuthenticationError(
                "Jira returned an HTML page instead of JSON — authentication failed.\n"
                "Check:\n"
                "  1. Jira URL is exactly 'https://YOURCOMPANY.atlassian.net' (no extra path)\n"
                "  2. You used an API TOKEN (from id.atlassian.com), not your password\n"
                "  3. The token is copied correctly (no extra spaces)\n"
                "  4. Your email matches the Atlassian account that generated the token"
            )

    def get(self, path: str, params: dict | None = None) -> dict:
        r = self.session.get(f"{self.base_url}{path}", params=params, timeout=30)
        self._check_html_response(r, path, "GET")
        if r.status_code >= 400:
            snippet = r.text[:200] if r.text else "<empty>"
            print(f"[JIRA {r.status_code}] GET {path} → {snippet}")
            r.raise_for_status()
        if not r.text.strip():
            return {}
        try:
            return r.json()
        except ValueError:
            print(f"[JIRA non-JSON] GET {path} → {r.text[:200]}")
            return {}

    def post(self, path: str, json_data: dict) -> dict:
        r = self.session.post(f"{self.base_url}{path}", json=json_data, timeout=30)
        self._check_html_response(r, path, "POST")
        if r.status_code >= 400:
            snippet = r.text[:200] if r.text else "<empty>"
            print(f"[JIRA {r.status_code}] POST {path} → {snippet}")
            r.raise_for_status()
        return r.json() if r.text.strip() else {}

    def test(self) -> dict:
        return self.get("/rest/api/3/myself")

    def search_issues(self, jql: str, fields: list[str], max_results: int = 200) -> list[dict]:
        """Fetch all issues matching JQL using the new /search/jql POST endpoint.
        Falls back to the legacy GET /search if needed."""
        all_issues = []
        next_token = None
        page = 100

        # Try new endpoint first (POST /rest/api/3/search/jql)
        while len(all_issues) < max_results:
            body = {
                "jql": jql,
                "fields": fields,
                "maxResults": min(page, max_results - len(all_issues)),
                "expand": "changelog",  # String, not array — new API requirement
            }
            if next_token:
                body["nextPageToken"] = next_token
            try:
                r = self.post("/rest/api/3/search/jql", json_data=body)
            except requests.HTTPError as e:
                # Legacy fallback for 404/405/410 or 400 with payload issues
                if e.response is not None and e.response.status_code in (400, 404, 405, 410):
                    print(f"[FALLBACK] Using legacy /search endpoint")
                    return self._legacy_search(jql, fields, max_results)
                raise

            issues = r.get("issues", [])
            all_issues.extend(issues)
            next_token = r.get("nextPageToken")
            if not next_token or not issues:
                break

        return all_issues[:max_results]

    def _legacy_search(self, jql: str, fields: list[str], max_results: int) -> list[dict]:
        """Legacy GET /rest/api/3/search endpoint."""
        all_issues = []
        start_at = 0
        page = 100
        while len(all_issues) < max_results:
            r = self.get("/rest/api/3/search", params={
                "jql": jql,
                "fields": ",".join(fields),
                "startAt": start_at,
                "maxResults": min(page, max_results - len(all_issues)),
                "expand": "changelog",
            })
            issues = r.get("issues", [])
            all_issues.extend(issues)
            if len(issues) < page:
                break
            start_at += page
        return all_issues[:max_results]

    def get_board_id(self, project_key: str) -> int | None:
        """Get the first Scrum board for the project."""
        r = self.get("/rest/agile/1.0/board", params={"projectKeyOrId": project_key, "type": "scrum"})
        boards = r.get("values", [])
        return boards[0]["id"] if boards else None

    def get_sprints(self, board_id: int) -> list[dict]:
        """All sprints (active + closed) for a board."""
        all_sprints = []
        start_at = 0
        while True:
            r = self.get(f"/rest/agile/1.0/board/{board_id}/sprint", params={
                "startAt": start_at,
                "maxResults": 50,
            })
            values = r.get("values", [])
            all_sprints.extend(values)
            if r.get("isLast", True) or not values:
                break
            start_at += 50
        return all_sprints


# ── Story Points custom field discovery ──
STORY_POINTS_FIELDS = [
    "customfield_10016",  # Jira Cloud default
    "customfield_10026",
    "customfield_10002",
]


def extract_story_points(fields: dict) -> float:
    for f in STORY_POINTS_FIELDS:
        v = fields.get(f)
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
    return 0.0


def parse_date(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        # Jira returns ISO8601 with timezone
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def compute_cycle_lead_time(issue: dict) -> tuple[float, float]:
    """Returns (cycle_time_days, lead_time_days). Uses changelog if available."""
    fields = issue.get("fields", {})
    created = parse_date(fields.get("created"))
    resolved = parse_date(fields.get("resolutiondate"))

    # Lead time = created → resolved
    lead_time = (resolved - created).days if (created and resolved) else 0

    # Cycle time = first "In Progress" transition → resolved
    cycle_time = 0
    changelog = issue.get("changelog", {}).get("histories", [])
    started = None
    for h in changelog:
        for item in h.get("items", []):
            if item.get("field") == "status":
                to_status = normalize_status(item.get("toString", ""))
                if to_status == "In Progress" and not started:
                    started = parse_date(h.get("created"))
                    break
    if started and resolved:
        cycle_time = max(0, (resolved - started).days)
    elif lead_time:
        cycle_time = lead_time

    return float(cycle_time), float(lead_time)


# ═══════════════════════════════════════════════════════════════
# Main dashboard data builder
# ═══════════════════════════════════════════════════════════════

def build_dashboard_data(
    base_url: str,
    email: str,
    api_token: str,
    project_key: str,
) -> dict[str, Any]:
    """Pulls everything needed to populate the dashboard."""
    client = JiraClient(base_url, email, api_token)

    # Test connection
    me = client.test()

    # Get board + sprints
    board_id = client.get_board_id(project_key)
    sprints = []
    if board_id:
        try:
            sprints = client.get_sprints(board_id)
        except Exception:
            sprints = []

    # Sort sprints by start date or id
    sprints.sort(key=lambda s: s.get("startDate") or "")

    # Fetch all issues in project
    fields = [
        "summary", "status", "issuetype", "priority", "created",
        "resolutiondate", "components", "labels", "assignee",
        "customfield_10016", "customfield_10026", "customfield_10002",
        "customfield_10020",  # Sprint field (common)
    ]
    issues = client.search_issues(
        f"project = {project_key}",
        fields=fields,
        max_results=500,
    )

    # Per-sprint issue fetch (more reliable than customfield)
    sprint_issues_map: dict[int, list[dict]] = {}
    for sp in sprints:
        try:
            r = client.get(f"/rest/agile/1.0/sprint/{sp['id']}/issue", params={
                "fields": ",".join(fields),
                "maxResults": 200,
                "expand": "changelog",
            })
            sprint_issues_map[sp["id"]] = r.get("issues", [])
        except Exception:
            sprint_issues_map[sp["id"]] = []

    # ── Compute KPIs ──
    total_issues = len(issues)
    completed_issues = sum(1 for i in issues if normalize_status(i["fields"].get("status", {}).get("name", "")) == "Done")
    total_points = sum(extract_story_points(i["fields"]) for i in issues)
    bugs = sum(1 for i in issues if normalize_type(i["fields"].get("issuetype", {}).get("name", "")) == "Bug")
    blockers = sum(1 for i in issues if (i["fields"].get("priority", {}) or {}).get("name", "").lower() in ("highest", "blocker"))

    # Cycle / lead times
    done_issues = [i for i in issues if normalize_status(i["fields"].get("status", {}).get("name", "")) == "Done"]
    cycle_times = []
    lead_times = []
    cycle_details = []
    for i in done_issues:
        ct, lt = compute_cycle_lead_time(i)
        if ct > 0:
            cycle_times.append(ct)
        if lt > 0:
            lead_times.append(lt)
        # Build cycle-time detail row
        components = i["fields"].get("components", []) or []
        comp_name = components[0]["name"] if components else (i["fields"].get("labels") or ["—"])[0] if i["fields"].get("labels") else "—"
        cycle_details.append({
            "key": i["key"],
            "summary": i["fields"].get("summary", ""),
            "component": comp_name,
            "points": extract_story_points(i["fields"]),
            "cycle_time": ct,
            "lead_time": lt,
        })
    cycle_details.sort(key=lambda x: -x["cycle_time"])
    cycle_details = cycle_details[:15]

    avg_cycle = round(statistics.mean(cycle_times), 1) if cycle_times else 0
    avg_lead = round(statistics.mean(lead_times), 1) if lead_times else 0

    # ── Per-sprint metrics ──
    sprint_reports = []
    velocities = []
    for sp in sprints:
        sp_issues = sprint_issues_map.get(sp["id"], [])
        planned = sum(extract_story_points(i["fields"]) for i in sp_issues)
        completed = sum(
            extract_story_points(i["fields"])
            for i in sp_issues
            if normalize_status(i["fields"].get("status", {}).get("name", "")) == "Done"
        )
        bugs_sp = sum(1 for i in sp_issues if normalize_type(i["fields"].get("issuetype", {}).get("name", "")) == "Bug")
        blockers_sp = sum(1 for i in sp_issues if (i["fields"].get("priority", {}) or {}).get("name", "").lower() in ("highest", "blocker"))
        spillover = planned - completed
        completion_pct = round((completed / planned * 100), 0) if planned else 0
        velocity = completed
        velocities.append(velocity)

        sprint_reports.append({
            "name": sp.get("name", f"Sprint {sp['id']}"),
            "state": sp.get("state", "closed"),
            "planned": planned,
            "completed": completed,
            "velocity": velocity,
            "completion_pct": completion_pct,
            "bugs": bugs_sp,
            "blockers": blockers_sp,
            "rework": 0,  # Would need changelog analysis per issue
            "spillover": max(0, spillover),
        })

    avg_velocity = round(statistics.mean(velocities), 1) if velocities else 0

    # ── Burndown (simplified: current remaining per sprint) ──
    burndown_data = []
    for sp, report in zip(sprints, sprint_reports):
        burndown_data.append({
            "sprint": report["name"],
            "planned": report["planned"],
            "completed": report["completed"],
            "remaining": max(0, report["planned"] - report["completed"]),
        })

    # ── Cycle time by component ──
    cycle_by_component: dict[str, list[float]] = defaultdict(list)
    for d in cycle_details:
        cycle_by_component[d["component"]].append(d["cycle_time"])
    cycle_by_component_avg = {
        k: round(statistics.mean(v), 1) for k, v in cycle_by_component.items() if v
    }

    # ── Status distribution ──
    status_counts: Counter = Counter()
    for i in issues:
        status_counts[normalize_status(i["fields"].get("status", {}).get("name", ""))] += 1

    # ── Component distribution ──
    component_counts: Counter = Counter()
    for i in issues:
        comps = i["fields"].get("components", []) or []
        if comps:
            for c in comps:
                component_counts[c["name"]] += 1
        else:
            labels = i["fields"].get("labels", []) or []
            if labels:
                component_counts[labels[0]] += 1
            else:
                component_counts["Unspecified"] += 1

    # ── Team performance (points done per assignee) ──
    team_points: Counter = Counter()
    for i in done_issues:
        assignee = i["fields"].get("assignee")
        name = assignee["displayName"] if assignee else "Unassigned"
        team_points[name] += extract_story_points(i["fields"])

    # ── Insights ──
    insights = []
    if len(velocities) >= 2:
        change = ((velocities[-1] - velocities[0]) / velocities[0] * 100) if velocities[0] else 0
        if abs(change) > 5:
            trend = "increased" if change > 0 else "declined"
            insights.append(f"📈 Team velocity {trend} by {abs(change):.1f}% across sprints")
    if bugs and total_issues:
        defect_rate = round(bugs / total_issues * 100, 1)
        insights.append(f"🐛 Overall defect rate: {defect_rate}% ({bugs} bugs)")
    remaining_backlog = sum(extract_story_points(i["fields"]) for i in issues if normalize_status(i["fields"].get("status", {}).get("name", "")) != "Done")
    if remaining_backlog > 0 and avg_velocity > 0:
        sprints_left = round(remaining_backlog / avg_velocity, 1)
        insights.append(f"📊 Remaining backlog ({remaining_backlog:.0f} pts) needs ~{sprints_left} more sprints at current velocity")

    # ── Bottlenecks ──
    bottlenecks = []
    stagnant_count = 0  # Would need history analysis
    scope_creep_sprints = sum(1 for r in sprint_reports if r["spillover"] > 0)
    if scope_creep_sprints:
        bottlenecks.append({
            "type": "warning",
            "icon": "📈",
            "title": "Scope Creep / Spillover",
            "detail": f"{scope_creep_sprints} sprint(s) had unfinished work spilling over",
        })
    if blockers:
        bottlenecks.append({
            "type": "warning",
            "icon": "🚫",
            "title": "Blockers Impact",
            "detail": f"{blockers} blocker/highest-priority issues in project",
        })
    if bugs and total_issues:
        defect_rate = round(bugs / total_issues * 100, 1)
        bottlenecks.append({
            "type": "danger" if defect_rate > 10 else "warning",
            "icon": "🐛",
            "title": "Defect Rate",
            "detail": f"{bugs} bugs found ({defect_rate}% defect rate)",
        })

    return {
        "connection": {
            "user": me.get("displayName", ""),
            "email": me.get("emailAddress", ""),
            "project_key": project_key,
            "project_url": f"{base_url.rstrip('/')}/jira/software/projects/{project_key}/board",
        },
        "kpis": {
            "total_issues": total_issues,
            "completed_issues": completed_issues,
            "total_points": round(total_points),
            "avg_velocity": avg_velocity,
            "avg_cycle_time": avg_cycle,
            "avg_lead_time": avg_lead,
            "bugs": bugs,
            "blockers": blockers,
        },
        "sprint_reports": sprint_reports,
        "burndown": burndown_data,
        "velocity_trend": [{"sprint": r["name"], "velocity": r["velocity"]} for r in sprint_reports],
        "cycle_time_by_component": cycle_by_component_avg,
        "status_distribution": dict(status_counts),
        "component_distribution": dict(component_counts),
        "team_performance": dict(team_points),
        "cycle_time_details": cycle_details,
        "insights": insights,
        "bottlenecks": bottlenecks,
    }
