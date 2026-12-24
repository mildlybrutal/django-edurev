import pytest

from apps.core.models import Institution
from apps.demo.seeding import seed_demo, synthetic_cohort
from apps.drives.models import Drive, DriveStatus, JDStatus
from apps.matching.models import MatchResult
from apps.planning.models import PreparationPlan
from apps.recruiter.models import RecruiterAccessGrant
from apps.students.models import StudentProfile

pytestmark = pytest.mark.django_db


def test_seed_demo_builds_the_whole_story_and_is_idempotent():
    result = seed_demo(password="Demo-Pass-2026", students=8)
    institution = Institution.objects.get(code="demo")
    assert result["students"] == 8
    assert StudentProfile.objects.filter(institution=institution).count() == 8
    backend = Drive.objects.get(institution=institution, role_title="Backend Engineer")
    assert backend.jd_status == JDStatus.APPLIED and backend.requirements.count() >= 5
    assert backend.eligibility_rules.count() == 4
    assert MatchResult.objects.filter(drive=backend).count() == 8
    assert Drive.objects.filter(institution=institution, status=DriveStatus.DRAFT).count() == 1
    assert PreparationPlan.objects.filter(student__user__email="student@demo.example.test").exists()
    assert RecruiterAccessGrant.objects.filter(drive=backend).exists()
    again = seed_demo(password="ignored", students=8)
    assert again["created_accounts"] == []
    assert StudentProfile.objects.filter(institution=institution).count() == 8


def test_synthetic_cohort_bulk_creates_students():
    institution = Institution.objects.create(name="Load", code="loadtest")
    assert synthetic_cohort(institution, 25, chunk=10) == 25
    assert StudentProfile.objects.filter(institution=institution).count() == 25
    assert synthetic_cohort(institution, 5) == 5  # appends, never collides


def test_grow_demo_cohort_adds_matched_students_without_logins():
    from apps.demo.seeding import grow_demo_cohort
    from apps.readiness.models import ReadinessSnapshot

    seed_demo(password="Demo-Pass-2026", students=6)
    institution = Institution.objects.get(code="demo")
    result = grow_demo_cohort(count=10)
    assert (result["added"], result["students"]) == (10, 16)
    students = StudentProfile.objects.filter(institution=institution)
    assert students.count() == 16
    assert len(set(students.values_list("roll_number", flat=True))) == 16
    backend = Drive.objects.get(institution=institution, role_title="Backend Engineer")
    assert MatchResult.objects.filter(drive=backend).count() == 16  # new students are matched
    new = students.order_by("-pk")[:10]
    assert all(not s.user.has_usable_password() for s in new)  # no extra demo logins
    assert ReadinessSnapshot.objects.filter(student__in=new, drive__isnull=True).count() >= 10
    grow_demo_cohort(count=3)  # repeatable, never collides
    assert students.count() == 19


def test_grow_demo_cohort_needs_an_existing_demo_and_respects_the_cap(settings):
    from apps.demo import seeding

    with pytest.raises(ValueError, match="Run seed_demo first"):
        seeding.grow_demo_cohort(count=5)
    seed_demo(password="Demo-Pass-2026", students=3)
    with pytest.raises(ValueError, match="capped"):
        seeding.grow_demo_cohort(count=seeding.MAX_DEMO_STUDENTS)


def test_refresh_demo_dates_rolls_an_old_demo_forward_and_keeps_progress():
    from datetime import timedelta

    from django.utils import timezone

    from apps.demo.seeding import refresh_demo_dates
    from apps.drives.services import registration_open
    from apps.planning.models import ItemStatus, PlanItem
    from apps.planning.services import progress, update_item_status

    with pytest.raises(ValueError, match="Run seed_demo first"):
        refresh_demo_dates()
    seed_demo(password="Demo-Pass-2026", students=4)

    # Age the demo by 45 days.
    age, today = timedelta(days=45), timezone.localdate()
    plan = PreparationPlan.objects.get(student__user__email="student@demo.example.test")
    done = plan.items.first()
    update_item_status(done, plan.student, ItemStatus.DONE)
    fresh = list(plan.items.values_list("pk", "start_date", "due_date"))
    plan_end = plan.end_date
    for item in PlanItem.objects.filter(plan=plan):
        item.start_date -= age
        item.due_date -= age
        item.reminder_sent_at = timezone.now() - age
        item.save()
    plan.start_date -= age
    plan.end_date -= age
    plan.save()
    for drive in Drive.objects.filter(drive_date__isnull=False):
        drive.registration_opens_at -= age
        drive.registration_closes_at -= age
        drive.drive_date -= age
        drive.save()
    grant = RecruiterAccessGrant.objects.get()
    grant.starts_at -= age
    grant.expires_at -= age
    grant.save()
    revoked = RecruiterAccessGrant.objects.create(
        institution=grant.institution,
        recruiter=grant.recruiter,
        drive=grant.drive,
        allowed_fields=["name"],
        starts_at=grant.starts_at,
        expires_at=grant.expires_at,
        granted_by=grant.granted_by,
        status="revoked",
    )
    manual = Drive.objects.create(
        institution=grant.institution, company=grant.drive.company, role_title="Added by hand", drive_date=today - age
    )
    cancelled = Drive.objects.create(
        institution=grant.institution, company=grant.drive.company, role_title="Called off", status="cancelled"
    )
    overdue, closed_plan, undriven = (
        PreparationPlan.objects.create(
            institution=grant.institution,
            student=plan.student,
            drive=drive,
            title="Old plan",
            start_date=today - age,
            end_date=today - age + timedelta(days=5),
        )
        for drive in (manual, cancelled, None)
    )
    assert progress(plan)["overdue"] > 0 and not grant.is_valid()

    assert refresh_demo_dates() == {"drives": 3, "plans": 3, "grants": 1}
    for old, start in ((overdue, today), (undriven, today), (closed_plan, today - age)):
        old.refresh_from_db()
        assert old.start_date == start

    backend = Drive.objects.get(role_title="Backend Engineer")
    assert registration_open(backend) and backend.drive_date == today + timedelta(days=30)
    plan.refresh_from_db()
    assert (plan.start_date, plan.end_date) == (today, plan_end)
    assert list(plan.items.values_list("pk", "start_date", "due_date")) == fresh
    assert (progress(plan)["overdue"], progress(plan)["done"]) == (0, 1)
    assert not plan.items.exclude(status=ItemStatus.DONE).filter(reminder_sent_at__isnull=False).exists()
    grant.refresh_from_db()
    revoked.refresh_from_db()
    manual.refresh_from_db()
    assert grant.is_valid()
    assert revoked.status == "revoked" and revoked.expires_at < timezone.now()
    assert manual.drive_date == today - age

    assert refresh_demo_dates()["plans"] == 0  # repeatable; the plan is already current
    assert list(plan.items.values_list("pk", "start_date", "due_date")) == fresh
