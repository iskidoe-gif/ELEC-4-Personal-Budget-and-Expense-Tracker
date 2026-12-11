# Daybook budgets and monthly reports verification

Gilbert Gallanongo (`gilbertgallanongo-alt`) verified this work on
`feature/daybook-budgets-reports` on December 11, 2026. The baseline at
`f9af1b7` passed 25 tests. The final suite passed 28 tests. Both runs used
`python -m unittest discover -s tests -v` with disposable SQLite databases.

| Case | Expected | Observed | Result |
| --- | --- | --- | --- |
| Budget spending | Count expenses for the same member, category, and month | POST returned 201 and GET returned 200 with ₱150 spent. PUT returned 200 with ₱80 after moving the budget to November. | Pass |
| Budget validation and CRUD | Reject invalid values and duplicate limits, save valid edits, and remove deleted limits | Invalid values returned 400 with JSON errors. A duplicate returned 409. Creation, editing, and deletion returned 201, 200, and 204. The list was empty after deletion. | Pass |
| Monthly summary | Report monthly income, expenses, balance, savings rate, and category totals | December returned ₱500 income, ₱150 expenses, ₱350 balance, and 70% savings. November returned ₱0 income, ₱25 expenses, −₱25 balance, and a 0% savings rate. Category totals matched both months. | Pass |
| Member isolation | Keep budget access and exported transactions scoped to each account | Cross-account budget edits and deletes returned 404. Both accounts could create their own limit for the same category and month. Each CSV contained only the signed-in member’s rows. | Pass |
| Desktop budget screen | Reflect spending against the saved limit and show the empty state after deletion | Edge showed ₱125 spent at 50% of a ₱250 limit, then 25% after the limit was edited to ₱500. The empty state appeared after deletion. | Pass |
| Reports and CSV | Display the monthly figures and download the member’s report | Edge showed ₱500 income, ₱125 expenses, ₱375 balance, and ₱125 for Food & dining. The downloaded `budget-report.csv` included both fictional transactions. The report fit a 390 px viewport without horizontal overflow. | Pass |

## Browser evidence

- [Budgets at 1440 × 900](evidence/daybook-budgets-desktop.png)
- [Reports at 390 × 844](evidence/daybook-reports-mobile.png)

Browser checks used local Microsoft Edge and fictional data. The screenshots show
the final branch. Live Render, PostgreSQL integration, live exchange rates, and
post-merge checks were outside this verification run.

## AI assistance

OpenAI Codex inspected the API, implemented the budget fixes, added regression
coverage, ran the local checks, and captured the browser evidence.
