"""Dashboard and global search."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import csrf_protect, require_permission
from app.models import User
from app.repositories import customer_repo
from app.services import dashboard_service
from app.templating import render

router = APIRouter(dependencies=[Depends(csrf_protect)])


@router.get("/")
def dashboard(request: Request, user: User = Depends(require_permission("dashboard.view")), db: Session = Depends(get_db)):
    return render(
        request,
        "dashboard/index.html",
        {
            "active_menu": "dashboard",
            "stats": dashboard_service.get_stats(db),
            "revenue_chart": dashboard_service.revenue_chart(db),
            "customer_chart": dashboard_service.customer_chart(db),
            "activities": dashboard_service.recent_activity(db),
        },
    )


@router.get("/dashboard/stats")
def dashboard_stats(request: Request, user: User = Depends(require_permission("dashboard.view")), db: Session = Depends(get_db)):
    return render(request, "dashboard/_stats.html", {"stats": dashboard_service.get_stats(db)})


@router.get("/search")
def global_search(request: Request, q: str = "", user: User = Depends(require_permission("customers.view")),
                  db: Session = Depends(get_db)):
    results = customer_repo.search_quick(db, q.strip()[:60])
    return render(request, "partials/search_results.html", {"results": results, "q": q})
