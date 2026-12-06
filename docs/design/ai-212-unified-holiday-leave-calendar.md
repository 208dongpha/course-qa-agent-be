# AI-212 Unified Holiday and Teacher Leave Calendar

The Admin calendar reads holidays and teacher leave through two independent endpoints. The holiday endpoint supplies system and class holidays. The leave endpoint supplies the teacher, class when known, inclusive date range, and review status.

## Read contract

- `GET /api/admin/holidays?year=2026` returns holidays dated from January 1 through December 31.
- `GET /api/admin/leaves?year=2026` returns leave requests with `date_from <= 2026-12-31` and `date_to >= 2026-01-01`. A leave request from December 31, 2026 through January 2, 2027 appears in both yearly queries with its original dates.
- `GET /api/admin/leaves?status=pending&year=2026` applies both filters. The optional year accepts integers from 1 through 9999. An out-of-range or non-integer value returns HTTP 422. Omitting the year preserves the existing all-years query and optional status filter. Responses retain the `LeaveRequestRead` fields and newest-first ordering.

These fields identify an accepted request.

```json
{
  "trainer_name": "Taylor Nguyen",
  "class_name": "Python Fundamentals",
  "date_from": "2026-12-31",
  "date_to": "2027-01-02",
  "status": "accepted"
}
```

The Admin endpoints require an authenticated admin. Legacy leave rows may have a null class. Date values use `YYYY-MM-DD`.

## Writes and rollout

Holiday CRUD, default holiday seeding, and leave review use the existing endpoints. Manual holiday writes store the Gregorian date and the supplied type (`admin`, `solar`, or `lunar`). The default seeder converts configured lunar holidays to Gregorian dates for the seeded year. The yearly query uses existing leave date columns and requires no database migration.

Deploy the backend before the frontend starts requesting leave by year. Verify inclusive year overlap at both boundaries, cross-year leave, the combined status/year filter, input validation, and Admin permissions.
